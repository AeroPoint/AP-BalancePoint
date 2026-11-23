"""Projection page: growth rates from history or defaults, the likely range, and the Plan running through it
(made-up data)."""
from datetime import date

from budget import budgeting, projection
from budget.reports import add_months

from conftest import account

TODAY = date(2026, 11, 15)


def balance(conn, acct, month, amount):
    conn.execute("INSERT INTO balances (account_id, month, amount, as_of) VALUES (?, ?, ?, ?)",
                 (acct, month, amount, f"{month}-28"))


def history(conn, acct, months, start=10_000.0, monthly=0.005, jump_at=None):
    y, m, amount = 2023, 10, start
    for i in range(months):
        balance(conn, acct, f"{y}-{m:02d}", round(amount, 2))
        y, m = add_months(y, m, 1)
        amount *= 1 + monthly
        if i == jump_at:
            amount += 5000  # money moved in that nothing recorded: not growth


def test_history_sets_the_rate_only_with_three_years_and_skips_jumps(conn):
    long_one = account(conn, "Brokerage A", "brokerage")
    short_one = account(conn, "Brokerage B", "brokerage")
    history(conn, long_one, 38, jump_at=10)
    history(conn, short_one, 20)
    rate, vol, used = projection.history_rate(conn, long_one, {})
    assert used == 36 and abs(rate - 6.2) < 0.1 and vol < 0.5  # 0.5% a month, the jump left out
    accts = {a["name"]: a for a in projection.accounts(conn, {}, TODAY)}
    assert accts["Brokerage A"]["rate"] == rate and "from 36 months" in accts["Brokerage A"]["source"]
    assert accts["Brokerage B"]["rate"] == 7.0 and "36 are needed" in accts["Brokerage B"]["source"]


def test_expected_growth_range_and_settings(conn, client):
    fund = account(conn, "Fund", "brokerage")
    cash = account(conn, "Checking")
    balance(conn, fund, "2026-10", 10_000)
    balance(conn, cash, "2026-10", 1_000)
    conn.commit()
    setup = {"years": 2, "accounts": {str(fund): {"rate": "10", "vol": "0"}}}
    p = projection.project(conn, setup, TODAY, runs=50)
    assert [r["year"] for r in p["rows"]] == [2027, 2028]
    assert abs(p["rows"][0]["worth"] - 12_000) < 1 and abs(p["rows"][1]["worth"] - 13_100) < 1
    assert p["rows"][1]["low"] == p["rows"][1]["high"] == p["rows"][1]["mid"]  # nothing swings: no range

    setup["accounts"][str(fund)]["vol"] = "20"
    p = projection.project(conn, setup, TODAY, runs=200)
    last = p["rows"][-1]
    assert last["low"] < last["worth"] < last["high"]
    assert projection.project(conn, setup, TODAY, runs=200)["rows"][-1]["low"] == last["low"]  # same seed, same page

    setup.update(real=True, inflation="10")
    assert abs(projection.project(conn, setup, TODAY, runs=10)["rows"][0]["worth"] - (10_000 * 1.1 + 1_000) / 1.1) < 1
    setup = {"rate_mode": "global", "global_rate": "0", "global_vol": "0", "accounts": {str(cash): {"on": False}}}
    p = projection.project(conn, setup, TODAY, runs=10)
    assert [a["name"] for a in p["used"]] == ["Fund"] and abs(p["rows"][0]["worth"] - 10_000) < 0.01

    client.post("/projection", data={"years": "5", "account": [str(fund), str(cash)], f"on-{fund}": "1",
                                     f"rate-{fund}": "4", "rate_mode": "account"})
    saved = projection.load_setup(conn)
    assert saved["years"] == "5" and saved["accounts"][str(cash)]["on"] is False
    html = client.get("/projection").get_data(as_text=True)
    assert "Net worth by year" in html and "set by you: 4.0%" in html and 'href="/projection"' in html


