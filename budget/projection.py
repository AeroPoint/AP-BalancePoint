"""Projection page: where your accounts could be in 1 to 40 years.

Each account grows at a yearly rate, with a volatility (how much a year swings) for the likely range.
Rates start from the account's own balance history when it has 3+ years of it (growth after the money
known to have gone in, like paycheck 401(k) contributions), else from a default for the kind of account;
either can be changed, per account or one rate for every investment. Paycheck contributions continue,
loans with terms pay down on schedule, and the Plan's months can run through it: each month's surplus
or shortfall lands in the plan account, draws from the backups as on the Plan page, and the savings goal
goes into its account. After the Plan's last month (Plan page, "Plan through") the planned month carries
on as it is now, without the changes.

The expected line uses each rate exactly. The range comes from simulated runs (a fixed seed, so the page
doesn't change on reload): every month draws one market move that all the investments share, scaled by
each one's volatility, which is the cautious assumption (they fall together). The band is the 10th to
90th percentile of net worth across runs. Optionally in today's dollars, after inflation.
"""
import json
import math
import random
import statistics
from datetime import date

from . import budgeting, reports, seed
from .balances import load_ledgers, loan_balance

SETTING = "projection"
RUNS = 300
SEED = 20261122
MIN_HISTORY = 12  # months of balances before an account's history is worked out at all
TRUSTED_HISTORY = 36  # ...and before it sets the rate: a year or two mostly measures that stretch's market
INVESTMENT_KINDS = ("brokerage", "retirement", "hsa", "crypto")
# kind: (yearly rate %, volatility %, on by default)
DEFAULTS = {
    "checking": (0.0, 0.0, True), "savings": (2.0, 0.0, True), "cash": (0.0, 0.0, True),
    "brokerage": (7.0, 15.0, True), "retirement": (7.0, 15.0, True), "hsa": (5.0, 10.0, True),
    "crypto": (5.0, 60.0, True), "property": (3.0, 5.0, True), "vehicle": (-15.0, 0.0, True),
    "other": (0.0, 0.0, True), "credit": (0.0, 0.0, True), "loan": (0.0, 0.0, True),
}
PLAUSIBLE = (-10.0, 25.0)  # a history outside this (yearly %) is more likely deposits than growth
JUMP = 0.15  # a month that moved more than this is taken as money moved in or out (unrecorded), not growth


def load_setup(conn):
    try:
        saved = json.loads(budgeting.get_setting(conn, SETTING, cast=str) or "{}")
    except ValueError:
        saved = {}
    return saved if isinstance(saved, dict) else {}


def save_setup(conn, setup):
    budgeting.set_setting(conn, SETTING, json.dumps(setup, sort_keys=True))


def _month_key(y, m):
    return f"{y}-{m:02d}"


def contributions(conn, start, end):
    """{account id: {"YYYY-MM": amount}} that paychecks put into accounts (yours plus the match)."""
    out = {}
    plans = conn.execute("SELECT * FROM paycheck_savings WHERE account_id IS NOT NULL ORDER BY pattern, start_date").fetchall()
    for pattern in {p["pattern"] for p in plans}:
        steps = [p for p in plans if p["pattern"] == pattern]
        for (day,) in conn.execute(
                "SELECT date FROM transactions WHERE raw_description LIKE ? AND amount > 0 AND effective_date >= ? AND effective_date < ?",
                (f"%{pattern}%", start, end)):
            step = next((p for p in reversed(steps) if p["start_date"] <= day), None)
            if step is None:
                continue
            yours, employer = budgeting.contribution(step)
            months = out.setdefault(step["account_id"], {})
            months[day[:7]] = months.get(day[:7], 0.0) + yours + employer
    return out


