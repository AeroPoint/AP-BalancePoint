"""Phone alerts (push.py): each sent once, never on the network, the token never shown."""
import json
import os
from datetime import date

import pytest

from budget import budgeting, notify, push, recurring

from conftest import account, txn

TOPIC = "https://ntfy.example.net/budget-alerts"
TOKEN = "tk_very_secret_token"


def cfg(**extra):
    base = {"method": "email", "when": "weekly", "app_url": "http://budget-mac:5000", "push_url": TOPIC,
            **push.DEFAULTS}
    return {**base, **extra}


@pytest.fixture
def posts(monkeypatch):
    got = []

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def read(self):
            return b"{}"

    def urlopen(request, timeout=None):
        got.append(request)
        return Resp()

    monkeypatch.setattr(notify.urllib.request, "urlopen", urlopen)
    monkeypatch.delenv(push.TOKEN_ENV, raising=False)
    return got


def bodies(posts):
    return [(p.get_header("Title"), p.data.decode()) for p in posts]


def run(conn, tmp_path, c=None, today=date(2026, 3, 10), **kw):
    lines = []
    n = push.run(conn, c or cfg(), tmp_path, today, out=lines.append, **kw)
    return n, lines


@pytest.fixture
def quiet(monkeypatch):
    """Only the alert under test: the others find nothing."""
    monkeypatch.setattr(recurring, "still_due", lambda conn, today=None, pending=(): [])
    monkeypatch.setattr(budgeting, "typical_flexible", lambda *a, **k: (None, {}, 0))


def test_off_without_a_link(conn, tmp_path, posts):
    assert push.target({"method": "email"}) is None
    assert push.target({"method": "ntfy", "ntfy_url": TOPIC}) == TOPIC
    assert run(conn, tmp_path, cfg(push_url=None))[0] == 0 and posts == []


def test_large_and_new_merchant_charges_once(conn, tmp_path, posts, quiet):
    a = account(conn, "Checking")
    txn(conn, a, "2026-01-02", -40, name="Grocer")
    assert run(conn, tmp_path)[0] == 0  # the first run only marks where it starts
    txn(conn, a, "2026-03-09", -612.40, name="Grocer")
    txn(conn, a, "2026-03-09", -150, name="Brand New Shop")
    txn(conn, a, "2026-03-09", -20, name="Tiny New Shop")       # new, but under $100
    txn(conn, a, "2026-01-20", -900, name="Old Import")         # dated long ago: not news
    n, lines = run(conn, tmp_path)
    assert n == 1 and lines == ["  Phone alert sent: 1"]
    title, body = bodies(posts)[0]
    assert title == "2 charges to look at"
    assert body == "Grocer: $612.40 on Mar 9\nNew merchant: Brand New Shop, $150.00 on Mar 9"
    assert posts[0].get_header("Priority") == "4" and posts[0].get_header("Click") == "http://budget-mac:5000"
    # The pending charge posts (a new row, same merchant and amount): not sent again.
    txn(conn, a, "2026-03-10", -612.40, name="Grocer")
    assert run(conn, tmp_path, today=date(2026, 3, 11))[0] == 0 and len(posts) == 1


def test_sync_failure_once_a_day(conn, tmp_path, posts, quiet):
    assert run(conn, tmp_path, failure="Bridge timed out")[0] == 1
    assert run(conn, tmp_path, failure="Bridge timed out")[0] == 0  # the hourly retry
    assert run(conn, tmp_path, failure="Bridge timed out", today=date(2026, 3, 11))[0] == 1
    assert bodies(posts)[0] == ("Bank sync failed", "Bank sync FAILED, nothing changed: Bridge timed out")