def test_paychecks_keep_contributing_and_loans_pay_down(conn):
    k401 = account(conn, "401k", "retirement")
    loan = account(conn, "Car Loan", "loan")
    chk = account(conn, "Checking")
    balance(conn, k401, "2026-10", 50_000)
    conn.execute("""INSERT INTO paycheck_savings (pattern, account_id, start_date, base_pay, employee_pct, match_rate, match_cap_pct)
                    VALUES ('ACME PAYROLL', ?, '2025-01-01', 1000, 10, 50, 10)""", (k401,))
    for month in range(1, 13):
        y, m = add_months(2025, 11, month - 1)
        conn.execute("""INSERT INTO transactions (account_id, date, effective_date, amount, name, raw_description, dedupe_key)
                        VALUES (?, ?, ?, 3000, 'Paycheck', 'ACME PAYROLL', ?)""", (chk, f"{y}-{m:02d}-15", f"{y}-{m:02d}-15", f"p{month}"))
    conn.execute("""INSERT INTO loan_terms (account_id, label, principal, annual_rate, term_months, start_date)
                    VALUES (?, 'car', 12000, 0, 24, '2026-01-01')""", (loan,))
    conn.commit()
    setup = {"accounts": {str(k401): {"rate": "0", "vol": "0"}}, "years": 2}
    p = projection.project(conn, setup, TODAY, runs=5)
    acct = {a["name"]: a for a in p["accounts"]}
    assert acct["401k"]["monthly_in"] == 150  # 10% of 1,000 plus half of it matched
    assert abs(p["rows"][0]["accounts"][k401] - (50_000 + 12 * 150)) < 0.01
    assert p["rows"][1]["accounts"][loan] == 0  # the 24-month loan is paid off by the end of 2027


def test_the_plan_runs_through_it_with_backups_and_the_savings_goal(conn):
    chk = account(conn, "Checking")
    backup = account(conn, "Savings", "savings")
    goal = account(conn, "Fund", "brokerage")
    for acct, amount in ((chk, 2000), (backup, 6000), (goal, 0)):
        balance(conn, acct, "2026-10", amount)
    for key, value in (("plan_income", 5000), ("plan_fixed", 3000), ("flex_target", 2500), ("plan_nonmonthly", 0),
                       ("plan_buffer", 1000), ("plan_account", chk), ("plan_backup_account", backup),
                       (budgeting.PLAN_THROUGH, "2028-11")):
        budgeting.set_setting(conn, key, value)
    conn.commit()
    zero = {str(a): {"rate": "0", "vol": "0"} for a in (chk, backup, goal)}
    p = projection.project(conn, {"years": 2, "accounts": zero}, TODAY, runs=5)  # 500 short a month
    assert p["with_plan"] and p["first_short"] == "2028-02"  # 2 months down to the cushion, then 12 drawing 500 from 6,000
    assert p["rows"][0]["accounts"][backup] == 6000 - 5000
    off = projection.project(conn, {"years": 2, "plan": False, "accounts": zero}, TODAY, runs=5)
    assert not off["with_plan"] and off["rows"][-1]["accounts"][chk] == 2000

    budgeting.set_setting(conn, "flex_target", 1500)
    for key, value in ((budgeting.PLAN_MODE, "savings"), ("plan_savings", 500), ("plan_savings_account", goal)):
        budgeting.set_setting(conn, key, value)
    p = projection.project(conn, {"years": 1, "accounts": zero}, TODAY, runs=5)  # 5000 - 3000 - 500 saved = 1500 flexible
    assert p["first_short"] is None and p["rows"][0]["accounts"][goal] == 6000 and p["savings"] == 500