def history_rate(conn, account_id, flows):
    """(yearly rate %, volatility %, months used) from consecutive month-end balances, net of known money
    put in (paycheck contributions and the account's own deposits). Months that jumped more than JUMP are
    left out as unrecorded deposits or withdrawals. None with under MIN_HISTORY months left."""
    rows = conn.execute("SELECT month, amount FROM balances WHERE account_id = ? ORDER BY month", (account_id,)).fetchall()
    own = dict(conn.execute(
        "SELECT substr(date, 1, 7), SUM(amount) FROM transactions WHERE account_id = ? GROUP BY 1", (account_id,)).fetchall())
    returns = []
    for prev, cur in zip(rows, rows[1:]):
        py, pm = int(prev[0][:4]), int(prev[0][5:7])
        if _month_key(*reports.add_months(py, pm, 1)) != cur[0] or prev[1] < 100:
            continue
        added = flows.get(cur[0], 0.0) + (own.get(cur[0]) or 0.0)
        r = (cur[1] - prev[1] - added) / prev[1]
        if abs(r) <= JUMP:
            returns.append(r)
    if len(returns) < MIN_HISTORY:
        return None
    growth = math.prod(1 + r for r in returns)
    if growth <= 0:
        return None
    yearly = (growth ** (12 / len(returns)) - 1) * 100
    vol = statistics.pstdev(returns) * math.sqrt(12) * 100
    return round(yearly, 1), round(min(vol, 60.0), 1), len(returns)


def _monthly(by_month, today):
    """Average a month from {"YYYY-MM": amount} over the last 12 whole months, counting only from the first
    month with any (a setup that started this year isn't averaged over months before it)."""
    if not by_month:
        return 0.0
    first = min(by_month)
    y, m = int(first[:4]), int(first[5:])
    span = max(1, min(12, (today.year - y) * 12 + today.month - m))
    return round(sum(by_month.values()) / span, 2)


def _number(value, low, high):
    try:
        v = float(str(value).replace("%", "").strip())
    except (TypeError, ValueError):
        return None
    return min(max(v, low), high)


def accounts(conn, setup, today):
    """Every account the projection can use, with its start, rate, volatility and where they came from."""
    ledgers = load_ledgers(conn)
    iso = today.isoformat()
    y, m = today.year, today.month
    start = reports.bounds(*reports.add_months(y, m, -12))[0]
    recent = contributions(conn, start, reports.bounds(y, m)[0])
    flows_all = contributions(conn, "0000-01-01", "9999-12-31")
    loans = {}
    for r in conn.execute("SELECT * FROM loan_terms ORDER BY start_date"):
        loans.setdefault(r["account_id"], []).append(dict(r))
    chosen = setup.get("accounts", {})
    use_global = setup.get("rate_mode") == "global"
    g_rate = _number(setup.get("global_rate"), -50, 50)
    g_vol = _number(setup.get("global_vol"), 0, 80)
    out = []
    for a in conn.execute("SELECT * FROM accounts WHERE closed IS NULL AND kind != 'held' ORDER BY sort, name"):
        led = ledgers.get(a["id"])
        balance = (led.on(iso) if led else None) or 0.0
        rate, vol, on = DEFAULTS.get(a["kind"], DEFAULTS["other"])
        source = "default for " + seed.KIND.get(a["kind"], seed.KIND["other"])["label"].lower()
        hist = None
        if a["kind"] in INVESTMENT_KINDS or a["kind"] == "savings":
            hist = history_rate(conn, a["id"], flows_all.get(a["id"], {}))
            if hist and PLAUSIBLE[0] <= hist[0] <= PLAUSIBLE[1] and hist[2] >= TRUSTED_HISTORY:
                rate, vol, source = hist[0], (hist[1] if a["kind"] != "savings" else 0.0), f"from {hist[2]} months of balances"
            elif hist and PLAUSIBLE[0] <= hist[0] <= PLAUSIBLE[1]:
                source += f" (its {hist[2]} months of history gave {hist[0]:+.1f}% a year; {TRUSTED_HISTORY} are needed to use it)"
            elif hist:
                source += f" (its history gave {hist[0]:+.0f}% a year: likely deposits, not growth)"
        pick = chosen.get(str(a["id"]), {})
        if use_global and a["kind"] in INVESTMENT_KINDS:
            if g_rate is not None:
                rate, source = g_rate, "one rate for every investment"
            if g_vol is not None:
                vol = g_vol
        else:
            if _number(pick.get("rate"), -50, 50) is not None:
                rate, source = _number(pick.get("rate"), -50, 50), "set by you"
            if _number(pick.get("vol"), 0, 80) is not None:
                vol = _number(pick.get("vol"), 0, 80)
        debt = seed.account_side(a["kind"]) == "liability"
        out.append({
            "id": a["id"], "name": a["name"], "kind": a["kind"], "debt": debt, "balance": balance,
            "rate": rate, "vol": vol, "source": source, "on": pick.get("on", on) if "on" in pick else on,
            "paycheck_in": _monthly(recent.get(a["id"], {}), today),
            "set_in": pick.get("add_in", ""), "add_raise": _number(pick.get("add_raise"), -20, 50) or 0.0,
            "add_from": pick.get("add_from") or "", "add_until": pick.get("add_until") or "",
            "loans": loans.get(a["id"], []) if debt else [],
            "set_rate": pick.get("rate", ""), "set_vol": pick.get("vol", ""),
        })
    for a in out:  # money going in each month: as set here, else what paychecks put in lately
        typed = _number(a["set_in"], 0, 1e8)
        a["monthly_in"] = typed if typed is not None else a["paycheck_in"]
    return out


