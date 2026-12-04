"""Phone alerts (ntfy), alongside the regular message (notify.py). Off unless push_url is set on the
Notifications page or in [notify] (or the regular message itself goes by ntfy).

After each scheduled bank sync, notify.after_sync() calls run(), which sends at most one push per kind:

  sync        the bank sync failed, a bank reported a problem, an account stopped updating, or a bank's
              balance is more than STALE_BALANCE_DAYS old (once per account and balance date)
  charges     a large charge (large_charge, $500), or one at a merchant never seen before (new_merchant_min, $100);
              a regular payment from the Recurring page at its usual price (a mortgage, rent) isn't news
  categories  a flexible category well past its usual month (its median over recent months), and the
              month's forecast warnings (flexible or fixed headed over target, the daily allowance low)
  bills       regular charges (bill_min, $25 or more) due in the next 3 days
  monthly     on the 1st: last month's result, and how many futures reach the Projection page's goal
  email       the regular email, when it goes out: the whole text when it's short, else "check email"

Each alert goes once: what was sent is kept in the settings table (SENT_KEY) for 60 days. A charge that
posts after being pending isn't sent twice. Push text shows on the lock screen, so it never holds an
account number, a link with a login, or the bank-sync address.

The access token (an ntfy server with logins) is never in the settings: it's in data/push-token (write-only
from the page, only your user can read it) or BUDGET_PUSH_TOKEN. That file may instead name a macOS
Keychain item, "keychain:<service>" or "keychain:<service>|<account>", read each time a push goes out.
"""
import json
import os
import re
import subprocess
from datetime import date, timedelta
from pathlib import Path

from . import budgeting, reports
from .rules import normalize

KINDS = ("sync", "charges", "categories", "bills", "monthly", "email")
KIND_LABELS = {"sync": "Bank sync problems, and bank balances over 3 days old",
               "charges": "Large or new-merchant charges (not regular payments at their usual price)",
               "categories": "Categories over their usual, and month warnings", "bills": "Bills due in the next 3 days",
               "monthly": "Monthly wrap-up on the 1st", "email": "The regular email: short ones in full, else \"check email\""}
DEFAULTS = {"large_charge": 500.0, "new_merchant_min": 100.0, "bill_min": 25.0}
TOKEN_FILE = "push-token"
TOKEN_ENV = "BUDGET_PUSH_TOKEN"
KEYCHAIN_PREFIX = "keychain:"
SENT_KEY = "notify_push_sent"     # settings: {alert key: day sent}, as JSON
LAST_ID_KEY = "notify_push_last_id"  # settings: the newest transaction already looked at for charges
KEEP_DAYS = 60
BILL_DAYS = 3
CHARGE_DAYS = 5          # a charge dated longer ago than this (an old import) isn't news
NEW_MERCHANT_DAYS = 7    # "never seen": no charge at that merchant before the week before this one
CATEGORY_OVER = 1.10     # a category this far past its usual...
CATEGORY_MIN = 50.0      # ...and at least this many dollars past it, with a usual month of at least this much
SHORT_LINES, SHORT_CHARS = 5, 400   # an email this short goes whole as a push
STALE_BALANCE_DAYS = 3   # a bank's balance older than this (banks are usually a day behind) is worth a look
KNOWN_PRICE = 0.35       # a charge within this share of a regular payment's usual price is that payment


def target(cfg):
    """The ntfy link pushes go to, or None when phone alerts are off."""
    if cfg.get("push_url"):
        return cfg["push_url"]
    return cfg["ntfy_url"] if cfg.get("method") == "ntfy" else None


def kinds(cfg):
    return set(cfg.get("push_alerts") or KINDS)


def _money(x):
    return f"${abs(x):,.0f}"


def _cents(x):
    return f"${abs(x):,.2f}"


def _day(d):
    d = date.fromisoformat(d) if isinstance(d, str) else d
    return f"{d:%b} {d.day}"


# ---------------------------------------------------------------- the token (a credential)

def token_path(data_dir):
    return Path(data_dir) / TOKEN_FILE