def test_what_would_it_take_solves_for_the_monthly_saving(conn, client):
    fund = account(conn, "Fund", "brokerage")
    cash = account(conn, "Checking")
    balance(conn, fund, "2026-10", 0.01)
    balance(conn, cash, "2026-10", 500)
    conn.commit()
    flat = {"accounts": {str(fund): {"rate": "0", "vol": "0"}}, "years": 1,
            "goal": {"amount": 12_000, "by": "2027-11", "into": str(fund), "measure": str(fund), "confidence": "expected"}}
    g = projection.project(conn, flat, TODAY, runs=20)["goal"]
    assert abs(g["needed"] - 1000) < 0.01  # 12 months of 1,000, no growth

    flat["goal"]["measure"] = "worth"  # net worth already has the 500 in checking
    assert abs(projection.project(conn, flat, TODAY, runs=20)["goal"]["needed"] - 11_500 / 12) < 0.01
    flat["goal"].update(measure=str(fund), real=True)
    p = projection.project(conn, {**flat, "inflation": "10"}, TODAY, runs=20)
    assert abs(p["goal"]["target"] - 13_200) < 0.01 and abs(p["goal"]["needed"] - 1100) < 0.01  # raised by a year of 10%

    swinging = {"accounts": {str(fund): {"rate": "7", "vol": "15"}}, "years": 1,
                "goal": {"amount": 500_000, "by": "2046-11", "into": str(fund), "measure": str(fund)}}
    answers = {}
    for level in ("expected", "0.75", "0.9"):
        swinging["goal"]["confidence"] = level
        answers[level] = projection.project(conn, swinging, TODAY)["goal"]["needed"]
    assert answers["expected"] < answers["0.75"] < answers["0.9"]
    assert 800 < answers["expected"] < 1100  # about what 7% a year needs for 20 years

    swinging["goal"].update(amount=400, measure="worth")  # the 500 in checking already covers it
    assert projection.project(conn, swinging, TODAY, runs=20)["goal"]["on_track"]

    other = account(conn, "Other Fund", "retirement")
    balance(conn, other, "2026-10", 0.01)
    conn.commit()
    client.post("/projection/goal", data={"amount": "$250,000", "by": "2040-01", "real": "1", "confidence": "0.9",
                                          "account": [str(fund), str(cash), str(other)], f"measure-{fund}": "1",
                                          f"share-{fund}": "100"})
    saved = projection.load_setup(conn)["goal"]
    assert saved["amount"] == 250_000 and saved["real"] and saved["confidence"] == "0.9"
    assert saved["measure"] == [str(fund)] and saved["into"] == {str(fund): "100"}
    html = client.get("/projection").get_data(as_text=True)
    assert "a month</b> into Fund" in html and "in 9 of 10 futures" in html and "How this works" in html

    # Split 60/40 across two accounts, both counted (the second because it's saved into), at 0% and no swings.
    split = {"accounts": {str(fund): {"rate": "0", "vol": "0"}, str(other): {"rate": "0", "vol": "0"}}, "years": 1,
             "goal": {"amount": 12_000, "by": "2027-11", "into": {str(fund): "60", str(other): "40"}, "measure": [str(fund)]}}
    g = projection.project(conn, split, TODAY, runs=5)["goal"]
    assert g["measure"] == sorted([fund, other]) and abs(g["into"][fund] - 0.6) < 1e-9
    assert abs(g["needed"] - (12_000 - 0.02) / 12) < 0.01
    client.post("/projection/goal", data={"amount": "12000", "by": "2027-11", "account": [str(fund), str(other)],
                                          f"measure-{fund}": "1", f"share-{fund}": "60", f"share-{other}": "40"})
    assert "split Fund 60%, Other Fund 40%" in client.get("/projection").get_data(as_text=True)
    client.post("/projection/goal", data={"clear": "1"})
    assert "goal" not in projection.load_setup(conn)


def test_how_bumpy_drawdowns_chance_behind_and_n0(conn, client):
    fund = account(conn, "Fund", "brokerage")
    balance(conn, fund, "2026-10", 100_000)
    conn.commit()
    p = projection.project(conn, {"accounts": {str(fund): {"rate": "7", "vol": "15"}}, "years": 20}, TODAY)
    mix = p["mix"]
    assert abs(mix["n0"] - 7.1) < 0.2  # (0.15 / (ln 1.07 - 0.15^2 / 2))^2
    assert mix["behind_by_year"][1] > mix["behind_by_year"][5] > mix["behind_by_year"][20] > 0
    assert 0.1 < mix["drop_typical"] < mix["drop_bad"] < 0.8
    assert p["rows"][0]["behind"] > p["rows"][-1]["behind"]
    html = client.get("/projection").get_data(as_text=True)
    assert "How bumpy the ride is" in html and "N0" in html