def _month_ok(value):
    value = str(value or "")
    return value if len(value) == 7 and value[4] == "-" and value[:4].isdigit() and value[5:].isdigit() else ""


def lump_sums(setup, ids):
    """One-time events, cleaned up: [{label, month, amount, costs (%), into, payoff (loan id), property (account id),
    keep, keep_into}]. A sale: the price less costs and what's still owed on the loan goes into `into` (except
    `keep` of it, which goes into `keep_into`, like cash held in savings), the loan is paid off, and the
    property's value drops by the price. A windfall: just an amount into an account."""
    out = []
    for e in setup.get("lumps") or []:
        amount = _number(e.get("amount"), 0, 1e10)
        into = int(e["into"]) if str(e.get("into") or "").isdigit() and int(e["into"]) in ids else None
        month = _month_ok(e.get("month"))
        if not (amount and into and month):
            continue
        payoff = int(e["payoff"]) if str(e.get("payoff") or "").isdigit() and int(e["payoff"]) in ids else None
        prop = int(e["property"]) if str(e.get("property") or "").isdigit() and int(e["property"]) in ids else None
        keep_into = int(e["keep_into"]) if str(e.get("keep_into") or "").isdigit() and int(e["keep_into"]) in ids else None
        out.append({"label": str(e.get("label") or "Lump sum")[:80], "month": month, "amount": amount,
                    "costs": _number(e.get("costs"), 0, 50) or 0.0, "into": into, "payoff": payoff, "property": prop,
                    "keep": (_number(e.get("keep"), 0, 1e10) or 0.0) if keep_into else 0.0, "keep_into": keep_into})
    return sorted(out, key=lambda e: e["month"])


# How the monthly saving is set: a flat amount; a % of an income (a yearly amount, growing by a raise each
# year); or a % of what the Plan's month has left over (its surplus, moved out of the spending account).
BASIS = {"flat": "a flat amount", "income": "a % of income", "savings": "a % of what you save"}
# "expected" is every rate exactly: better than most futures, since swings cost growth (down 20% then up 20%
# leaves 96%). "0.5" is a true coin flip: half the futures do better.
CONFIDENCE = {"expected": "on the expected path", "0.5": "in half the futures", "0.75": "in 3 of 4 futures",
              "0.9": "in 9 of 10 futures"}


def _goal(setup, today, ids, kinds):
    """The "what would it take" question, cleaned up, or None: reach `amount` by month `by` (today's or
    future dollars) across the accounts of interest (`measure`, debts counting against it), saving each
    month split across accounts (`into`: {account id: share}). Accounts saved into count toward the goal."""
    g = setup.get("goal") or {}
    amount = _number(g.get("amount"), 1, 1e12)
    by = str(g.get("by") or "")
    if amount is None or len(by) != 7 or by <= today.isoformat()[:7]:
        return None
    into = g.get("into")
    if not isinstance(into, dict):  # an older single account
        into = {str(into): 100} if into else {}
    shares = {int(k): _number(v, 0, 100) or 0.0 for k, v in into.items() if str(k).isdigit()}
    shares = {k: v for k, v in shares.items() if v > 0 and k in ids and kinds[k] not in ("credit", "loan")}
    total = sum(shares.values())
    if not total:
        return None
    measure = g.get("measure")
    if not isinstance(measure, list):  # older: "worth", "investments" or one account
        measure = (list(ids) if measure == "worth" else [i for i in ids if kinds[i] in INVESTMENT_KINDS] if measure == "investments"
                   else [measure] if measure else [])
    measure = {int(i) for i in measure if str(i).isdigit() and int(i) in ids} | set(shares)
    months = (int(by[:4]) - today.year) * 12 + int(by[5:]) - today.month
    return {"amount": amount, "by": by, "months": min(months, 40 * 12), "real": bool(g.get("real")),
            "basis": g.get("basis") if g.get("basis") in BASIS else "flat",
            "income": _number(g.get("income"), 0, 1e10), "raise": _number(g.get("raise"), -20, 50) or 0.0,
            "into": {k: v / total for k, v in shares.items()}, "measure": sorted(measure),
            "confidence": g.get("confidence") if g.get("confidence") in CONFIDENCE else "expected"}