def save_token(data_dir, token):
    """Write the token readable only by this user, and keep it out of data/'s own git repo."""
    path = token_path(data_dir)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token + "\n")
    path.chmod(0o600)
    ignore = Path(data_dir) / ".gitignore"
    lines = ignore.read_text(encoding="utf-8").splitlines() if ignore.exists() else []
    if TOKEN_FILE not in lines:
        ignore.write_text("\n".join(lines + [TOKEN_FILE]) + "\n", encoding="utf-8")
    return path


def load_token(data_dir):
    """The token, or None (no login needed). Raises notify.NotifyError when a named Keychain item can't be read."""
    from .notify import NotifyError

    if os.environ.get(TOKEN_ENV):
        return os.environ[TOKEN_ENV]
    path = token_path(data_dir)
    if not path.exists():
        return None
    saved = path.read_text(encoding="utf-8").strip()
    if not saved.startswith(KEYCHAIN_PREFIX):
        return saved or None
    service, _, account = saved[len(KEYCHAIN_PREFIX):].partition("|")
    command = ["security", "find-generic-password", *(["-a", account.strip()] if account.strip() else []),
               "-s", service.strip(), "-w"]
    try:
        found = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        raise NotifyError(f"couldn't read the Keychain item “{service.strip()}” (only works on a Mac).") from None
    if found.returncode != 0 or not found.stdout.strip():
        raise NotifyError(f"no Keychain item “{service.strip()}” (or it couldn't be read): check its name in Keychain Access.")
    return found.stdout.strip()


# ---------------------------------------------------------------- what was already sent

def _sent(conn):
    try:
        raw = json.loads(budgeting.get_setting(conn, SENT_KEY, cast=str) or "{}")
    except ValueError:
        raw = {}
    return raw if isinstance(raw, dict) else {}


def _save_sent(conn, sent, today):
    cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
    budgeting.set_setting(conn, SENT_KEY, json.dumps({k: v for k, v in sent.items() if v >= cutoff}, sort_keys=True))


# ---------------------------------------------------------------- the alerts: each (title, lines, priority, keys)

def sync_alert(report, failure, today):
    from .notify import sync_problems

    lines = sync_problems(report, failure)
    if not lines:
        return None
    title = "Bank sync failed" if failure else "Bank sync: " + ("a problem" if len(lines) == 1 else f"{len(lines)} problems")
    return title, lines, 4, [f"sync|{today}|{re.sub(r'[0-9]+', '#', line)}" for line in lines]  # once a day each


def stale_balance_alert(conn, today, sent=()):
    """Synced accounts whose bank balance is more than STALE_BALANCE_DAYS old: the bank (or the Bridge) has
    stopped refreshing, so the app's balances and new charges are behind."""
    rows = conn.execute(
        """SELECT a.name, MAX(b.as_of) AS as_of FROM simplefin_accounts s JOIN accounts a ON a.id = s.account_id
           JOIN balances b ON b.account_id = a.id AND b.source = 'simplefin' AND b.as_of IS NOT NULL
           GROUP BY a.id ORDER BY a.sort, a.name""").fetchall()
    by_day, keys = {}, []
    for r in rows:
        day = r["as_of"][:10]
        key = f"stale|{r['name']}|{day}"  # once per account and balance date, not every day
        if (today - date.fromisoformat(day)).days > STALE_BALANCE_DAYS and key not in sent:
            by_day.setdefault(day, []).append(r["name"])
            keys.append(key)
    if not keys:
        return None
    lines = [f"{', '.join(names)}: from {_day(day)} ({(today - date.fromisoformat(day)).days} days old)"
             for day, names in sorted(by_day.items())]
    lines.append("The bank (or SimpleFIN Bridge) hasn't refreshed; balances and new charges are behind.")
    n = len(keys)
    return ("A bank balance is out of date" if n == 1 else f"{n} bank balances out of date"), lines, 3, keys, False


def _regular(conn, today):
    """{merchant (normalized): [usual prices]} of the Recurring page's active items."""
    from . import recurring

    out = {}
    try:
        for i in recurring.find(conn, today):
            if not i["ignored"] and not i["stopped"]:
                out.setdefault(i["key"].split("|")[0], []).append(i["typical"])
    except Exception:  # noqa: BLE001  without it, every large charge is listed
        pass
    return out