def test_after_the_plans_end_the_planned_month_carries_on_without_the_changes(conn, client):
    chk = account(conn, "Checking")
    fund = account(conn, "Fund", "brokerage")
    balance(conn, chk, "2026-10", 2000)
    balance(conn, fund, "2026-10", 1000)
    for key, value in (("plan_income", 5000), ("plan_fixed", 3000), ("flex_target", 1500), ("plan_account", chk)):
        budgeting.set_setting(conn, key, value)
    conn.execute("INSERT INTO plan_items (label, amount, start_month) VALUES ('Time off work', -300, '2027-01')")  # no end
    conn.commit()
    setup = {"years": 3, "accounts": {str(fund): {"rate": "0", "vol": "0"}}}
    p = projection.project(conn, setup, TODAY, runs=5)  # plan ends 2027-11 (the next 12 months)
    assert p["plan_end"] == "2027-11" and [r["key"] for r in p["rows"]] == ["2027-11", "2028-11", "2029-11"]
    first_year = 2000 + 12 * 500 - 11 * 300  # the change runs Jan through Nov 2027
    assert p["rows"][0]["accounts"][chk] == first_year
    assert p["rows"][2]["accounts"][chk] == first_year + 24 * 500  # then the planned month as it is, without it

    client.post("/plan/settings", data={"plan_through": "2028-11"})
    p = projection.project(conn, setup, TODAY, runs=5)
    assert p["rows"][1]["accounts"][chk] == first_year + 12 * 200
    assert len(budgeting.project(conn, today=TODAY)["rows"]) == 24
    plan_html = client.get("/plan").get_data(as_text=True)
    assert "Through Nov 2028" in plan_html and 'name="plan_through" value="2028-11"' in plan_html
    assert "then the planned month as it is now" in client.get("/projection").get_data(as_text=True)
    client.post("/plan/settings", data={"plan_through": ""})
    assert budgeting.plan_end(conn, TODAY) == ("2027-11", 12, False)


def test_the_saving_can_be_a_share_of_income_or_of_what_the_month_leaves_over(conn, client):
    chk = account(conn, "Checking")
    fund = account(conn, "Fund", "brokerage")
    balance(conn, chk, "2026-10", 1000)
    balance(conn, fund, "2026-10", 0.01)
    for key, value in (("plan_income", 5000), ("plan_fixed", 3000), ("flex_target", 1500), ("plan_account", chk),
                       (budgeting.PLAN_THROUGH, "2028-11")):
        budgeting.set_setting(conn, key, value)
    conn.commit()
    flat = {str(a): {"rate": "0", "vol": "0"} for a in (chk, fund)}

    def solve(**goal):
        base = {"amount": 12_000, "by": "2027-11", "into": {str(fund): 100}, "measure": [str(fund)]}
        return projection.project(conn, {"years": 2, "accounts": flat, "goal": {**base, **goal}}, TODAY, runs=5)

    g = solve(basis="income", income=120_000)["goal"]
    assert abs(g["needed"] - 0.10) < 1e-6  # 10% of 10,000 a month
    p = solve(basis="income", income=120_000, amount=24_000, by="2028-11", **{"raise": 10})
    assert abs(p["goal"]["needed"] - 24_000 / (12 * 10_000 + 12 * 11_000)) < 1e-6 and p["goal_first"] == 10_000
    assert abs(solve(basis="income")["goal"]["needed"] - 12_000 / (12 * 5000)) < 1e-6  # blank: the Plan's income

    g = solve(basis="savings", amount=3000)["goal"]  # the month leaves 500 over
    assert abs(g["needed"] - 0.5) < 1e-5
    assert solve(basis="savings", amount=7000)["goal"]["needed"] is None  # more than all of it
    assert solve(basis="savings", measure=[str(fund), str(chk)])["goal"]["needed"] is None  # just moves money around
    assert projection.project(conn, {"plan": False, "accounts": flat, "goal": {
        "amount": 3000, "by": "2027-11", "into": {str(fund): 100}, "basis": "savings"}}, TODAY, runs=5)["goal_error"]

    client.post("/projection/goal", data={"amount": "3000", "by": "2027-11", "basis": "savings", "account": [str(fund)],
                                          f"measure-{fund}": "1", f"share-{fund}": "100"})
    html = client.get("/projection").get_data(as_text=True)
    assert "of what you save</b>" in html
    client.post("/projection/goal", data={"amount": "12000", "by": "2027-11", "basis": "income", "income": "$120,000",
                                          "raise": "3", "account": [str(fund)], f"share-{fund}": "100"})
    assert projection.load_setup(conn)["goal"]["income"] == 120_000
    assert "of income</b> ($120,000 a year, growing 3.0% a year" in client.get("/projection").get_data(as_text=True)