MONEY_KINDS = ("checking", "savings", "cash", "brokerage", "retirement", "hsa", "crypto")


def _retirement(setup, today):
    """Retirement, cleaned up, or None: from month `month`, spend `spend` a year (today's dollars, rising with
    inflation) out of the money accounts, less incomes (Social Security, a pension: each from its month, in
    today's dollars rising with inflation, or in dollars of its first month then rising by its own %), through
    month `until`. `confidence` is the share of futures the money should last in."""
    r = setup.get("retire") or {}
    month, until = _month_ok(r.get("month")), _month_ok(r.get("until"))
    spend = _number(r.get("spend"), 0, 1e9)
    if not (month and until and spend) or month <= today.isoformat()[:7] or until <= month:
        return None
    since = lambda key: (int(key[:4]) - today.year) * 12 + int(key[5:]) - today.month
    incomes = []
    for i in r.get("incomes") or []:
        amount, start = _number(i.get("amount"), 0, 1e8), _month_ok(i.get("from"))
        if amount and start:
            incomes.append({"label": str(i.get("label") or "Income")[:80], "amount": amount, "from": start,
                            "months": since(start), "real": i.get("kind") != "nominal",
                            "cola": _number(i.get("cola"), -5, 20) or 0.0})
    return {"month": month, "until": until, "months": min(since(month), 40 * 12), "length": min(since(until) - since(month), 60 * 12),
            "spend": spend, "incomes": incomes,
            "confidence": r.get("confidence") if r.get("confidence") in ("0.5", "0.75", "0.9") else "0.75"}


def _quantile(values, q):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, int(q * len(ordered))))]