def charge_alert(conn, cfg, today, sent):
    """New charges since the last look: large ones, and new merchants. The first run only marks where it starts."""
    last = budgeting.get_setting(conn, LAST_ID_KEY, cast=int)
    newest = conn.execute("SELECT COALESCE(MAX(id), 0) FROM transactions").fetchone()[0]
    budgeting.set_setting(conn, LAST_ID_KEY, newest)
    if last is None or newest <= last:
        return None
    large = cfg.get("large_charge", DEFAULTS["large_charge"])
    fresh = cfg.get("new_merchant_min", DEFAULTS["new_merchant_min"])
    rows = conn.execute(
        """SELECT t.id, t.name, t.date, -COALESCE(t.split_total, t.amount) AS amount FROM transactions t
           LEFT JOIN categories c ON c.id = t.category_id
           WHERE t.id > ? AND t.split_of IS NULL AND COALESCE(t.split_total, t.amount) < 0
             AND COALESCE(c.kind, 'expense') = 'expense' AND t.date >= ? ORDER BY t.date, t.id""",
        (last, (today - timedelta(days=CHARGE_DAYS)).isoformat())).fetchall()
    lines, keys = [], []
    regular = _regular(conn, today) if rows else {}
    for r in rows:
        key = f"charge|{r['name'].lower()}|{r['amount']:.2f}"
        if key in sent:  # the same charge again, now posted
            continue
        if any(abs(r["amount"] - usual) <= KNOWN_PRICE * usual for usual in regular.get(normalize(r["name"]), [])):
            continue  # a regular payment at its usual price
        before = (date.fromisoformat(r["date"]) - timedelta(days=NEW_MERCHANT_DAYS)).isoformat()
        seen = conn.execute("SELECT 1 FROM transactions WHERE name = ? AND id != ? AND date < ? LIMIT 1",
                            (r["name"], r["id"], before)).fetchone()
        if large and r["amount"] >= large:
            lines.append(f"{r['name']}: {_cents(r['amount'])} on {_day(r['date'])}{'' if seen else ' (new merchant)'}")
        elif fresh and r["amount"] >= fresh and not seen:
            lines.append(f"New merchant: {r['name']}, {_cents(r['amount'])} on {_day(r['date'])}")
        else:
            continue
        keys.append(key)
    if not lines:
        return None
    title = "Charge to look at" if len(lines) == 1 else f"{len(lines)} charges to look at"
    return title, lines, 4, keys


def category_alert(conn, today, check):
    """Flexible categories past their usual this month, and the forecast's warnings, once a month each."""
    month = today.strftime("%Y-%m")
    lines, keys = [], []
    start, end = reports.bounds(today.year, today.month)
    _, now = budgeting.by_group(conn, start, (today + timedelta(days=1)).isoformat())
    _, usual, months = budgeting.typical_flexible(conn, today.year, today.month)
    days_left = (date.fromisoformat(end) - today).days
    if months:
        for key, spent in sorted(now.items(), key=lambda kv: -kv[1]):
            typical = usual.get(key, 0.0)
            if typical >= CATEGORY_MIN and spent > typical * CATEGORY_OVER and spent - typical >= CATEGORY_MIN:
                lines.append(f"{key[1]}: {_money(spent)} so far this month, past its usual {_money(typical)}"
                             f" ({days_left} day{'s' if days_left != 1 else ''} left)")
                keys.append(f"category|{month}|{key[1]}")
    for w in (check or {}).get("warnings", []):
        if "spending is on track" in w or "a day is left" in w:  # the month's pace, not account balances
            lines.append(w)
            keys.append(f"warning|{month}|{re.sub(r'[$0-9,.]+', '#', w)}")
    return ("Spending check", lines, 3, keys) if lines else None


def bill_alert(conn, cfg, today):
    """Regular charges due today through BILL_DAYS from now (next month's too, near a month's end)."""
    from . import recurring

    floor = cfg.get("bill_min", DEFAULTS["bill_min"])
    last = today + timedelta(days=BILL_DAYS)
    due = recurring.still_due(conn, today)
    if last.month != today.month:
        due += recurring.still_due(conn, last.replace(day=1))
    seen, lines, keys = set(), [], []
    for b in sorted(due, key=lambda b: (b["date"], b["name"])):
        key = f"bill|{b['name']}|{b['date']}"
        if today.isoformat() <= b["date"] <= last.isoformat() and b["amount"] >= floor and key not in seen:
            seen.add(key)
            lines.append(f"{b['name']}: about {_money(b['amount'])}, {_day(b['date'])}")
            keys.append(key)
    if not lines:
        return None
    return ("Bill due soon" if len(lines) == 1 else f"{len(lines)} bills due soon"), lines, 3, keys