def test_the_goal_is_also_answered_for_other_dates_and_contributions_average_from_their_start(conn, client):
    fund = account(conn, "Fund", "brokerage")
    balance(conn, fund, "2026-10", 0.01)
    conn.commit()
    setup = {"accounts": {str(fund): {"rate": "0", "vol": "0"}}, "years": 1,
             "goal": {"amount": 120_000, "by": "2036-11", "into": {str(fund): 100}, "measure": [str(fund)], "confidence": "0.9"}}
    g = projection.project(conn, setup, TODAY, runs=20)["goal"]
    by = {o["by"]: o["needed"] for o in g["others"]}
    assert list(by)[:3] == ["2031-11", "2036-11", "2041-11"] and len(by) == 8
    assert abs(by["2036-11"] - 1000) < 0.01 and abs(by["2031-11"] - 2000) < 0.01  # half the time, twice the saving
    assert [o["chosen"] for o in g["others"]].count(True) == 1
    client.post("/projection/goal", data={"amount": "120000", "by": "2036-11", "confidence": "0.9", "account": [str(fund)],
                                          f"measure-{fund}": "1", f"share-{fund}": "100"})
    assert "The same goal by other dates" in client.get("/projection").get_data(as_text=True)
    assert projection._monthly({"2026-01": 100, "2026-10": 100}, TODAY) == 20  # Jan through Oct: 10 months


def test_money_going_in_with_a_raise_and_dates_and_a_property_sale(conn, client):
    fund = account(conn, "Fund", "brokerage")
    hsa = account(conn, "HSA", "hsa")
    home = account(conn, "Townhouse", "property")
    loan = account(conn, "Townhouse Loan", "loan")
    for acct, amount in ((fund, 0.01), (hsa, 0.01), (home, 500_000)):
        balance(conn, acct, "2026-10", amount)
    conn.execute("""INSERT INTO loan_terms (account_id, label, principal, annual_rate, term_months, start_date)
                    VALUES (?, 'loan', 240000, 0, 240, '2026-11-01')""", (loan,))  # 1,000 a month off, no interest
    conn.commit()
    zero = {str(a): {"rate": "0", "vol": "0"} for a in (fund, home)}
    zero[str(hsa)] = {"rate": "0", "vol": "0", "add_in": 100, "add_raise": "10", "add_from": "2027-01", "add_until": "2028-12"}
    setup = {"years": 3, "plan": False, "accounts": zero,
             "lumps": [{"label": "Sell the townhouse", "month": "2027-08", "amount": 500_000, "costs": "6",
                        "payoff": str(loan), "property": str(home), "into": str(fund)}]}
    p = projection.project(conn, setup, TODAY, runs=5)
    hsa_end = {r["key"]: r["accounts"][hsa] for r in p["rows"]}
    assert abs(hsa_end["2027-11"] - (0.01 + 11 * 100)) < 0.01  # Jan through Nov 2027
    assert abs(hsa_end["2029-11"] - (0.01 + 12 * 100 + 12 * 110)) < 0.01  # a 10% raise in its second year, then it stops
    sale = p["lumps"][0]
    assert sale["owed"] == 240_000 - 8 * 1000  # 8 payments, Dec through Jul
    assert abs(sale["net"] - (500_000 * 0.94 - 232_000)) < 0.01
    last = p["rows"][-1]["accounts"]
    assert last[loan] == 0 and last[home] == 0 and abs(last[fund] - (0.01 + sale["net"])) < 0.01

    client.post("/projection/lumps", data={"label": "Windfall", "month": "2027-03", "amount": "$1,000", "into": str(fund)})
    client.post("/projection", data={"years": "3", "account": [str(hsa)], f"on-{hsa}": "1", f"in-{hsa}": "375",
                                     f"raise-{hsa}": "2.5", f"from-{hsa}": "2027-01", f"until-{hsa}": "2057-01"})
    saved = projection.load_setup(conn)
    assert saved["lumps"][0]["amount"] == 1000 and saved["accounts"][str(hsa)]["add_in"] == 375
    html = client.get("/projection").get_data(as_text=True)
    assert "Lump sums" in html and "Windfall" in html and "Money going in" in html
    client.post("/projection/lumps", data={"delete": "1"})
    assert projection.load_setup(conn)["lumps"] == []