def project(conn, setup=None, today=None, runs=RUNS):
    today = today or date.today()
    setup = load_setup(conn) if setup is None else setup
    years = int(_number(setup.get("years"), 1, 40) or 20)
    real = bool(setup.get("real"))
    inflation = _number(setup.get("inflation"), 0, 15)
    inflation = 2.5 if inflation is None else inflation
    accts = accounts(conn, setup, today)
    values = budgeting.plan_values(conn)
    values["start"] = today.strftime("%Y-%m")
    plan_ready = values["plan_income"] is not None
    with_plan = plan_ready and setup.get("plan", True)
    plan_acct = budgeting.get_setting(conn, "plan_account", cast=int)
    backups = [(budgeting.get_setting(conn, k, cast=int), budgeting.get_setting(conn, mk) or 0.0)
               for k, mk in zip(budgeting.BACKUP_KEYS, budgeting.BACKUP_MIN_KEYS)]
    goal = _goal(setup, today, {a["id"] for a in accts}, {a["id"]: a["kind"] for a in accts})
    if goal:  # the chosen date, and the same month every 5 years, to compare when it could be reached
        month = int(goal["by"][5:])
        others = {(y - today.year) * 12 + month - today.month for y in range(today.year + 5, today.year + 41, 5)}
        goal["dates"] = sorted({goal["months"], *(n for n in others if 12 <= n <= 40 * 12)})
    needed_ids = {plan_acct, values["savings_account"], *(b for b, _ in backups)} if with_plan else set()
    if goal:
        needed_ids |= set(goal["into"]) | set(goal["measure"])
    for a in accts:  # the plan's accounts and the goal's come along: money moves through them
        if a["id"] in needed_ids and not a["on"]:
            a["forced"] = True
            a["on"] = True
    used = [a for a in accts if a["on"]]
    ids = [a["id"] for a in used]
    backups = [(b, f) for b, f in backups if b in ids]
    buffer = values["plan_buffer"] or 0.0
    items = budgeting.plan_items(conn) if with_plan else []
    # The Plan's months, changes included, run through its last month; after that the planned month
    # carries on as it is now (the baseline), without the changes.
    plan_end, plan_months, _ = budgeting.plan_end(conn, today)
    horizon = years * 12
    retire = _retirement(setup, today)
    if retire:  # the chart stops at retirement: after it, the retirement figures take over
        horizon = min(horizon, retire["months"])
    months = max(horizon, max(goal["dates"]) if goal else 0, retire["months"] if retire else 0)

    # Month by month, what doesn't depend on markets: plan nets, loan balances.
    keys, nets = [], []
    y, m = today.year, today.month
    for _ in range(months):
        y, m = reports.add_months(y, m, 1)
        key = _month_key(y, m)
        keys.append(key)
        nets.append(budgeting.plan_month(values, items if key <= plan_end else [], key)[3] if with_plan else 0.0)
    saving = values["savings"] if with_plan and values["mode"] == "savings" else 0.0
    save_to = values["savings_account"] if values["savings_account"] in ids else None
    # Money going in, month by month: each account's amount from its first month through its last, raised
    # each year by its raise (paychecks' 401(k) money grows with pay).
    adds = {}
    for a in used:
        if not a["monthly_in"]:
            continue
        start, until = _month_ok(a["add_from"]), _month_ok(a["add_until"])
        first = start or keys[0]
        row = []
        for k in keys:
            if (start and k < start) or (until and k > until):
                row.append(0.0)
                continue
            years_in = ((int(k[:4]) - int(first[:4])) * 12 + int(k[5:]) - int(first[5:])) // 12
            row.append(a["monthly_in"] * (1 + a["add_raise"] / 100) ** years_in)
        adds[a["id"]] = row
    lumps = [e for e in lump_sums(setup, set(ids)) if keys and keys[0] <= e["month"] <= keys[-1]]
    lump_at = {}
    for e in lumps:
        lump_at.setdefault(keys.index(e["month"]), []).append(e)
    loan_path = {}
    for a in used:
        if a["loans"]:
            loan_path[a["id"]] = [sum(loan_balance(l["principal"], l["annual_rate"], l["term_months"], l["start_date"], f"{k}-28")
                                      for l in a["loans"]) for k in keys]
    for e in lumps:  # a loan paid off by a sale stays at 0 after it
        if e["payoff"] in loan_path:
            idx = keys.index(e["month"])
            e["owed"] = loan_path[e["payoff"]][idx - 1] if idx else loan_path[e["payoff"]][0]
            loan_path[e["payoff"]][idx:] = [0.0] * (len(keys) - idx)

    # The goal's saving each month, per unit solved for: $1 (flat), 100% of the income, or 100% of the surplus.
    goal_error = None
    if goal and goal["basis"] == "savings" and not with_plan:
        goal_error, goal = "savings needs the plan", None
    weights_t = []
    if goal:
        if goal["basis"] == "income":
            yearly_income = goal["income"] if goal["income"] else (values["plan_income"] or 0) * 12
            goal["income"] = yearly_income
            weights_t = [yearly_income / 12 * (1 + goal["raise"] / 100) ** (t // 12) for t in range(months)]
        elif goal["basis"] == "savings":
            weights_t = [max(n, 0.0) for n in nets]
        else:
            weights_t = [1.0] * months
        if not any(weights_t[:goal["months"]]):
            goal_error, goal = "nothing to take a share of", None

    # Investments: the accounts that swing. Their mix sets the drawdown and N0 figures.
    invest = [a for a in used if a["kind"] in INVESTMENT_KINDS and a["vol"] > 0 and a["balance"] > 0]
    invest_total = sum(a["balance"] for a in invest)
    weights = {a["id"]: a["balance"] / invest_total for a in invest} if invest_total else {}
    debts = {a["id"] for a in used if a["debt"]}

    def worth(bal):
        return sum(-bal[a["id"]] if a["debt"] else bal[a["id"]] for a in used)

    def measured(bal):
        return sum(-bal[i] if i in debts else bal[i] for i in goal["measure"])

    retire_ids = [a["id"] for a in used if not a["debt"] and a["kind"] in MONEY_KINDS]

    def run(rng):
        """One future: balances at each year's end, the first month the plan runs short, the biggest fall of
        the investments from a high, and for the goal the measure then and what $1 a month saved grows to."""
        bal = {a["id"]: a["balance"] for a in used}
        yearly, short_at = [], None
        params = []
        for a in used:
            sm = a["vol"] / 100 / math.sqrt(12)
            mu = math.log(1 + a["rate"] / 100) / 12
            params.append((a["id"], a["debt"], mu - sm * sm / 2 if rng else mu, sm if rng else 0.0, adds.get(a["id"])))
        index = peak = 1.0
        drop = 0.0
        per_dollar = dict.fromkeys(goal["into"], 0.0) if goal else {}
        at_goal = {}
        at_retire = None
        for t in range(months):
            z = rng.gauss(0, 1) if rng else 0.0
            moved = 0.0
            for aid, debt, mu, sm, added in params:
                if aid in loan_path:
                    bal[aid] = loan_path[aid][t]
                    continue
                g = math.exp(mu + sm * z)
                if aid in weights:
                    moved += weights[aid] * g
                if aid in per_dollar:  # what's saved here at each month's end, grown since
                    per_dollar[aid] = per_dollar[aid] * g + weights_t[t]
                if bal[aid] > 0 or debt:
                    bal[aid] *= g
                if added:
                    bal[aid] += added[t]
            if weights:
                index *= moved
                peak = max(peak, index)
                drop = max(drop, 1 - index / peak)
            for e in lump_at.get(t, ()):
                owed = 0.0
                if e["payoff"] is not None:
                    owed = e["owed"] if "owed" in e else bal[e["payoff"]]
                    bal[e["payoff"]] = 0.0
                e["net"] = e["amount"] * (1 - e["costs"] / 100) - owed
                kept = min(e["keep"], max(e["net"], 0.0))
                bal[e["into"]] += e["net"] - kept
                if kept:
                    bal[e["keep_into"]] += kept
                if e["property"] is not None:
                    bal[e["property"]] = max(bal[e["property"]] - e["amount"], 0.0)
            if with_plan and plan_acct in bal:
                bal[plan_acct] += nets[t]
                if save_to is not None:
                    bal[save_to] += saving
                for b, floor in backups:
                    if bal[plan_acct] >= buffer:
                        break
                    take = min(buffer - bal[plan_acct], max(bal[b] - floor, 0.0))
                    bal[b] -= take
                    bal[plan_acct] += take
                if short_at is None and bal[plan_acct] < buffer - 0.005:
                    short_at = keys[t]
            if goal and t + 1 in goal["dates"]:
                grown = sum(share * per_dollar[aid] for aid, share in goal["into"].items())
                if goal["basis"] == "savings" and plan_acct in goal["measure"]:
                    grown -= sum(weights_t[:t + 1])  # moved out of the spending account, which counts too
                at_goal[t + 1] = (measured(bal), grown)
            if retire and t + 1 == retire["months"]:
                grown = sum(share * per_dollar[aid] for aid, share in goal["into"].items()) if goal else 0.0
                if goal and goal["basis"] == "savings" and plan_acct in retire_ids:
                    grown -= sum(weights_t[:t + 1])
                at_retire = (sum(bal[i] for i in retire_ids), grown, {i: bal[i] for i in retire_ids})
            if t < horizon and ((t + 1) % 12 == 0 or t == horizon - 1):
                yearly.append((t + 1, dict(bal)))
        shocks = [rng.gauss(0, 1) for _ in range(retire["length"])] if retire and rng else None
        return {"yearly": yearly, "short": short_at, "drop": drop, "goal": at_goal, "retire": at_retire, "shocks": shocks}

    expected = run(None)
    rng = random.Random(SEED)
    sims = [run(rng) for _ in range(runs)]

    start_worth = sum(-a["balance"] if a["debt"] else a["balance"] for a in used)
    rows = []
    for i, (elapsed, bal) in enumerate(expected["yearly"]):
        f = (1 + inflation / 100) ** -(elapsed / 12) if real else 1.0
        spread = [worth(s["yearly"][i][1]) * f for s in sims]
        y, m = reports.add_months(today.year, today.month, elapsed)
        rows.append({
            "year": y, "key": _month_key(y, m), "partial": elapsed % 12 != 0, "worth": worth(bal) * f, "low": _quantile(spread, 0.10),
            "mid": _quantile(spread, 0.50), "high": _quantile(spread, 0.90),
            "behind": sum(1 for v in spread if v < start_worth) / len(spread) if spread else 0.0,
            "accounts": {aid: bal[aid] * f for aid in ids},
        })

    # The investments' mix as one: its rate, swings, and N0 (years until the expected growth is as big as
    # one standard deviation of the swings: (sigma / mu)^2 with mu the growth after volatility drag).
    mix = None
    if weights:
        rate = sum(weights[a["id"]] * a["rate"] for a in invest) / 100
        vol = sum(weights[a["id"]] * a["vol"] for a in invest) / 100
        drift = math.log(1 + rate) - vol * vol / 2
        drops = [s["drop"] for s in sims]
        mix = {"rate": rate * 100, "vol": vol * 100, "total": invest_total,
               "n0": (vol / drift) ** 2 if drift > 0 and vol > 0 else None,
               "drop_typical": _quantile(drops, 0.5), "drop_bad": _quantile(drops, 0.9),
               "behind_by_year": {n: _normal_cdf(-drift * math.sqrt(n) / vol) if vol else 0.0 for n in (1, 5, 10, 20)}}

    return {
        "years": years, "real": real, "inflation": inflation, "accounts": accts, "used": used, "rows": rows,
        "start_worth": start_worth, "with_plan": with_plan, "plan_ready": plan_ready, "plan_account": plan_acct,
        "first_short": expected["short"], "short_share": sum(1 for s in sims if s["short"]) / len(sims) if sims else 0.0,
        "rate_mode": "global" if setup.get("rate_mode") == "global" else "account",
        "global_rate": setup.get("global_rate", ""), "global_vol": setup.get("global_vol", ""),
        "savings": saving, "save_to": save_to, "runs": runs, "mix": mix,
        "goal": _solve(goal, expected, sims, inflation, today) if goal else None,
        "retire": _retire_outcome(retire, goal, expected, sims, used, inflation, weights_t[0] if goal and weights_t else None) if retire else None,
        "retire_setup": setup.get("retire") or {}, "goal_setup": setup.get("goal") or {},
        "plan_income": values["plan_income"], "plan_end": plan_end, "plan_months": plan_months,
"lumps": lumps, "lump_setup": setup.get("lumps") or [],
        "goal_error": goal_error, "goal_first": weights_t[0] if goal and weights_t else None,
        "span": horizon / 12,
    }


def _retire_outcome(retire, goal, expected, sims, used, inflation, first_unit):
    """Whether the money lasts from retirement to its last month, in each future: every month it grows by the
    investments' mix (by their expected balances then; cash is taken as put to work) with that future's market moves, and pays the
    spending less the incomes running that month. The share of futures it lasts in, the expected path's
    run-out month, what's left (today's dollars), and the saving (the goal's "Saving as" and accounts) that
    makes it last in the chosen share of futures."""
    infl = 1 + inflation / 100
    start, length = retire["months"], retire["length"]
    # In retirement all the money is taken as invested like the investments are then (cash at retirement,
    # like a pile of leftover in checking, would be put to work), weighted by their expected balances.
    by_id = {a["id"]: a for a in used}
    mix_bal = {i: max(v, 0.0) for i, v in expected["retire"][2].items() if by_id[i]["kind"] in INVESTMENT_KINDS}
    if not any(mix_bal.values()):
        mix_bal = {i: max(v, 0.0) for i, v in expected["retire"][2].items()}
    total = sum(mix_bal.values()) or 1.0
    rate = sum(mix_bal[i] * by_id[i]["rate"] for i in mix_bal) / total / 100
    vol = sum(mix_bal[i] * by_id[i]["vol"] for i in mix_bal) / total / 100
    s = vol / math.sqrt(12)
    mu_e, mu_r = math.log(1 + rate) / 12, math.log(1 + rate) / 12 - s * s / 2
    need, incomes_now = [], []
    for k in range(length):
        m = start + k + 1
        spend = retire["spend"] / 12 * infl ** (m / 12)
        income = 0.0
        for i in retire["incomes"]:
            if m >= i["months"]:
                income += i["amount"] * (infl ** (m / 12) if i["real"] else (1 + i["cola"] / 100) ** ((m - i["months"]) // 12))
        need.append(spend - income)
        if k == 0:
            incomes_now = [income, spend]

    def last(w, zs, mu, sd):
        for k in range(length):
            w = w * math.exp(mu + sd * (zs[k] if zs else 0.0)) - need[k]
            if w < 0:
                return False, k, 0.0
        return True, length, w

    def share(x):
        return sum(1 for f in sims if last(f["retire"][0] + x * f["retire"][1], f["shocks"], mu_r, s)[0]) / len(sims)

    now = share(0.0)
    ok, gone, left = last(expected["retire"][0], None, mu_e, 0.0)
    ends = sorted(last(f["retire"][0], f["shocks"], mu_r, s)[2] for f in sims)
    deflate = infl ** ((start + length) / 12)
    target = float(retire["confidence"])
    needed = None
    if goal:
        if now >= target:
            needed = 0.0
        else:
            hi = {"savings": 1.0, "income": 3.0}.get(goal["basis"], 100_000.0)
            if share(hi) >= target:
                lo = 0.0
                for _ in range(16):
                    mid = (lo + hi) / 2
                    if share(mid) >= target:
                        hi = mid
                    else:
                        lo = mid
                needed = hi
    y, m = int(retire["month"][:4]), int(retire["month"][5:])
    gone_key = None if ok else "%d-%02d" % reports.add_months(y, m, gone)
    return {**retire, "share_now": now, "expected_lasts": ok, "expected_gone": gone_key,
            "expected_left": left / deflate, "end_mid": ends[len(ends) // 2] / deflate, "end_low": ends[len(ends) // 10] / deflate,
            "at_retire": expected["retire"][0] / infl ** (start / 12), "at_retire_mid": sorted(f["retire"][0] for f in sims)[len(sims) // 2] / infl ** (start / 12),
            "rate": rate * 100, "vol": vol * 100, "first_gap": need[0] / infl ** ((start + 1) / 12) * 12 if need else None,
            "first_income": incomes_now[0] / infl ** ((start + 1) / 12) * 12 if incomes_now else 0.0,
            "needed": needed, "basis": goal["basis"] if goal else None, "into": goal["into"] if goal else {},
            "first_unit": first_unit, "label": {"0.5": "half", "0.75": "3 in 4", "0.9": "9 in 10"}[retire["confidence"]]}


def _normal_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _solve(goal, expected, sims, inflation, today=None):
    """The answer for the chosen date, with "others": the same question for the same month every 5 years."""
    today = today or date.today()
    out = _solve_at(goal, goal["months"], expected, sims, inflation)
    others = []
    for n in goal["dates"]:
        y, m = reports.add_months(today.year, today.month, n)
        others.append({**_solve_at(goal, n, expected, sims, inflation), "by": _month_key(y, m), "chosen": n == goal["months"]})
    return {**out, "others": others}


def _solve_at(goal, months, expected, sims, inflation):
    """How much a month, saved into the goal's accounts on top of everything else, reaches the goal `months`
    from now: on the expected path, or in 3 of 4 / 9 of 10 futures. Each future's measure at that date is its
    value without the extra plus the extra times what was saved grows to in it, so the answer is exact for
    the simulated futures (backup draws aside)."""
    years = months / 12
    target = goal["amount"] * ((1 + inflation / 100) ** years if goal["real"] else 1.0)
    base, per = expected["goal"][months]
    futures = [s["goal"][months] for s in sims]
    if goal["confidence"] == "expected":
        needed = (target - base) / per if per else None
    else:
        share = 1 - float(goal["confidence"])  # e.g. 9 in 10 reach it: the 10th percentile must
        lo = 0.0
        helped = [(target - v) / f for v, f in futures if f > 0]
        hi = max(max(helped, default=0.0), 0.0) * 1.01 + 1e-9
        if _quantile([v + hi * f for v, f in futures], share) < target:
            hi = None
        elif _quantile([v for v, _ in futures], share) >= target:
            hi = 0.0
        else:
            for _ in range(60):
                mid = (lo + hi) / 2
                if _quantile([v + mid * f for v, f in futures], share) >= target:
                    hi = mid
                else:
                    lo = mid
        needed = hi
    shown = (lambda v: v / (1 + inflation / 100) ** years) if goal["real"] else (lambda v: v)
    reach_now = sum(1 for v, _ in futures if v >= target) / len(futures) if futures else 0.0
    if goal["basis"] == "savings" and needed is not None and needed > 1:
        needed = None  # more than everything the month has left over
    return {**goal, "target": target, "needed": None if needed is None else max(needed, 0.0),
            "on_track": needed is not None and needed <= 0, "label": CONFIDENCE[goal["confidence"]],
            "expected_without": shown(base), "reach_without": reach_now}