def monthly_alert(conn, today):
    """On the 1st: last month (as the email's monthly message puts it) and the Projection page's goal odds."""
    from .notify import month_summary

    if today.day != 1:
        return None
    label, lines = month_summary(conn, today)
    try:
        from . import projection

        p = projection.project(conn, today=today)
        goal, retire = p.get("goal"), p.get("retire")
        if goal and goal.get("reach_without") is not None:
            by = date.fromisoformat(goal["by"] + "-01")
            lines.append(f"Goal: {round(goal['reach_without'] * 100)}% of futures reach {_money(goal['amount'])} "
                         f"by {by:%b %Y} (aim: {goal['label']}).")
        if retire and retire.get("share_now") is not None:
            lines.append(f"Retirement: the money lasts in {round(retire['share_now'] * 100)}% of futures "
                         f"(aim: {retire['label']}).")
    except Exception:  # noqa: BLE001  the month without the odds beats no wrap-up
        pass
    return f"{label} wrap-up", lines, 3, [f"monthly|{today:%Y-%m}"], False


def email_alert(title, body):
    """The regular email as a push: whole when it's short, else a pointer to it with its first line."""
    lines = [line for line in body.strip().splitlines() if line.strip() and not line.startswith("http")]
    title = title.removeprefix("BalancePoint: ")
    if len(lines) <= SHORT_LINES and sum(map(len, lines)) <= SHORT_CHARS:
        return title, lines, 2, []
    return f"Check email: {title}", lines[:1] + ["The rest is in the email."], 2, []


# ---------------------------------------------------------------- sending

def send(cfg, data_dir, title, lines, priority=3):
    from .notify import send_ntfy

    body = "\n".join(lines)
    send_ntfy(target(cfg), title, body, token=load_token(data_dir), priority=priority, click=cfg.get("app_url"))


def run(conn, cfg, data_dir, today, report=None, check=None, failure=None, email=None, out=print):
    """Send what's new. Each kind on its own: one that fails (or can't be worked out) never stops the rest,
    nor the sync. Returns how many pushes went out."""
    if not target(cfg):
        return 0
    wanted, sent, count = kinds(cfg), _sent(conn), 0
    makers = []
    if "sync" in wanted:
        makers.append(lambda: sync_alert(report, failure, today))
        makers.append(lambda: stale_balance_alert(conn, today, sent))
    if not failure:
        if "charges" in wanted:
            makers.append(lambda: charge_alert(conn, cfg, today, sent))
        if "categories" in wanted:
            makers.append(lambda: category_alert(conn, today, check))
        if "bills" in wanted:
            makers.append(lambda: bill_alert(conn, cfg, today))
        if "monthly" in wanted:
            makers.append(lambda: monthly_alert(conn, today))
    if email and "email" in wanted and cfg.get("method") == "email":
        makers.append(lambda: email_alert(*email))
    for make in makers:
        try:
            alert = make()
            if not alert:
                continue
            title, lines, priority, keys, per_line = (*alert, True) if len(alert) == 4 else alert
            if keys and per_line and len(keys) == len(lines):  # one key a line: send only the lines not sent before
                new = [(k, line) for k, line in zip(keys, lines) if k not in sent]
                if not new:
                    continue
                keys, lines = [k for k, _ in new], [line for _, line in new]
            elif keys and all(k in sent for k in keys):
                continue
            send(cfg, data_dir, title, lines, priority)
        except Exception as exc:  # noqa: BLE001
            from .notify import NotifyError

            out(f"  Phone alert not sent: {exc if isinstance(exc, NotifyError) else type(exc).__name__}")
            continue
        sent.update({k: today.isoformat() for k in keys})
        count += 1
    _save_sent(conn, sent, today)
    conn.commit()
    if count:
        out(f"  Phone alert{'s' if count != 1 else ''} sent: {count}")
    return count