def test_bills_due_in_three_days_cross_month(conn, tmp_path, posts, monkeypatch):
    monkeypatch.setattr(budgeting, "typical_flexible", lambda *a, **k: (None, {}, 0))
    due = {3: [{"name": "Streaming", "category": None, "amount": 9.99, "date": "2026-03-30"},
               {"name": "Power", "category": None, "amount": 140.0, "date": "2026-03-31"},
               {"name": "Late Loan", "category": None, "amount": 900.0, "date": "2026-03-20"}],  # overdue: not "soon"
           4: [{"name": "Mortgage", "category": None, "amount": 2233.0, "date": "2026-04-01"},
               {"name": "Phone", "category": None, "amount": 80.0, "date": "2026-04-15"}]}
    monkeypatch.setattr(recurring, "still_due", lambda conn, today=None, pending=(): due[today.month])
    assert run(conn, tmp_path, today=date(2026, 3, 29))[0] == 1
    assert bodies(posts)[-1] == ("2 bills due soon", "Power: about $140, Mar 31\nMortgage: about $2,233, Apr 1")
    assert run(conn, tmp_path, today=date(2026, 3, 30))[0] == 0  # nothing new


def test_category_over_usual_once_a_month(conn, tmp_path, posts, monkeypatch):
    monkeypatch.setattr(recurring, "still_due", lambda conn, today=None, pending=(): [])
    monkeypatch.setattr(budgeting, "typical_flexible", lambda *a, **k: (900, {(1, "Dining"): 300.0, (2, "Fun"): 100.0}, 6))
    monkeypatch.setattr(budgeting, "by_group", lambda *a, **k: ({}, {(1, "Dining"): 420.0, (2, "Fun"): 105.0}))
    check = {"warnings": ["Flexible spending is on track for $5,600 this month, $600 over the $5,000 target.",
                          "Joint Checking is at $150, $50 below its $200 cushion."]}
    assert run(conn, tmp_path, check=check, today=date(2026, 3, 22))[0] == 1
    title, body = bodies(posts)[0]
    assert title == "Spending check"
    assert body.splitlines() == ["Dining: $420 so far this month, past its usual $300 (10 days left)",
                                 "Flexible spending is on track for $5,600 this month, $600 over the $5,000 target."]
    check2 = {"warnings": ["Flexible spending is on track for $5,700 this month, $700 over the $5,000 target."]}
    assert run(conn, tmp_path, check=check2, today=date(2026, 3, 23))[0] == 0  # same warning, new numbers
    assert run(conn, tmp_path, check=check2, today=date(2026, 4, 2))[0] == 1   # a new month


def test_email_mirror_short_whole_long_points_to_email(conn, tmp_path, posts, quiet):
    run(conn, tmp_path, email=("BalancePoint: week of Mar 3 – 9", "Spent $1,200.\nhttp://budget-mac:5000\n"))
    assert bodies(posts)[-1] == ("week of Mar 3 - 9", "Spent $1,200.")
    long_body = "\n".join(f"Line {i} " + "x" * 80 for i in range(8))
    run(conn, tmp_path, email=("BalancePoint: March 2026", long_body))
    assert bodies(posts)[-1] == ("Check email: March 2026", "Line 0 " + "x" * 80 + "\nThe rest is in the email.")
    # Messages that already go by ntfy aren't sent twice.
    run(conn, tmp_path, cfg(method="ntfy", ntfy_url=TOPIC), email=("BalancePoint: daily", "Hi"))
    assert len(posts) == 2


def test_chosen_kinds_only(conn, tmp_path, posts, quiet):
    assert run(conn, tmp_path, cfg(push_alerts=["bills"]), failure="down")[0] == 0 and posts == []


def test_token_from_keychain_never_shown(conn, tmp_path, posts, quiet, monkeypatch, capsys):
    push.save_token(tmp_path, "keychain:Shared ntfy|alerts")
    if os.name != "nt":  # only this user can read it (Windows has no such mode bits)
        assert (tmp_path / push.TOKEN_FILE).stat().st_mode & 0o077 == 0
    assert push.TOKEN_FILE in (tmp_path / ".gitignore").read_text()
    calls = []

    class Found:
        returncode, stdout = 0, TOKEN + "\n"

    monkeypatch.setattr(push.subprocess, "run", lambda cmd, **k: calls.append(cmd) or Found())
    run(conn, tmp_path, failure="down")
    assert calls == [["security", "find-generic-password", "-a", "alerts", "-s", "Shared ntfy", "-w"]]
    assert posts[0].get_header("Authorization") == f"Bearer {TOKEN}"
    assert TOKEN not in capsys.readouterr().out