def test_half_the_futures_is_below_the_expected_path(conn):
    fund = account(conn, "Fund", "brokerage")
    balance(conn, fund, "2026-10", 100_000)
    conn.commit()
    setup = {"accounts": {str(fund): {"rate": "7", "vol": "15"}}, "years": 1,
             "goal": {"amount": 1_000_000, "by": "2056-11", "into": {str(fund): 100}, "measure": [str(fund)]}}
    needed = {}
    for level in ("expected", "0.5"):
        setup["goal"]["confidence"] = level
        needed[level] = projection.project(conn, setup, TODAY)["goal"]["needed"]
    assert needed["0.5"] > needed["expected"]  # a typical future trails the every-rate-exactly path


def test_retirement_the_money_lasts_or_runs_out_and_what_it_takes(conn, client):
    fund = account(conn, "Fund", "brokerage")
    balance(conn, fund, "2026-10", 1_000_000)
    conn.commit()
    setup = {"years": 5, "inflation": "0", "accounts": {str(fund): {"rate": "0", "vol": "0"}},
             "retire": {"month": "2027-11", "until": "2037-11", "spend": 120_000, "confidence": "0.75"}}
    rt = projection.project(conn, setup, TODAY, runs=20)["retire"]
    assert rt["share_now"] == 0 and not rt["expected_lasts"]  # 10,000 a month for 120 months is 1.2M
    assert rt["expected_gone"] == "2036-03"  # 1M lasts 100 months
    assert rt["needed"] is None and rt["basis"] is None  # no "what would it take" set up

    setup["retire"]["incomes"] = [{"label": "Pension", "amount": 2000, "from": "2027-01"}]
    rt = projection.project(conn, setup, TODAY, runs=20)["retire"]
    assert rt["share_now"] == 1 and abs(rt["expected_left"] - 40_000) < 0.01 and abs(rt["first_income"] - 24_000) < 0.01

    setup["retire"]["incomes"] = [{"label": "Pension", "amount": 2000, "from": "2032-11", "kind": "nominal", "cola": "0"}]
    setup["goal"] = {"amount": 1, "by": "2027-11", "basis": "flat", "into": {str(fund): 100}, "measure": [str(fund)]}
    rt = projection.project(conn, setup, TODAY, runs=20)["retire"]
    assert rt["share_now"] == 0  # the pension pays the last 61 months: 1.2M - 122,000 = 1.078M needed
    assert abs(rt["needed"] - 78_000 / 12) < 1  # saved monthly for the 12 months before retiring

    client.post("/projection/retire", data={"month": "2057-01", "spend": "$200,000", "until": "2093-07", "confidence": "0.75"})
    client.post("/projection/retire", data={"income_label": "Social Security", "income_amount": "2,900", "income_from": "2065-07",
                                            "income_kind": "real"})
    saved = projection.load_setup(conn)["retire"]
    assert saved["spend"] == 200_000 and saved["incomes"][0]["amount"] == 2900
    html = client.get("/projection").get_data(as_text=True)
    assert "does the money last?" in html and "Social Security" in html and "The first year:" in html
    client.post("/projection/retire", data={"delete_income": "1"})
    assert projection.load_setup(conn)["retire"]["incomes"] == []


def test_a_sale_can_keep_part_in_another_account(conn):
    fund = account(conn, "Fund", "brokerage")
    cash = account(conn, "Savings", "savings")
    balance(conn, fund, "2026-10", 0.01)
    balance(conn, cash, "2026-10", 0.01)
    conn.commit()
    zero = {str(a): {"rate": "0", "vol": "0"} for a in (fund, cash)}
    setup = {"years": 1, "plan": False, "accounts": zero,
             "lumps": [{"label": "Sale", "month": "2027-03", "amount": 100_000, "into": str(fund), "keep": 20_000, "keep_into": str(cash)}]}
    row = projection.project(conn, setup, TODAY, runs=5)["rows"][0]["accounts"]
    assert abs(row[cash] - 20_000.01) < 0.001 and abs(row[fund] - 80_000.01) < 0.001