def test_refused_alert_is_one_line(conn, tmp_path, monkeypatch, quiet):
    import urllib.error

    def refuse(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(notify.urllib.request, "urlopen", refuse)
    n, lines = run(conn, tmp_path, failure="down")
    assert n == 0 and lines == ["  Phone alert not sent: ntfy server ntfy.example.net answered 403 Forbidden "
                                "(check the access token)"]


@pytest.mark.parametrize("raw, message", [
    ({"push_url": "ntfy.sh/x"}, "needs push_url"),
    ({"push_alerts": ["pigeons"]}, "push_alerts"),
    ({"large_charge": "lots"}, "large_charge"),
])
def test_bad_settings(raw, message):
    base = {"method": "ntfy", "ntfy_url": TOPIC}
    with pytest.raises(notify.PersonalConfigError, match=message):
        notify.check({**base, **raw}, "here")


def test_page_saves_alerts_and_token_write_only(app, client, conn, posts):
    form = {"method": "ntfy", "when": "warnings", "weekday": "monday", "ntfy_url": TOPIC, "push_url": TOPIC,
            "push_form": "1", "push_sync": "1", "push_bills": "1", "large_charge": "$750", "push_token": TOKEN,
            "action": "save"}
    page = client.post("/notifications", data=form, follow_redirects=True).get_data(as_text=True)
    saved = json.loads(budgeting.get_setting(conn, notify.WEB_KEY, cast=str))
    assert saved["push_alerts"] == ["sync", "bills"] and saved["large_charge"] == 750.0
    assert TOKEN not in page and TOKEN not in json.dumps(saved) and "One is saved (never shown)" in page
    client.post("/notifications", data={**form, "push_token": "", "action": "test_push"})
    assert posts[-1].get_header("Authorization") == f"Bearer {TOKEN}"
    assert posts[-1].get_header("Title") == "BalancePoint: test alert"


def test_regular_payments_at_their_usual_price_are_not_news(conn, tmp_path, posts, monkeypatch):
    monkeypatch.setattr(recurring, "still_due", lambda conn, today=None, pending=(): [])
    monkeypatch.setattr(budgeting, "typical_flexible", lambda *a, **k: (None, {}, 0))
    monkeypatch.setattr(recurring, "find", lambda conn, today=None: [
        {"key": "MORTGAGE CO|monthly", "typical": 2246.07, "ignored": False, "stopped": False}])
    a = account(conn, "Checking")
    txn(conn, a, "2026-01-02", -40, name="Grocer")
    run(conn, tmp_path)
    txn(conn, a, "2026-03-09", -2246.07, name="Mortgage Co")    # the usual payment
    txn(conn, a, "2026-03-09", -4100.00, name="Mortgage Co")    # far off its usual price: news
    run(conn, tmp_path)
    assert bodies(posts) == [("Charge to look at", "Mortgage Co: $4,100.00 on Mar 9 (new merchant)")]


def test_stale_bank_balances_once_per_balance_date(conn, tmp_path, posts, quiet):
    from budget import simplefin_import as sf

    for name, as_of in (("Checking", "2026-03-05"), ("Card", "2026-03-05"), ("Savings", "2026-03-09")):
        aid = account(conn, name)
        sf.map_account(conn, f"ACT-{name}", aid, sync_from="2026-01-01")
        sf.set_synced_balance(conn, aid, 100.0, as_of)
    assert run(conn, tmp_path, today=date(2026, 3, 8))[0] == 0      # 3 days old: fine
    assert run(conn, tmp_path, today=date(2026, 3, 9))[0] == 1
    assert bodies(posts)[0] == ("2 bank balances out of date",
                                "Card, Checking: from Mar 5 (4 days old)\n"
                                "The bank (or SimpleFIN Bridge) hasn't refreshed; balances and new charges are behind.")
    assert run(conn, tmp_path, today=date(2026, 3, 10))[0] == 0     # still the same balance: not again
    assert run(conn, tmp_path, today=date(2026, 3, 14))[0] == 1     # Savings now too: only it is new
    assert bodies(posts)[-1][0] == "A bank balance is out of date" and bodies(posts)[-1][1].startswith("Savings: from Mar 9")
