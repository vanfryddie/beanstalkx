"""Cross-training standards: the five uploads, the replay, the day plan,
and the page.

The engine is tested on a site small enough to work out on paper: one
process (Pack) owned by PackDept, five veterans at 100 an hour, a planned
6,000 units on a 10-hour shift. Veterans make 5,000, so the gap is 1,000;
a cross-trainee does 80 an hour, 800 a shift, so two are needed. Every
verdict below follows from moving one of those facts, which is the
point: the same evidence must give the same verdict, and the verdict
must move when the evidence does.
"""
import csv, io, json, os, sys
from datetime import date, timedelta
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("LDIS_BEDROCK_MODEL_ID", None)
import db, application, bedrock_client, xt_planning as X

fails = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  " + str(detail)) if detail and not cond else ""))
    if not cond:
        fails.append(name)


TODAY = date(2026, 12, 1)
HISTORY = [(date(2026, 11, 20) + timedelta(days=i)).isoformat() for i in range(10)]
FUTURE = "2026-12-02"


def world(pick_n=10, pick_need=5, ship_n=0, ship_need=0, xt_on_pack=2, vets=5, central_days=(), stranger=False,
          vet_units=1000, xt_units=800):
    """The paper site. `pick_need` is how many of Pick's people its own
    work needs, so Pick can spare pick_n - pick_need."""
    hours, roster, cal, pday, aday = [], [], [], [], []

    def person(login, dept, processes):
        roster.append({"employee_login": login, "shift_pattern": "DTEST", "shift": "early"})
        for p in processes:
            hours.append({"employee_login": login, "fclm_mapped": dept, "merged_function": p,
                          "trained_status": "Trained", "shift_pattern": "DTEST", "shift": "early"})
    for i in range(vets):
        person(f"vet{i}", "PackDept", ["Pack"])
    for i in range(pick_n):
        person(f"pick{i}", "Pick", ["PickWork"] + (["Pack"] if i < xt_on_pack else []))
    for i in range(ship_n):
        person(f"ship{i}", "Ship", ["ShipWork"])
    for d in HISTORY + [FUTURE]:
        cal.append({"shift_code": "DTEST", "side": "OB", "shift": "early", "work_date": d, "hours": 10.0,
                    "pattern": "Central" if d in central_days else "Day"})
    for d in HISTORY:
        for i in range(vets):
            aday.append({"work_date": d, "shift": "early", "employee_login": f"vet{i}", "process": "Pack",
                         "units": vet_units, "hours": 10})
        for i in range(pick_n):
            on_pack = i < xt_on_pack
            aday.append({"work_date": d, "shift": "early", "employee_login": f"pick{i}",
                         "process": "Pack" if on_pack else "PickWork",
                         "units": xt_units if on_pack else 1000, "hours": 10})
        for i in range(ship_n):
            aday.append({"work_date": d, "shift": "early", "employee_login": f"ship{i}", "process": "ShipWork",
                         "units": 1000, "hours": 10})
        if stranger:
            # Someone with no Hours on Function row: no home department.
            aday.append({"work_date": d, "shift": "early", "employee_login": "nobody", "process": "Pack",
                         "units": 900, "hours": 10})
        units = vets * vet_units + xt_on_pack * xt_units
        # Planned at 90 an hour: the mix of 100s and 80s runs at about
        # 94, so a shift that makes its units also makes its rate.
        pday.append({"work_date": d, "shift": "early", "process": "Pack", "department": "PackDept",
                     "units": units, "hours": (vets + xt_on_pack) * 10, "plan_units": 6000, "plan_rate": 90})
        pday.append({"work_date": d, "shift": "early", "process": "PickWork", "department": "Pick",
                     "units": pick_need * 1000, "hours": pick_need * 10, "plan_units": pick_need * 1000,
                     "plan_rate": 100})
        if ship_n:
            pday.append({"work_date": d, "shift": "early", "process": "ShipWork", "department": "Ship",
                         "units": ship_need * 1000, "hours": ship_need * 10, "plan_units": ship_need * 1000,
                         "plan_rate": 100})
    return X.Prepared({"roster": roster, "hours": hours, "calendar": cal, "process_day": pday,
                       "associate_day": aday}, today=TODAY, window_weeks=8, shift_hours=9.5)


def cell(prep, target, sources=("Pick",)):
    paths = [{"process": "Pack", "shift": "early", "target": target / len(sources),
              "source_departments": [s]} for s in sources]
    result = X.evaluate(prep, paths, {})
    return result["cells"][("Pack", "early")]


print("1. The replay, on paper")
prep = world()
check("veterans run at 100 an hour", prep.rate("pack", "vet")[0] == 100.0)
check("cross-trainees at 80", prep.rate("pack", "xt")[0] == 80.0)
check("Pick can spare 5 a day", all(prep.dept_spare("pick", d, "early") == 5 for d in HISTORY))
c = cell(prep, 2)
check("two cross-trainees cover every shift: keep", c["verdict"] == "keep" and c["coverage"] == 1.0, c["verdict"])
check("the smallest target that does is 2", c["best"] == 2, c.get("best"))
c = cell(prep, 1)
check("one is not enough: increase to 2", c["verdict"] == "increase" and c["new_target"] == 2
      and c["coverage"] == 0.0, (c["verdict"], c.get("new_target")))
c = cell(prep, 10)
check("ten is more than the work needs: decrease to 2", c["verdict"] == "decrease" and c["new_target"] == 2,
      (c["verdict"], c.get("new_target")))
c = cell(world(xt_on_pack=4), 10)
check("but never below the most actually used on one shift (4)", c["verdict"] == "decrease"
      and c["new_target"] == 4 and c["peak_xt"] == 4, (c["verdict"], c.get("new_target"), c.get("peak_xt")))
curve = [cov for _t, cov in cell(prep, 2)["curve"]]
check("coverage never falls as the target rises", curve == sorted(curve), curve)

c = cell(world(pick_need=10, ship_n=10, ship_need=5), 2)
check("when Pick can spare nobody and Ship can: switch to Ship", c["verdict"] == "switch"
      and c["alternative"]["department"] == "Ship" and c["new_target"] == 2,
      (c["verdict"], c.get("alternative")))
check("and the evidence says Pick could lend on 0 of 10 shifts",
      any("Pick could lend on 0 of 10" in line for line in c["evidence"]), c["evidence"])
c = cell(world(pick_need=10), 2)
check("when nobody can spare anyone: hire, not train", c["verdict"] == "hire", c["verdict"])
check("one more veteran closes a 1,000-unit gap at 100 an hour over 10 hours", c.get("hire") == 1, c.get("hire"))
# Four veterans leave a 2,000 gap: 2.5 cross-trainees' worth. Split
# between Pick (never spares anyone) and Ship, 5 are needed to get 2.5
# from Ship; Ship alone needs 3. Saving 2 trained people is a switch.
c = cell(world(pick_need=10, ship_n=10, ship_need=5, vets=4), 2, sources=("Pick", "Ship"))
check("two sources where one can never lend: train only from the one that can",
      c["verdict"] == "switch" and c["alternative"]["department"] == "Ship"
      and application._xt_change_headline(c).startswith("Train only Ship"), (c["verdict"], c.get("alternative")))
paths = [{"process": "Nothing", "shift": "early", "target": 3, "source_departments": ["Pick"]}]
check("a standard with no volume reads 'no data', not a verdict",
      X.evaluate(prep, paths, {})["cells"][("Nothing", "early")]["verdict"] == "no_data")
r = X.evaluate(prep, [{"process": "Pack", "shift": "early", "target": 2, "source_departments": ["Pick"]}],
               {"coverage_bar": 1.0})
check("the bar is a setting, and raising it changes nothing that already meets 100%",
      r["cells"][("Pack", "early")]["verdict"] == "keep")
check("filters: a department that owns nothing here filters everything out",
      not X.evaluate(prep, [{"process": "Pack", "shift": "early", "target": 2, "source_departments": ["Pick"]}],
                     {}, department="Ship")["cells"])

print("\n2. The day plan, on paper")
dp = X.day_plan(prep, "Pack", "early", FUTURE, 6000, absence_pct=20)
check("veterans: 5 scheduled, less 20% = 4 available", dp["vets"]["scheduled"] == 5 and dp["vets"]["available"] == 4.0,
      dp["vets"])
check("they cover 4 x 10h x 100 = 4,000", dp["vet_units"] == 4000, dp["vet_units"])
pick = next(l for l in dp["lenders"] if l["department"] == "Pick")
check("Pick's own work that day defaults to its same-weekday average (5,000)",
      pick["own_work"][0]["volume"] == 5000 and pick["own_work"][0]["basis"] == "same-weekday average", pick["own_work"])
check("which needs 5 of its 8 available people, leaving 3 spare", pick["own_need_heads"] == 5.0
      and pick["people_available"] == 8.0 and pick["spare"] == 3.0, pick)
check("2 trained, 1.6 available: 1 can move", pick["available"] == 1.6 and pick["deployable"] == 1, pick)
check("so 1 moves, 1,200 units stay uncovered, and that is 2 veterans to hire",
      dp["xt_heads"] == 1 and dp["shortfall_units"] == 1200 and dp["hire"] == 2,
      (dp["xt_heads"], dp["shortfall_units"], dp["hire"]))
dp = X.day_plan(prep, "Pack", "early", FUTURE, 6000, absence_pct=0)
check("with nobody absent: 5 veterans, 2 moved, nothing short", dp["vet_units"] == 5000 and dp["xt_heads"] == 2
      and dp["shortfall_units"] == 0 and dp["hire"] == 0, (dp["vet_units"], dp["xt_heads"], dp["shortfall_units"]))
dp = X.day_plan(prep, "Pack", "early", FUTURE, 6000, absence_pct=0, other_volumes={"pick|pickwork": 10000})
check("an entered volume for Pick's own work leaves it nobody to lend", next(
    l for l in dp["lenders"] if l["department"] == "Pick")["deployable"] == 0 and dp["shortfall_units"] == 1000,
      dp["shortfall_units"])
check("history: 10 past shifts at this volume, all met plan, with 5 veterans and 2 from Pick",
      len(dp["history"]) == 10 and dp["history_met"] == 10 and dp["typical"] == {"vets": 5.0, "xt": {"Pick": 2.0}},
      (len(dp["history"]), dp["history_met"], dp["typical"]))
check("absence is measured where it can be: everyone came in, so 0%",
      X.measured_absence(prep, "packdept", "early")[0] in (None, 0.0))

print("\n2b. The labour mix, on paper")
mix = X.labour_mix(prep, HISTORY[0], HISTORY[-1])
pack = next(r for r in mix["detail"] if r["process"] == "Pack")
check("veterans: 500 hours, 71% of Pack's", pack["vet"]["hours"] == 500 and pack["vet_share"] == 0.714,
      (pack["vet"]["hours"], pack["vet_share"]))
check("cross-trainees: 200 hours, 29%", pack["xt"]["hours"] == 200 and pack["xt_share"] == 0.286)
check("veterans at 100 an hour are 111% of a 90 plan", pack["vet"]["rate"] == 100 and pack["vet"]["pct"] == 111.1,
      pack["vet"])
check("cross-trainees at 80 are 89%", pack["xt"]["rate"] == 80 and pack["xt"]["pct"] == 88.9, pack["xt"])
check("and they came from Pick: 2 people, 200 hours",
      pack["by_dept"] == [{"department": "Pick", "hours": 200.0, "people": 2, "rate": 80.0, "pct": 88.9,
                           "plan_cover": 1.0}], pack["by_dept"])
early = mix["overview"][0]
pickwork = next(r for r in mix["detail"] if r["process"] == "PickWork")
check("the shift total weighs each process by its own plan",
      early["shift"] == "early" and early["vet"]["pct"] == round(100 * (5000 * 10 + 8000 * 10) /
                                                                 (500 * 90 + 800 * 100), 1), early["vet"])
check("indirect time and unplanned work are left out", "Indirect" not in {r["process"] for r in mix["detail"]})
check("a department filter keeps only the processes it owns",
      {r["process"] for r in X.labour_mix(prep, HISTORY[0], HISTORY[-1], department="PackDept")["detail"]} == {"Pack"})
check("a shift with no work is empty, not an error", X.labour_mix(prep, HISTORY[0], HISTORY[-1], shift="late")["detail"] == [])
check("a period outside the data is empty", X.labour_mix(prep, "2025-01-01", "2025-01-07")["overview"] == [])
mix = X.labour_mix(world(central_days=HISTORY[:4]), HISTORY[0], HISTORY[-1])
shifts = {o["shift"]: o for o in mix["overview"]}
check("days on a Central code are reported as Central", set(shifts) == {"early", "central"}
      and shifts["central"]["vet"]["hours"] == 5 * 10 * 4 + 8 * 10 * 4, {k: v["vet"]["hours"] for k, v in shifts.items()})
mix = X.labour_mix(world(stranger=True), HISTORY[0], HISTORY[-1])
check("hours from someone with no home department are counted aside, not guessed",
      mix["unknown_hours"] == 100.0 and next(r for r in mix["detail"] if r["process"] == "Pack")["vet"]["hours"] == 500)
check("week label", X.period_label("2026-11-16", "week") == "16–22 Nov 2026")
check("a week across months", X.period_label("2026-10-26", "week") == "26 Oct–1 Nov 2026")
check("February in a leap year ends on the 29th", X.period_bounds("2028-02", "month") == ("2028-02-01", "2028-02-29"))
check("Q4 ends on 31 December", X.period_bounds("2026-Q4", "quarter") == ("2026-10-01", "2026-12-31"))
keys, default = X.available_periods(prep, "week")
check("the default period is the newest that has finished", default == "2026-11-23" and keys[0] == "2026-11-23",
      (keys, default))

print("\n2c. Learning from the past: the forecast")
from datetime import date as _d
base = _d(2026, 6, 1)                       # a Monday


def series(weeks, monday=1200, other=1000, growth=0.0, noise=None):
    out = []
    for i in range(weeks * 7):
        day = base + timedelta(days=i)
        value = (monday if day.weekday() == 0 else other) * (1 + growth) ** (i / 7)
        if noise:
            value *= 1 + noise[i % len(noise)]
        out.append((day.isoformat(), value))
    return out


m = X.fit_forecast(series(8))
nxt = base + timedelta(days=56)
check("a steady series forecasts its own level", abs(X.forecast_value(m, nxt + timedelta(days=1)) - 1000) < 30,
      X.forecast_value(m, nxt + timedelta(days=1)))
check("and keeps each weekday's usual share: Mondays stay busier",
      X.forecast_value(m, nxt) > X.forecast_value(m, nxt + timedelta(days=1)) * 1.1)
m = X.fit_forecast(series(8, growth=0.03))
check("a growing series forecasts growth, at half strength", 0.01 < m["trend"] <= 0.02, m["trend"])
m = X.fit_forecast(series(8, growth=0.4))
check("and a runaway trend is capped at 5% a week", m["trend"] == 0.05, m["trend"])
check("too little history forecasts nothing rather than guessing", X.fit_forecast(series(1)) is None)


class Holder:
    pass


def graded(noise):
    h = X.Prepared({"process_day": [{"work_date": d, "shift": "early", "process": "Pack", "units": v}
                                    for d, v in series(10, noise=noise)]},
                   today=base + timedelta(days=70), window_weeks=12)
    return X.backtest(h, "pack", "early")
calm, rough = graded([0.0]), graded([0.25, -0.2, 0.1, -0.15, 0.3, -0.25, 0.05])
check("the forecast is graded on weeks it did not see", calm and calm["days"] >= 20)
check("a calm history grades near-perfect", calm and calm["accuracy"] > 0.98, calm)
check("a jumpy one grades lower, and says by how much it usually misses",
      rough and rough["accuracy"] < calm["accuracy"] and rough["low"] < 0 < rough["high"], rough)

print("\n2d. Scenarios: judging the weeks ahead")


def plan(units=None, multiplier=1.0, weeks=1):
    lines = {("pack", "early"): {"planned_units": units}} if units else {}
    lines[("pickwork", "early")] = {"planned_units": 5000}
    return {"id": 1, "name": "test", "start": FUTURE, "weeks": weeks, "multiplier": multiplier, "lines": lines}


def judged(target, scenario):
    paths = [{"process": "Pack", "shift": "early", "target": target, "source_departments": ["Pick"]}]
    return X.evaluate(prep, paths, {}, scenario=scenario)["cells"][("Pack", "early")]


c = judged(2, plan(6000))
check("a scenario at the volume the past had reaches the past's verdict: keep 2", c["verdict"] == "keep"
      and c["basis"] == "scenario", (c["verdict"], c.get("best")))
c = judged(2, plan(7000))
check("7,000 a day leaves a 2,000 gap: increase to 3", c["verdict"] == "increase" and c["new_target"] == 3,
      (c["verdict"], c.get("new_target")))
c = judged(2, plan(9000))
check("9,000 a day leaves a 4,000 gap: increase to 5", c["verdict"] == "increase" and c["new_target"] == 5,
      (c["verdict"], c.get("new_target")))
c = judged(2, plan(6000, multiplier=1.5))
check("the volume % scales every line, the lenders' own work too: at 150% Pick needs 7.5 of its 10 "
      "and can spare too few, so hire", c["verdict"] == "hire", (c["verdict"], c.get("new_target")))
c = judged(2, plan(6000, multiplier=2.0))
check("12,000 is more than Pick can ever spare for: hire", c["verdict"] == "hire", c["verdict"])
c = judged(2, plan(None))
check("no plan and no forecast to fall back on is 'no data', not a guess", c["verdict"] == "no_data", c["verdict"])
past = __import__("collections").Counter(_d.fromisoformat(d).weekday() for d in HISTORY)
want_days = sum(min(8, past[(_d.fromisoformat(FUTURE) + timedelta(days=i)).weekday()]) for i in range(14))
check("every scenario day is played out once per past same weekday (two Fridays in the history, two plays)",
      judged(2, plan(6000, weeks=2))["days"] == want_days == 20, (judged(2, plan(6000, weeks=2))["days"], want_days))
check("and the evidence says these are scenario shifts, not history",
      any("scenario shifts" in line for line in judged(1, plan(6000))["evidence"]))

print("\n2e. Learning from feedback")


def with_rules(rules, **kw):
    w = world(**kw)
    for rule in rules:
        for wd in rule["weekdays"]:
            w.lend_blocks.add((rule["department"].lower(), rule.get("shift") or "*", wd))
    return w


all_days = list(range(7))
c = cell(with_rules([{"department": "Pick", "weekdays": all_days}]), 2)
check("a rule that Pick never lends turns 'keep' into 'hire'", c["verdict"] == "hire", c["verdict"])
check("and the evidence names the rule", any("set not to lend" in line for line in c["evidence"]), c["evidence"])
c = cell(with_rules([{"department": "Pick", "weekdays": all_days}], ship_n=10, ship_need=5), 2)
check("with another department able to lend, the same rule makes it a switch", c["verdict"] == "switch"
      and c["alternative"]["department"] == "Ship", (c["verdict"], c.get("alternative")))
fri = _d.fromisoformat(HISTORY[0]).weekday()
c = cell(with_rules([{"department": "Pick", "weekdays": [fri]}]), 2)
check("a rule for one weekday costs exactly that weekday's shifts", c["coverage"] == 0.8, c["coverage"])
c = cell(with_rules([{"department": "Pick", "shift": "late", "weekdays": all_days}]), 2)
check("a rule for another shift changes nothing here", c["verdict"] == "keep" and c["coverage"] == 1.0)
dp = X.day_plan(with_rules([{"department": "Pick", "weekdays": all_days}]), "Pack", "early", FUTURE, 6000, absence_pct=0)
pick = next(l for l in dp["lenders"] if l["department"] == "Pick")
check("the day plan moves nobody from a department that cannot lend", pick["deployable"] == 0 and pick["blocked"]
      and dp["xt_heads"] == 0 and dp["shortfall_units"] == 1000)
paths1 = [{"process": "Pack", "shift": "early", "target": 2, "source_departments": ["Pick"]}]
c = X.evaluate(prep, paths1, {"calibration": {"pack": 0.03}})["cells"][("Pack", "early")]
check("a calibration margin raises this process's bar", abs(c["bar"] - 0.98) < 1e-9 and c["calibration"] == 0.03)
check("and says so", any("The bar for this process is 98%" in line for line in c["evidence"]), c["evidence"])
c = X.evaluate(prep, paths1, {"calibration": {"other": 0.03}})["cells"][("Pack", "early")]
check("another process's margin leaves this one alone", c["bar"] == 0.95)
cov, n = X.coverage_since(prep, "Pack", "early", ["Pick"], 2, HISTORY[4])
check("an applied target is scored on the shifts since it was applied: 2 covers all 6", cov == 1.0 and n == 6, (cov, n))
cov, n = X.coverage_since(prep, "Pack", "early", ["Pick"], 1, HISTORY[4])
check("and 1 covers none of them", cov == 0.0)
check("too few shifts since is no score, not a guess", X.coverage_since(prep, "Pack", "early", ["Pick"], 2, HISTORY[-2])[0] is None)

print("\n3. The uploads, through a scratch site")
SITE = "ZQ88"
db.init_global_db()
if not db.get_site(SITE):
    db.create_site(SITE, "Planning-data scratch", "EU", "test")


def client(site):
    application.application.config["TESTING"] = True
    c = application.application.test_client()
    with c.session_transaction() as s:
        s["login"], s["role"], s["auth_source"], s["site"] = "admin", "admin", "manual", site
    return c


def csv_bytes(header, rows):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(header)
    w.writerows(rows)
    return out.getvalue().encode("utf-8-sig")


def upload(c, kind, data, name="f.csv"):
    return c.post("/ld-management/cross-training/planning-data/upload",
                  data={"kind": kind, "file": (io.BytesIO(data), name)},
                  content_type="multipart/form-data", follow_redirects=True)


db.set_current_site(SITE)
db.init_db()
# Start from nothing, whatever an interrupted earlier run left behind.
conn = db.get_db()
for table in ("employee_roster", "shift_calendar", "associate_day", "process_volume"):
    conn.execute(f"DELETE FROM {table}")
conn.execute("DELETE FROM app_settings WHERE key LIKE ? OR key = ?", ("xt_eval_%", "xt_function_process_map"))
conn.commit()
conn.close()
db.set_current_site("SCN2")
c = client(SITE)
roster = csv_bytes(["Employee ID", "User ID", "Employee Name", "Department ID", "Employment Start Date",
                    "Employment Type", "Employee Status", "Manager Name", "Job Title", "Management Area ID",
                    "Shift Pattern"],
                   [["900001", "zqa", "Test, A", "1299", "Tue Nov 03 00:00:00 UTC 2026", "AMZN", "Active", "M",
                     "FC Associate I", "18", "D58F83YA"],
                    ["900002", "ZQB", "Test, B", "1299", "Mon Aug 29 00:00:00 UTC 2022", "TEMP", "Active", "M",
                     "FC Associate I", "3", "N57F6SEO"]])
r = upload(c, "roster", roster)
db.set_current_site(SITE)
conn = db.get_db()
rows = {x["employee_login"]: dict(x) for x in conn.execute("SELECT * FROM employee_roster").fetchall()}
conn.close()
check("the roster loads, logins lower-cased", set(rows) == {"zqa", "zqb"}, rows.keys())
check("its Java-style start dates are read", rows.get("zqa", {}).get("start_date") == "2026-11-03")
check("and the shift comes from the pattern", rows.get("zqb", {}).get("shift") == "night")
upload(c, "roster", csv_bytes(["User ID", "Shift Pattern"], [["zqa", "D58F83YA"]]))
conn = db.get_db()
n = conn.execute("SELECT COUNT(*) AS n FROM employee_roster").fetchone()["n"]
conn.close()
check("a new roster replaces the old one: the leaver is gone", n == 1, n)
r = upload(c, "roster", csv_bytes(["Nothing"], [["x"]]))
conn = db.get_db()
n = conn.execute("SELECT COUNT(*) AS n FROM employee_roster").fetchone()["n"]
conn.close()
check("an unreadable roster is refused, not loaded as 'everybody left'",
      n == 1 and "import failed" in r.get_data(as_text=True), n)

sspot = csv_bytes(["Calendar Day", "FC", "Cohort", "Shift Pattern", "Main Process", "Shift Start Date",
                   "Start Time", "End Time"],
                  [["2026-11-24 00:00:00", "SCN2", "D58F83YA-OB", "Day", "OUTBOUND", "2025-05-18 00:00:00",
                    "2026-11-24 06:00:00", "2026-11-24 14:45:00"],
                   ["2026-11-24 00:00:00", "SCN2", "N57F6SEO-IB", "Night", "INBOUND", "2025-05-18 00:00:00",
                    "2026-11-24 23:30:00", "2026-11-25 06:00:00"]])
upload(c, "calendar", sspot)
conn = db.get_db()
cal = {x["cohort"]: dict(x) for x in conn.execute("SELECT * FROM shift_calendar").fetchall()}
conn.close()
check("the SSPOT calendar loads with code, side and shift split out",
      cal.get("D58F83YA-OB", {}).get("shift_code") == "D58F83YA" and cal["D58F83YA-OB"]["side"] == "OB"
      and cal["D58F83YA-OB"]["shift"] == "early")
check("a shift's length is end minus start, across midnight too",
      cal["D58F83YA-OB"]["hours"] == 8.75 and cal["N57F6SEO-IB"]["hours"] == 6.5,
      (cal["D58F83YA-OB"]["hours"], cal["N57F6SEO-IB"]["hours"]))
upload(c, "calendar", sspot)
conn = db.get_db()
n = conn.execute("SELECT COUNT(*) AS n FROM shift_calendar").fetchone()["n"]
conn.close()
check("re-sending a day replaces it rather than doubling it", n == 2, n)

template = c.get("/ld-management/cross-training/planning-data/template/process_day.csv")
check("the process-day template downloads", template.status_code == 200
      and template.get_data(as_text=True).startswith("date,shift,process,department,units,hours,plan_units,plan_rate"))
r = upload(c, "process_day", template.get_data())
conn = db.get_db()
pv = conn.execute("SELECT COUNT(*) AS n, COUNT(plan_units) AS planned, COUNT(department) AS dept "
                  "FROM process_volume").fetchone()
conn.close()
check("and loads back in as it is, with planned units and department", pv["n"] > 0
      and pv["planned"] == pv["n"] and pv["dept"] == pv["n"], dict(pv))
template = c.get("/ld-management/cross-training/planning-data/template/associate_day.csv")
r = upload(c, "associate_day", template.get_data())
conn = db.get_db()
n_assoc = conn.execute("SELECT COUNT(*) AS n FROM associate_day").fetchone()["n"]
conn.close()
check("the associate-day template loads back in too", n_assoc > 0, n_assoc)
check("its people are invented", b"smp0" in template.get_data())

aday = csv_bytes(["date", "shift", "employee_login", "fclm_function", "units", "hours"],
                 [["2026-11-24", "D", "ZQA", "RF Pick", "500", "5"],
                  ["2026-11-24", "D", "zqa", "MultiLowDensityPick", "300", "3"],
                  ["2026-11-24", "D", "zqa", "Mystery Function", "1", "1"]])
r = upload(c, "associate_day", aday)
text = r.get_data(as_text=True)
check("FCLM function names with no mapping are reported by name, not loaded",
      "Mystery Function" in text and "RF Pick" in text)
c.post("/ld-management/cross-training/model/config",
       data={"function_map": "RF Pick = Pick\nMultiLowDensityPick = Pick"}, follow_redirects=True)
r = upload(c, "associate_day", aday)
conn = db.get_db()
mine = [dict(x) for x in conn.execute("SELECT * FROM associate_day WHERE work_date = '2026-11-24'").fetchall()]
conn.close()
check("once mapped, two FCLM functions that are one process become one row of work",
      len(mine) == 1 and mine[0]["process"] == "Pick" and mine[0]["units"] == 800 and mine[0]["hours"] == 8, mine)
check("and re-sending a day dropped that day's template rows (the day is replaced)",
      all(x["employee_login"] == "zqa" for x in mine))
status = db.planning_data_status()
check("the status line counts what is loaded", status["roster"]["n"] == 1 and status["calendar"]["n"] == 2
      and status["associate_day"]["n"] >= 1, status)
r = c.get("/ld-management/settings?tab=data")
html = r.get_data(as_text=True)
check("the Data Upload tab lists the five files", all(k["label"] in html for k in application.XT_PLANNING_KINDS))
check("with templates for the two new ones", html.count("/planning-data/template/") == 2)
r = c.post("/ld-management/cross-training/model/config", data={"coverage_bar": "120"}, follow_redirects=True)
check("a coverage bar over 100% is refused", "between 50 and 100" in r.get_data(as_text=True))
c.post("/ld-management/cross-training/model/config", data={"coverage_bar": "90", "absence_pct": "5"})
check("valid settings are kept", application._xt_eval_settings()["coverage_bar"] == 0.9)
area = client(SITE)
with area.session_transaction() as s:
    s["login"], s["role"] = "am_x", "area_manager"
r = area.post("/ld-management/cross-training/planning-data/upload", data={"kind": "roster"})
check("an area manager cannot upload", r.status_code in (302, 403))
# Leave the scratch site as found: empty.
conn = db.get_db()
for table in ("employee_roster", "shift_calendar", "associate_day", "process_volume"):
    conn.execute(f"DELETE FROM {table}")
# The pattern is bound, not inlined: a literal % is psycopg2's placeholder.
conn.execute("DELETE FROM app_settings WHERE key LIKE ? OR key = ?", ("xt_eval_%", "xt_function_process_map"))
conn.commit()
conn.close()
db.set_current_site("SCN2")

print("\n4. The page")
application._XT_PREP_CACHE.clear()
c = client("SCN2")
html = c.get("/ld-management/cross-training?tab=model&mview=standards&_fields=sample", follow_redirects=True).get_data(as_text=True)
check("without associate-day data the workspace still displays the standards",
      "Cross-training targets" in html and "Standards by shift" in html)
check("the removed sections are out of the workspace", all(x not in html for x in (
      "The path-by-path model", "Labour mix &amp; rate performance", "Plan one day", "Planned volume &amp; scenarios")))
r = c.get("/ld-management/cross-training?tab=model&mview=standards&sample=1", follow_redirects=True)
html = r.get_data(as_text=True)
check("sample data renders the standards matrix", r.status_code == 200 and "Sample standards by shift" in html
      and "xtw-table" in html and "Sample data uses invented qualifications" in html)
check("with a recommendation and its assumptions", "xtw-verdict" in html and "Assumptions and limits" in html)
# The department table the site's staffing strategy is argued from sits under
# the workspace, the page the model tab actually opens on. It was first put
# only in the older standards view, which the tab no longer renders.
check("the workspace shows the labour balance by department",
      'id="xs-balance"' in html and "xs-balance-table" in html and html.count("<tr", html.find("xs-balance-table")) > 3)
for sc in db.list_scenarios():
    db.delete_scenario(sc["id"])
start = (date.today() + timedelta(days=1)).isoformat()
r = c.post("/ld-management/cross-training/model/scenario",
           data={"sample": "1", "name": "Peak", "start": start, "weeks": "2", "multiplier": "130",
                 "units|pack singles|early": "40000", "rate|pack singles|early": "150"}, follow_redirects=True)
saved = db.list_scenarios()
check("a scenario saves", len(saved) == 1 and saved[0]["name"] == "Peak" and abs(saved[0]["multiplier"] - 1.3) < 1e-9)
got = db.get_scenario(saved[0]["id"]) if saved else {}
check("with its lines, keyed as the evaluation reads them",
      got.get("lines", {}).get(("pack singles", "early")) == {"planned_units": 40000.0, "plan_rate": 150.0},
      got.get("lines"))
check("the scenario endpoint returns to the standards workspace", r.status_code == 200
      and "Cross-training targets" in r.get_data(as_text=True))
bad = c.post("/ld-management/cross-training/model/scenario",
             data={"sample": "1", "name": "Bad", "start": start, "weeks": "2", "multiplier": "130",
                   "units|pack singles|early": "-5"}, follow_redirects=True)
check("a negative volume is refused", "must be numbers" in bad.get_data(as_text=True) and len(db.list_scenarios()) == 1)
bad = c.post("/ld-management/cross-training/model/scenario",
             data={"sample": "1", "name": "", "start": start, "weeks": "40"}, follow_redirects=True)
check("so is a nameless 40-week one", "Give the scenario a name" in bad.get_data(as_text=True))
c.post("/ld-management/cross-training/model/scenario", data={"sample": "1", "scenario_id": str(saved[0]["id"]), "delete": "1"})
check("and one can be deleted", not db.list_scenarios())

ctx = application.application.test_request_context(); ctx.push(); db.begin_request_scope()
paths = application._xt_paths_with_sources("general")
homes = db.xt_process_home_departments()
db.end_request_scope(); ctx.pop()
sample = X.sample_data(paths, owners={p["process"]: homes.get(p["process"]) for p in paths if p.get("process")}, weeks=18)
sprep = X.Prepared(sample, window_weeks=14)
hist = X.evaluate(sprep, paths, {})
ahead = X.evaluate(sprep, paths, {}, scenario=X.forecast_scenario(sprep))
same = sum(1 for k, cell in hist["cells"].items() if ahead["cells"][k]["verdict"] == cell["verdict"])
check("when the forecast says the weeks ahead look like the past, it reaches the past's verdicts (85%+)",
      same >= 0.85 * len(hist["cells"]), (same, len(hist["cells"])))
# A scenario plays each future day against several past same weekdays,
# all with the same date. Shared spare once keyed them by the date alone,
# so a standard competed with its own replays: shared coverage on a
# scenario fell to a few percent and turned sound standards to conflict.
self_contended, tried = [], 0
for ahead_cell in ahead["cells"].values():
    if not ahead_cell.get("weights") or ahead_cell["verdict"] == "no_data" or not ahead_cell.get("target"):
        continue
    one = dict(ahead_cell); one.pop("contention", None); one.pop("shared_coverage", None)
    X._shared_contention(sprep, [one], {})
    tried += 1
    if one.get("contention"):
        self_contended.append(ahead_cell["id"])
check("a standard on its own in a scenario is never contended with its own replays",
      tried >= 5 and not self_contended, (tried, self_contended[:5]))
up = X.evaluate(sprep, paths, {}, scenario=dict(X.forecast_scenario(sprep), multiplier=1.3))
check("and more volume moves verdicts towards more people, never fewer",
      sum(1 for x in up["cells"].values() if x["verdict"] in ("increase", "hire", "switch")) >
      sum(1 for x in ahead["cells"].values() if x["verdict"] in ("increase", "hire", "switch")))

print("\n4b. Feedback, through a scratch site")
SITE2 = "ZQ91"
if not db.get_site(SITE2):
    db.create_site(SITE2, "Feedback scratch", "EU", "test")
db.set_current_site(SITE2)
db.init_db()
conn = db.get_db()
for table in ("xt_feedback", "xt_lend_rules"):
    conn.execute(f"DELETE FROM {table}")
# Everything this suite writes on the scratch site, cleared first too: a
# run that stopped partway (a crash, a deliberate break) skips the cleanup
# at the end and would otherwise fail the next run for that reason alone.
SCRATCH_KEYS = ("xt_site_notes", "xt_staffing_policies", "xt_seasons", "xt_default_train_hours", "xt_protect_weeks",
                "xt_eval_coverage_bar", "xt_min_shifts", "xt_answers", "xt_process_aliases", "xt_eval_absence_pct",
                "xt_process_owners", "xt_lend_priority")
conn.execute(f"DELETE FROM app_settings WHERE key IN ({','.join('?' * len(SCRATCH_KEYS))})", SCRATCH_KEYS)
conn.commit()
conn.close()
db.set_current_site("SCN2")
fc = client(SITE2)
anchor = {"back": "/ld-management/cross-training?tab=model&mview=standards", "anchor": "why-pack-early"}
r = fc.post("/ld-management/cross-training/model/feedback",
            data=dict(anchor, decision="disagree", process="Pack", shift="early", reason="", reason_kind=""),
            follow_redirects=True)
check("a disagreement without a reason is refused — the reason is what it learns from",
      "Say why you disagree" in r.get_data(as_text=True))
r = fc.post("/ld-management/cross-training/model/feedback",
            data=dict(anchor, decision="disagree", process="Pack", shift="early", reason_kind="cannot_lend",
                      reason="Pick is short every Friday", lend_department="Pick", lend_weekday=["4"], lend_scope="all",
                      verdict="keep", current_target="2", proposed_target="", predicted_coverage="1.0", sources="Pick"),
            follow_redirects=True)
db.set_current_site(SITE2)
rules = db.get_lend_rules()
fb = db.get_feedback()
check("a 'cannot lend' disagreement becomes a lending rule", len(rules) == 1 and rules[0]["department"] == "Pick"
      and rules[0]["weekdays"] == [4] and rules[0]["shift"] is None, rules)
check("and is kept as feedback with its reason", fb and fb[0]["reason"] == "Pick is short every Friday"
      and fb[0]["decision"] == "disagree")
check("the loader hands the rules to the evaluation", db.load_planning_data()["lend_rules"][0]["weekdays"] == [4])
db.set_current_site("SCN2")
fc.post("/ld-management/cross-training/model/feedback",
        data=dict(anchor, decision="applied", process="Pack", shift="early", verdict="increase", current_target="1",
                  proposed_target="2", predicted_coverage="1.7", sources="Pick"))
db.set_current_site(SITE2)
check("a predicted coverage outside 0-100% is not stored as one", db.get_feedback()[0]["predicted_coverage"] is None)
conn = db.get_db()
for i in range(3):
    conn.execute("INSERT INTO xt_feedback (created_at, created_by, process, shift, verdict, current_target, proposed_target, "
                 "predicted_coverage, sources, decision) VALUES (?,?,?,?,?,?,?,?,?,?)",
                 ("2026-11-01T09:00:00", "test", "Pack", "early", "decrease", 2, 1, 0.97, json.dumps(["Pick"]), "applied"))
conn.commit()
conn.close()
ctx = application.application.test_request_context(); ctx.push()
learning = application._xt_learning(prep)
ctx.pop()
scored = [o for o in learning["outcomes"] if o.get("achieved") is not None]
check("applied recommendations old enough are scored against the history since", len(scored) == 3
      and all(o["achieved"] == 0.0 for o in scored), [(o.get("achieved"), o.get("status")) for o in learning["outcomes"]])
check("three that covered less than predicted raise the bar, by at most 5 points",
      learning["calibration"] == {"pack": 0.05}, learning["calibration"])
fc.post("/ld-management/cross-training/model/learning", data={"notes": "Peak starts 1 Dec; RSP layout change in week 49"})
db.set_current_site(SITE2)
check("site notes are saved", db.get_site_notes().startswith("Peak starts 1 Dec"))
fc.post("/ld-management/cross-training/model/learning", data={"delete_feedback": str(fb[0]["id"])})
db.set_current_site(SITE2)
check("removing a piece of feedback removes the rule it created", not db.get_lend_rules())
am = client(SITE2)
with am.session_transaction() as sess:
    sess["login"], sess["role"] = "am_x", "area_manager"
r = am.post("/ld-management/cross-training/model/feedback", data=dict(anchor, decision="agree", process="Pack", shift="early"))
check("an area manager cannot give feedback", r.status_code in (302, 403))
db.set_current_site("SCN2")
html = c.get("/ld-management/cross-training?tab=model&mview=standards&sample=1", follow_redirects=True).get_data(as_text=True)
check("the sample workspace is labeled and offers no operational feedback submission",
      "Sample data uses invented qualifications" in html and 'name="decision"' not in html)

# What the explanation model is given: on a real-site view, the feedback,
# notes, rules and track record all travel with the changes.
seen = []
real_view = application.build_standards_view


def view_with_learning(scenario="general"):
    v = real_view(scenario)
    v["learning"] = {"notes": "Peak starts 1 Dec", "rules": [{"department": "Pick", "shift": None, "weekdays": [4],
                                                              "reason": "short on Fridays"}],
                     "weekdays": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
                     "outcomes": [{"process": v["changes"][0]["process"], "shift": "early", "created_at": "2026-11-01",
                                   "proposed_target": 3, "predicted_coverage": 0.96, "achieved": 0.9, "shifts": 20}]}
    v["changes"][0]["feedback"] = [{"created_at": "2026-11-20", "decision": "disagree", "verdict": "decrease",
                                    "current_target": 5, "proposed_target": 2, "reason": "Peak is coming", "reason_kind": "volume"}]
    return v


def capture(body):
    seen.append(json.loads(body["messages"][0]["content"]))
    return {"content": [{"type": "text", "text": json.dumps({"changes": []})}], "stop_reason": "end_turn"}


application.build_standards_view = view_with_learning
bedrock_client.set_transport(capture)
try:
    c.get("/ld-management/cross-training/model/standards-explain?sample=1")
finally:
    application.build_standards_view = real_view
    bedrock_client.set_transport(None)
sent = seen[0] if seen else {}
first = (sent.get("changes") or [{}])[0]
check("the model is given the site notes and the lending rules", sent.get("site_notes") == "Peak starts 1 Dec"
      and sent.get("lending_rules") == [{"department": "Pick", "shift": "all", "weekdays": ["Fri"], "reason": "short on Fridays"}])
check("and, per change, the managers' feedback and the track record",
      first.get("manager_feedback") and first["manager_feedback"][0]["reason"] == "Peak is coming"
      and first.get("track_record") and first["track_record"][0]["achieved_coverage"] == 0.9, first.keys())

print("\n5. The generated reasons")
view_changes = []


def stub(body):
    payload = json.loads(body["messages"][0]["content"])
    view_changes.extend(payload["changes"])
    return {"content": [{"type": "text", "text": json.dumps({"changes": [
        {"id": ch["id"], "explanation": f"{ch['replayed_shifts']} shifts were replayed. It needs 31337 more."}
        if i == 0 else
        {"id": ch["id"], "explanation": f"{ch['replayed_shifts']} shifts were replayed and the target is "
                                        f"{ch['current_target']}."}
        for i, ch in enumerate(payload["changes"])]})}], "stop_reason": "end_turn"}


bedrock_client.set_transport(stub)
html = c.get("/ld-management/cross-training?tab=model&mview=standards&sample=1", follow_redirects=True).get_data(as_text=True)
check("with a model, the workspace offers consultation on the selected standard",
      "Sample standards by shift" in html and "Get LDOC’s recommendation" in html)
r = c.get("/ld-management/cross-training/model/standards-explain?sample=1")
data = r.get_json()
check("the explain endpoint fills the reasons", data["status"] == "ok" and data["slots"], data.get("status"))
check("a sentence with an invented figure is dropped", data["dropped"] >= 1
      and not any("31337" in v for v in data["slots"].values()))
check("what is kept is marked as generated", all("Generated" in v for v in data["slots"].values()))
check("no login leaves the server", not any("smp0" in json.dumps(ch) for ch in view_changes))
bedrock_client.set_transport(lambda body: (_ for _ in ()).throw(RuntimeError("down")))
data = c.get("/ld-management/cross-training/model/standards-explain?sample=1").get_json()
check("when the model is down nothing is replaced and nothing errors", data["status"] == "error"
      and not data["slots"])
bedrock_client.set_transport(None)

print("\n6. Context: staffing policies, seasons, training")


def ctx_cell(prep, target, settings, sources=("Pick",)):
    paths = [{"process": "Pack", "shift": "early", "target": target / len(sources),
              "source_departments": [s]} for s in sources]
    return X.evaluate(prep, paths, settings)["cells"][("Pack", "early")]


pol, bad = X.parse_policies("SPP = Pack Singles\nRebin = home\ndept:Ship Dock = home\nnot a policy")
check("policies read as written; 'home' means the home department only",
      pol == {"process:spp": ["pack singles"], "process:rebin": [], "dept:ship dock": []} and bad == ["not a policy"],
      (pol, bad))
sea, bad = X.parse_seasons("Peak = 11-20 to 01-03 protect\nSummer = 07-01 to 08-31\nBroken = 13-40 to 01-01")
check("seasons read as written, across the new year, and a bad date is reported",
      [x["name"] for x in sea] == ["Peak", "Summer"] and sea[0]["protect"] and not sea[1]["protect"]
      and bad == ["Broken = 13-40 to 01-01"], (sea, bad))
check("a date in January is inside a November-to-January season",
      X.season_on("2027-01-02", sea)["name"] == "Peak" and X.season_on("2027-01-04", sea) is None)
check("the default training is 40 hours a person", db.XT_DEFAULT_TRAIN_HOURS == 40.0)

prep = world()
c = ctx_cell(prep, 2, {"policies": {"process:pack": []}})
check("a home-only process: the cross-training standard should be removed",
      c["verdict"] == "home_only" and c["new_target"] == 0 and c["home_only"], c["verdict"])
check("and the evidence says it is policy", any("By policy only PackDept" in x for x in c["evidence"]), c["evidence"])
c = ctx_cell(world(vets=4), 2, {"policies": {"dept:packdept": []}})
check("a department rule covers its processes; short of people it is a hire, not training",
      c["verdict"] == "home_only" and c.get("hire") == 2 and c["training_hours"] == 0, (c["verdict"], c.get("hire")))
# A standard can name the process's own department: "how many of
# PackDept's people are trained in Pack". Dropped as a source, a standard
# whose only allowed source was the home team showed nobody trained and
# was told to remove itself (1 Dec: Chutings into AFE - Induct).
c = ctx_cell(world(vets=7, xt_on_pack=0), 9, {"policies": {"process:pack": []}}, sources=("PackDept",))
check("a standard on the home team counts the home team's trained people",
      c["trained_now"] == 7 and c["trained_by_source"] == {"PackDept": 7} and c.get("home_standard")
      and not c["home_only"], (c["trained_now"], c.get("trained_by_source"), c.get("home_standard")))
check("and is kept, never removed, with the people still to train costed",
      c["verdict"] == "keep" and c["new_trainees"] == 2 and c["training_hours"] == 80
      and any("PackDept staffs Pack with its own people: 7 of them" in x for x in c["evidence"]),
      (c["verdict"], c.get("new_trainees"), c["evidence"]))
c = ctx_cell(world(vets=4), 4, {"policies": {"process:pack": []}}, sources=("PackDept",))
check("short of people even so, it is a hire in the home team",
      c["verdict"] == "hire" and c.get("hire") == 2 and c["new_trainees"] == 0
      and not any("source departments trained" in x for x in c["evidence"]), (c["verdict"], c.get("hire")))
c = ctx_cell(world(), 2, {}, sources=("Pick", "PackDept"))
check("named beside another source, the home team's trained people count too, and only the other one lends",
      c["trained_by_source"] == {"PackDept": 5, "Pick": 2} and c["sources"] == ["Pick"] and not c.get("home_standard"),
      (c.get("trained_by_source"), c["sources"]))
c = ctx_cell(world(ship_n=10, ship_need=5), 2, {"policies": {"process:pack": ["ship"]}})
check("a source the policy forbids counts for nobody, and the switch is to one it allows",
      c["disallowed"] == ["Pick"] and c["verdict"] == "switch" and c["alternative"]["department"] == "Ship"
      and all(o["department"] != "Pick" for o in c["options"]), (c["verdict"], c.get("disallowed")))
check("without the policy the same standard is kept", ctx_cell(world(ship_n=10, ship_need=5), 2, {})["verdict"] == "keep")

peak = {"seasons": [{"name": "Peak", "start": "11-20", "end": "01-03", "protect": True}], "protect_weeks": 8}
c = ctx_cell(prep, 10, peak)
# Until 10 Dec a cut here became a hold. Judged on Peak's own shifts, all
# met with 2 trained against 10, Peak is the proof the target is too high
# (section 9d); the hold is for the weeks before it.
check("in a protected season, judged on its own shifts that all met, the cut stands, to the people trained",
      c["verdict"] == "decrease" and c["new_target"] == 2 == c["trained_now"] and c["season"] == "Peak",
      (c["verdict"], c.get("new_target"), c["trained_now"]))
check("and says why: peak itself is the test",
      any("Peak itself is the test" in x for x in c["evidence"]), c["evidence"])
check("judged on peak days only", c["season_note"] == "judged on Peak days only" and c["days"] == 10)
c = ctx_cell(prep, 10, dict(peak, seasons=[dict(peak["seasons"][0], protect=False)]))
check("an unprotected season still cuts", c["verdict"] == "decrease", c["verdict"])
c = ctx_cell(prep, 10, dict(peak, seasons=[{"name": "Summer", "start": "06-01", "end": "06-30", "protect": True}]))
check("a protected season months away does not hold anything", c["verdict"] == "decrease", c["verdict"])
c = ctx_cell(prep, 2, {"seasons": [{"name": "Early", "start": "11-20", "end": "11-22", "protect": False}]})
check("outside a season its days are left out of the replay", c["days"] == 7
      and c["season_note"] == "season days left out", (c["days"], c["season_note"]))
c = ctx_cell(prep, 2, {"seasons": [{"name": "Long", "start": "11-20", "end": "11-25", "protect": False}]})
check("with under a week left, the replay mixes and says so", c["days"] == 10
      and "too few days" in c["season_note"], (c["days"], c["season_note"]))

c = ctx_cell(world(vets=4), 2, {})
check("an increase counts the people to train beyond those trained now",
      c["verdict"] == "increase" and c["new_target"] == 3 and c["trained_now"] == 2 and c["new_trainees"] == 1
      and c["training_hours"] == 40, (c["verdict"], c.get("new_target"), c.get("new_trainees")))
c = ctx_cell(world(vets=4), 2, {"train_hours": {"pack": 12}})
check("a process's own training hours replace the default", c["training_hours"] == 12, c["training_hours"])
check("and the grid line carries the hours", "40 h training" in application._xt_cell_text(
      ctx_cell(world(vets=4), 2, {}), 0.95)[1])

print("\n7. The model's predictions, checked")
c = ctx_cell(world(vets=4), 2, {})
p = X.check_prediction(prep_v4 := world(vets=4), c, {"action": "increase", "target": 3, "confidence": .8}, {})
check("a pick the arithmetic agrees with is recomputed and marked so",
      p["coverage"] == 1.0 and p["new_trainees"] == 1 and p["training_hours"] == 40 and p["agrees"], p)
p = X.check_prediction(prep_v4, c, {"action": "keep", "target": 2, "coverage": 1.0}, {})
check("the model's own coverage is never taken: keep at 2 replays at 0% and is flagged below the bar",
      p["coverage"] == 0.0 and any("below the 95% bar" in f for f in p["flags"]) and not p["agrees"], p)
p = X.check_prediction(prep_v4, c, {"action": "increase", "target": 500}, {})
check("a target bigger than the source's people is judged at what there is",
      p["target"] == 10 and any("more than the 10 people" in f for f in p["flags"]), p)
p = X.check_prediction(prep_v4, c, {"action": "switch", "source": "Nowhere", "target": 2}, {})
check("a department that cannot lend is refused", p["refused"] and p["coverage"] is None, p)
home = ctx_cell(world(), 2, {"policies": {"process:pack": []}})
p = X.check_prediction(world(), home, {"action": "keep", "target": 2}, {"policies": {"process:pack": []}})
check("a cross-training target on a home-only process is refused", p["refused"] and "by policy" in p["refused"], p)
p = X.check_prediction(world(), home, {"action": "remove"}, {"policies": {"process:pack": []}})
check("removing it agrees with the policy", not p["refused"] and p["agrees"], p)
check("an answer that is not one of the actions is ignored",
      X.check_prediction(prep_v4, c, {"action": "double it"}, {}) is None)

predict_payloads = []


def predict_stub(body):
    payload = json.loads(body["messages"][0]["content"])
    if "standards" not in payload:
        return stub(body)
    predict_payloads.append(payload)
    out = []
    first = next((st["id"] for st in payload["standards"] if not st["home_only"]), None)
    for st in payload["standards"]:
        if st["home_only"]:
            other = (st["options"] or [{"department": "Receive"}])[0]["department"]
            out.append({"id": st["id"], "action": "switch", "source": other, "target": 3, "confidence": .9,
                        "reasoning": "Cross-train them anyway."})
        elif st["id"] == first:
            out.append({"id": st["id"], "action": "increase", "target": st["current_target"] + 1,
                        "confidence": .7, "reasoning": "Peak needs 31337 more people."})
        else:
            out.append({"id": st["id"], "action": "keep", "target": st["current_target"], "confidence": .6,
                        "reasoning": f"Coverage is {round((st['coverage_now'] or 0) * 100)}% now."})
    return {"content": [{"type": "text", "text": json.dumps({"predictions": out})}], "stop_reason": "end_turn"}


os.environ["LDIS_BEDROCK_MODEL_ID"] = os.environ.get("LDIS_BEDROCK_MODEL_ID") or "stub-model"
bedrock_client.set_transport(predict_stub)
pc = client("SCN2")


def clear_predictions():
    conn = db.get_db()
    # Bound, not inlined: a literal % is psycopg2's placeholder.
    conn.execute("DELETE FROM xt_ai_predictions WHERE context LIKE ?", ("%|sample|%",))
    conn.commit()
    conn.close()


clear_predictions()
html = pc.get("/ld-management/cross-training?tab=model&mview=standards&sample=1&basis=forecast", follow_redirects=True).get_data(as_text=True)
check("recommendations appear without waiting on the legacy bulk endpoint",
      "xtw-verdict" in html and "/model/standards-predict" not in html)
data = pc.get("/ld-management/cross-training/model/standards-predict?sample=1&basis=forecast").get_json()
sent = predict_payloads[-1] if predict_payloads else {"context": {}, "standards": []}
check("the endpoint asks the model about every standard, in batches, and stores the answers",
      data.get("status") == "ok" and data["stored"] > 16 and data["pending"] == 0 and len(predict_payloads) >= 2, data)
check("the model is told the site's staffing strategy, and each standard's labour balance",
      sent["context"].get("labour_strategy") == application.LABOUR_STRATEGY
      and all("labour_balance" in st for st in sent["standards"])
      and application.CLM_LLM_SYSTEM_PREDICT.endswith(application.LABOUR_STRATEGY)
      and application.XT_TARGET_CONSULT_PROMPT.endswith(application.LABOUR_STRATEGY))
check("the model is told the season, the training hours, the policies and why shifts missed",
      sent["context"].get("seasons")
      and sent["context"].get("train_hours_default") == db.get_xt_cost_model()["default_train_hours"]
      and all("home_only" in st and "options" in st and "curve" in st and "replay" in st for st in sent["standards"])
      and "site_answers" in sent["context"] and any(st.get("shift_outcomes") for st in sent["standards"]))
html = pc.get("/ld-management/cross-training?tab=model&mview=standards&sample=1&basis=forecast", follow_redirects=True).get_data(as_text=True)
check("the workspace offers a fresh, scoped consultation", "Get LDOC’s recommendation" in html
      and "/model/standards-predict" not in html)
homes = [st for st in sent["standards"] if st["home_only"]]
check("a pick that breaks a staffing policy is refused, and the replay's recommendation is shown there",
      (not homes) or "the AI's pick broke a staffing policy" in html)
check("a sentence with an invented figure is dropped", data["dropped"] >= 1 and "31337" not in html)
check("no login leaves the server", not any("smp0" in json.dumps(x) for x in predict_payloads))
asked = len(predict_payloads)
again = pc.get("/ld-management/cross-training/model/standards-predict?sample=1&basis=forecast").get_json()
check("nothing is asked again while the evidence has not changed", again["stored"] == 0 and again["pending"] == 0
      and len(predict_payloads) == asked, again)
# The load balancer cuts a request at sixty seconds. Two rounds of calls
# after a cold replay ran past it in production (1 Dec), so a request now
# sends one round and returns inside its budget, dropping what is late;
# the next one sends smaller batches.
import time as _time
clear_predictions()
budget, batch_now = application.XT_PREDICT_BUDGET, application._XT_PREDICT_BATCH_NOW[0]


def slow_stub(body):
    _time.sleep(3)
    return predict_stub(body)


bedrock_client.set_transport(slow_stub)
application.XT_PREDICT_BUDGET = 1.0
application._XT_PREDICT_BATCH_NOW[0] = 16
pc.get("/ld-management/cross-training?tab=model&mview=standards&sample=1&basis=forecast", follow_redirects=True)      # warm the replay
t0 = _time.monotonic()
slow = pc.get("/ld-management/cross-training/model/standards-predict?sample=1&basis=forecast").get_json()
took = _time.monotonic() - t0
check("a model slower than the budget does not hold the request past it",
      took < 2.5 and slow["stored"] == 0 and slow["status"] == "timeout" and slow["pending"] > 0, (round(took, 2), slow))
check("and the page is told to try again, with half the batch",
      slow.get("retry") is True and application._XT_PREDICT_BATCH_NOW[0] == 8, (slow, application._XT_PREDICT_BATCH_NOW))
html = pc.get("/ld-management/cross-training?tab=model&mview=standards&sample=1&basis=forecast", follow_redirects=True).get_data(as_text=True)
check("the workspace keeps a path decision visible during legacy endpoint retries", "xtw-verdict" in html)
bedrock_client.set_transport(predict_stub)
application.XT_PREDICT_BUDGET = budget
quick = pc.get("/ld-management/cross-training/model/standards-predict?sample=1&basis=forecast").get_json()
check("a round that makes it stores its answers and grows the batch back",
      quick["stored"] == 24 and application._XT_PREDICT_BATCH_NOW[0] == 10, (quick, application._XT_PREDICT_BATCH_NOW))
application._XT_PREDICT_BATCH_NOW[0] = batch_now
clear_predictions()
bedrock_client.set_transport(lambda body: (_ for _ in ()).throw(RuntimeError("down")))
data = pc.get("/ld-management/cross-training/model/standards-predict?sample=1&basis=forecast").get_json()
html = pc.get("/ld-management/cross-training?tab=model&mview=standards&sample=1&basis=forecast", follow_redirects=True).get_data(as_text=True)
check("when the model is down nothing is stored, nothing errors, and the replay's recommendations stand",
      data["status"] == "error" and data["stored"] == 0 and "Standards by shift" in html)
clear_predictions()
bedrock_client.set_transport(None)
os.environ.pop("LDIS_BEDROCK_MODEL_ID", None)

fc = client(SITE2)
r = fc.post("/ld-management/cross-training/model/config", data={"seasons": "Peak = 11-31 to 01-03"},
            follow_redirects=True)
db.set_current_site(SITE2)
check("a season that is not a date is refused and not saved", "Could not read 1 seasons" in r.get_data(as_text=True)
      and db.get_app_setting("xt_seasons") is None)
db.set_current_site("SCN2")
fc.post("/ld-management/cross-training/model/config",
        data={"policies": "Rebin = home", "seasons": "", "default_train_hours": "32"})
db.set_current_site(SITE2)
st = application._xt_eval_settings()
check("saved policies and training hours are used; a cleared season list stays cleared",
      st["policies"] == {"process:rebin": []} and st["seasons"] == [] and st["default_train_hours"] == 32, st)

def policy_text():
    db.set_current_site(SITE2)
    text = db.get_app_setting("xt_staffing_policies")
    db.set_current_site("SCN2")
    return text


fc.post("/ld-management/cross-training/model/policies", data={"action": "text", "policies": "Rebin = Chutings"})
r = fc.post("/ld-management/cross-training/model/policies",
            data={"action": "add", "kind": "process", "name": "SPP", "mode": "departments",
                  "departments": ["Pack Singles"], "other": "Pack Multis, pack singles"}, follow_redirects=True)
check("a policy is added from the form, departments picked and typed, without repeats",
      policy_text() == "Rebin = Chutings\nSPP = Pack Singles, Pack Multis", policy_text())
fc.post("/ld-management/cross-training/model/policies",
        data={"action": "add", "kind": "process", "name": "spp", "mode": "home"})
check("a second policy for the same process replaces the first", policy_text() == "Rebin = Chutings\nspp = home",
      policy_text())
fc.post("/ld-management/cross-training/model/policies",
        data={"action": "add", "kind": "dept", "name": "Ship Dock", "mode": "home"})
check("a department-wide policy is written the way the engine reads it",
      X.parse_policies(policy_text())[0].get("dept:ship dock") == [], policy_text())
fc.post("/ld-management/cross-training/model/policies", data={"action": "remove", "index": "0"})
check("and one is removed by its row", policy_text() == "spp = home\ndept:Ship Dock = home", policy_text())
r = fc.post("/ld-management/cross-training/model/policies", data={"action": "add", "kind": "process", "name": "Pick",
                                                                   "mode": "departments"}, follow_redirects=True)
check("a 'these departments' policy with none chosen is refused, not saved as home-only",
      "Choose the departments" in r.get_data(as_text=True) and "Pick" not in policy_text())
r = fc.post("/ld-management/cross-training/model/policies", data={"action": "text", "policies": "nonsense"},
            follow_redirects=True)
check("text that cannot be read is refused", "Could not read 1 line" in r.get_data(as_text=True)
      and "nonsense" not in policy_text())
area_p = client(SITE2)
with area_p.session_transaction() as sess:
    sess["login"], sess["role"] = "am_x", "area_manager"
area_p.post("/ld-management/cross-training/model/policies", data={"action": "text", "policies": ""})
check("an area manager cannot change them", policy_text() == "spp = home\ndept:Ship Dock = home")
html = pc.get("/ld-management/cross-training?tab=model&mview=config&sample=1",
             follow_redirects=True).get_data(as_text=True)
check("the policies are on the page for everyone, with a rule naming nothing flagged as doing nothing",
      'id="xs-policies"' in html and "home team only" in html.lower() and "not in the data" in html)
with application.application.test_request_context("/ld-management/cross-training?tab=model&mview=standards"):
    view = {"policy_rules": application._xt_policy_rules("SPP = Pack Singles\nRebin = home"), "sample": False,
            "settings": {"policy_text": ""}, "departments": [], "policy_processes": []}
    readonly = application.render_template("_xt_policies.html", v=view, can_manage_xt=False)
    editable = application.render_template("_xt_policies.html", v=view, can_manage_xt=True)
check("someone who cannot change standards sees the policies but not the editor",
      "Pack Singles" in readonly and "Home team only" in readonly and "/model/policies" not in readonly
      and 'name="policy_name_0"' in editable and 'name="policy_name_0"' not in readonly)
print("\n7b. One save for the whole Configuration tab")
r = fc.post("/ld-management/cross-training/model/configuration", data={
    "coverage_bar": "90", "absence_pct": "99", "min_shifts": "10",
    "policy_rows": "3",
    "policy_name_0": "SPP", "policy_kind_0": "process", "policy_allowed_0": "Pack Singles",
    "policy_name_1": "Ship Dock", "policy_kind_1": "dept", "policy_home_1": "1",
    "policy_name_2": "Rebin", "policy_kind_2": "process", "policy_allowed_2": "",
    "answer__season:other": "", "note__season:other": "Prime Day = 07-08 to 07-12 protect",
    "question__season:other": "Another season?",
    "notes": "Peak runs to 3 January this year."}, follow_redirects=True)
text = r.get_data(as_text=True)
db.set_current_site(SITE2)
st = application._xt_eval_settings()
notes = db.get_site_notes()
db.set_current_site("SCN2")
check("many changes go in with one save: the bar, the minimum shifts, policies, an answer and the notes",
      st["coverage_bar"] == 0.9 and st["min_shifts"] == 10 and st["policies"] == {"process:spp": ["pack singles"],
                                                                                  "dept:ship dock": []}
      # The seasons were cleared on purpose further up, so the answer's is the only one.
      and [x["name"] for x in st["seasons"]] == ["Prime Day"] and notes == "Peak runs to 3 January this year.",
      (st["coverage_bar"], st["min_shifts"], st["policies"], st["seasons"]))
check("and one message says what was saved", "Saved: coverage bar, fewest shifts to move a target" in text
      and "staffing policies" in text and "1 answer" in text and "site notes" in text)
check("while a field that cannot be taken is named and the rest still saved",
      "Not saved: Absence must be between 0 and 60" in text and st["absence_pct"] != 99)
check("and a policy row with nobody named is not saved as home-only", "say who may staff Rebin" in text
      and "process:rebin" not in st["policies"])
def _forget_capacity():
    # Never saved, as the scratch site started: the checks below save it.
    db.set_current_site(SITE2)
    _c = db.get_db()
    _c.execute("DELETE FROM app_settings WHERE key IN (?, ?)", ("xt_capacity", "xt_capacity_share"))
    _c.commit()
    _c.close()


_forget_capacity()
check("a site that never saved machine capacity reads SCN2's sheet",
      application._xt_eval_settings()["capacity_text"] == X.DEFAULT_CAPACITY
      and len(application._xt_eval_settings()["capacity"]) == 8)
db.set_current_site("SCN2")
r = fc.post("/ld-management/cross-training/model/configuration", data={
    "capacity": "Pack Singles / Scan Verify Medium = 2100\nPack Multis / Pack Merge = 4000", "capacity_share": "80"},
    follow_redirects=True)
text = r.get_data(as_text=True)
db.set_current_site(SITE2)
st = application._xt_eval_settings()
db.set_current_site("SCN2")
check("machine capacity and its share save with the rest of the form",
      [x["tph"] for x in st["capacity"]] == [2100, 4000] and st["capacity_share"] == 80
      and "machine capacity" in text, (st["capacity"], st["capacity_share"]))
r = fc.post("/ld-management/cross-training/model/configuration", data={"capacity": "Pack Singles = 2100"},
            follow_redirects=True)
db.set_current_site(SITE2)
st = application._xt_eval_settings()
db.set_current_site("SCN2")
check("and a capacity line without its FCLM function is named, the saved sheet kept",
      "could not read 1 machine capacity line" in r.get_data(as_text=True) and len(st["capacity"]) == 2)
_forget_capacity()
db.set_current_site("SCN2")
r = fc.post("/ld-management/cross-training/model/configuration", data={"forget": ["season:other"]},
            follow_redirects=True)
check("forgetting answers goes in the same save", "1 answer forgotten" in r.get_data(as_text=True))

print("\n7c. A standard whose process FCLM calls something else")
named = world()
npaths = [{"process": "Packing", "shift": "early", "target": 2, "source_departments": ["Pick"]}]
res = X.evaluate(named, npaths, dict(X.DEFAULTS))
qs = application._xt_questions(named, res, dict(X.DEFAULTS), {"policy_rules": [], "policy_processes": []}, {})
name_q = [q for q in qs if q["kind"] == "name"]
check("no volume on any shift asks once which FCLM process it is, not once per shift",
      len(name_q) == 1 and "“Packing”" in name_q[0]["text"] and ("Pack", "Pack") in name_q[0]["options"]
      and not any(q["kind"] == "thin" for q in qs), [q["text"] for q in qs])
res = X.evaluate(named, npaths, dict(X.DEFAULTS, process_aliases={"packing": "Pack"}))
check("with the names linked it is judged on Pack's volume", res["cells"][("Pack", "early")]["verdict"] == "keep",
      list(res["cells"]))
fc.post("/ld-management/cross-training/model/configuration",
        data={"answer__name:packing": "Pack", "question__name:packing": "Which is Packing?"})
db.set_current_site(SITE2)
linked = application._xt_eval_settings()["process_aliases"]
db.set_current_site("SCN2")
check("answering links the names for the evaluation", linked == {"packing": "Pack"}, linked)
fc.post("/ld-management/cross-training/model/configuration", data={"forget": ["name:packing"]})
db.set_current_site(SITE2)
linked = application._xt_eval_settings()["process_aliases"]
db.set_current_site("SCN2")
check("and forgetting the answer unlinks them", linked == {}, linked)

# Leave the scratch site as found: the checks above end on SCN2.
db.set_current_site(SITE2)
conn = db.get_db()
conn.execute("DELETE FROM app_settings WHERE key IN (?,?,?,?,?,?,?,?,?,?)",
             ("xt_staffing_policies", "xt_seasons", "xt_default_train_hours", "xt_protect_weeks",
              "xt_eval_coverage_bar", "xt_min_shifts", "xt_site_notes", "xt_answers", "xt_process_aliases",
              "xt_eval_absence_pct"))
conn.commit()
conn.close()
db.set_current_site("SCN2")
st = application._xt_eval_settings()
check("unsaved, the site's defaults apply: Peak from 20 November, SP - Auto SLAM (Smart Paper) from Pack Singles",
      st["seasons"][0]["start"] == "11-20" and st["policies"]["process:sp - auto slam"] == ["pack singles"])

print("\n8. Why shifts met plan, or did not")
c = cell(world(vets=4), 2)
d = c["diagnosis"]
check("four veterans at 100 and two cross-trainees at 80: every shift short of hours, so people",
      d["n"] == 10 and d["missed"] == 10 and d["causes"] == {"people": 10} and not d["drivers"], d["causes"])
row = d["rows"][0]
check("and the shift says by how many: 60 hours worked against 64.3 needed at its own pace, about 0.4 of a person",
      row["hours"] == 60 and row["needed_hours"] == 64.3 and row["people_short"] == 0.4, row)
# The plan is context, not the test (3 Dec): veterans steady at their own
# usual pace under a plan set higher are not a rate problem. Cross-trainees
# are judged against the veterans: 80% of their rate is the minimum.
slow = world(vet_units=800)
c = cell(slow, 2)
d = c["diagnosis"]
check("veterans at their own usual 80 against a plan of 90: no rate loss, the shortfall is hours",
      d["causes"] == {"people": 10} and not d["drivers"] and c["verdict"] == "increase", (d["causes"], c["verdict"]))
c = cell(world(vets=4, xt_units=500), 2)
d = c["diagnosis"]
check("cross-trainees at 50% of the veterans' rate, under the 80% minimum: the rate is theirs",
      d["drivers"] == [{"driver": "cross-trainees", "detail": "at their usual rate, under 80% of the veterans'", "n": 10}],
      d["drivers"])
check("so the increase the replay wants is withheld: fix the rate first, target kept",
      c["verdict"] == "fix_rate" and c["new_target"] is None and c["training_hours"] == 0,
      (c["verdict"], c.get("rate_from")))
check("and the evidence says more cross-trainees would not fix it",
      any("lost to rate, not to people" in x for x in c["evidence"])
      and any("kept until the rate is looked at" in x for x in c["evidence"]), c["evidence"])
check("the same shortfall from people is still an increase",
      cell(world(vets=4), 2)["verdict"] == "increase")
c = X.evaluate(world(vets=4), [{"process": "Pack", "shift": "early", "target": 2, "source_departments": ["Pick"]}],
               {"min_shifts": 11})["cells"][("Pack", "early")]
check("with fewer shifts than the minimum, the target is kept and the evidence says what the replay would have done",
      c["verdict"] == "keep" and c["thin_from"] == "increase" and c["thin_to"] == 3
      and any("Only 10 shifts to judge on" in x for x in c["evidence"]), (c["verdict"], c.get("thin_from")))
check("and a standard with no data keeps its target too, saying so",
      application._xt_cell_text({"verdict": "no_data", "target": 3, "sources": ["Pick"]}, 0.95)[1]
      == "Keep 3 · no data to judge")


def contended(priority=None):
    prep = world(ship_n=3, ship_need=5)
    paths = [{"process": "Pack", "shift": "early", "target": 2, "source_departments": ["Pick"]},
             {"process": "ShipWork", "shift": "early", "target": 5, "source_departments": ["Pick"]}]
    return X.evaluate(prep, paths, {"lend_priority": priority or {}})["cells"]


cells = contended()
pack = cells[("Pack", "early")]
check("two standards asking Pick for 7 when it can spare 5: both are marked contended",
      pack.get("contention") and pack["contention"][0]["days"] == 10 and pack["contention"][0]["with"] == ["ShipWork"]
      and cells[("ShipWork", "early")].get("contention"), pack.get("contention"))
check("shared out evenly, Pack's 2 still get 1.4 people, enough for its 1,000-unit gap",
      pack["shared_coverage"] == 1.0, pack.get("shared_coverage"))
pack = contended({"pick|early": ["shipwork"]})[("Pack", "early")]
check("when a manager says ShipWork comes first, Pack gets nothing on those shifts and says so",
      pack["shared_coverage"] == 0.0 and pack["coverage"] == 1.0
      and any("shared out, the current target covers 0% instead of 100%" in x for x in pack["evidence"]),
      pack.get("shared_coverage"))
check("and that is the verdict, not 'keep': covered on its own, not once the people are shared",
      pack["verdict"] == "conflict" and any("under the 95% bar" in x for x in pack["evidence"])
      and application._xt_cell_text(pack, 0.95)[1].endswith("donors shared: set priority"), pack["verdict"])
check("shared out evenly where it still covers, it stays 'keep'", contended()[("Pack", "early")]["verdict"] == "keep")
prep = X.Prepared({"roster": [], "hours": [{"employee_login": "a", "fclm_mapped": "Pick", "merged_function": "Pack",
                                            "trained_status": "Trained", "shift": "early"}],
                   "calendar": [], "process_day": [], "associate_day": [], "owner_overrides": {"Pack": "PackDept"}},
                  today=TODAY)
check("an owner given in an answer wins over the one the data implies", prep.owner["pack"] == "packdept")

rt = X.rate_table(world())
pk = next(r for r in rt["rows"] if r["key"] == "pack")
check("rate insights: Pack veterans 100 an hour on 500 hours, cross-trainees 80 on 200, 20% lower",
      pk["vet"] == {"rate": 100.0, "hours": 500.0} and pk["xt"] == {"rate": 80.0, "hours": 200.0}
      and pk["xt_vs_vet"] == -20 and pk["by_department"][0]["department"] == "Pick", pk)

# Review findings, 1 Dec.
unplanned = world()
for (d, sh, p), rows in list(unplanned.work.items()):
    if p == "pickwork":
        for k in list(unplanned.pday):
            if k[2] == "pickwork":
                unplanned.pday[k] = dict(unplanned.pday[k], plan_rate=None)
unplanned.__dict__.pop("_usual_plan", None)
mixed = X.labour_mix(unplanned, HISTORY[0], HISTORY[-1])
planned_only = X.labour_mix(world(pick_n=0, pick_need=0, xt_on_pack=2), HISTORY[0], HISTORY[-1])
check("work with no plan does not inflate '% of plan', and says how much of the work it rests on",
      mixed["overview"][0]["vet"]["pct"] <= 130 and (mixed["overview"][0]["vet"]["plan_cover"] or 1) <= 1,
      mixed["overview"][0])
cal = world()
last = max(d for (_c, d) in cal.scheduled)
after = (date.fromisoformat(last) + timedelta(days=1)).isoformat()
check("a date past the loaded schedule is unknown, not a day off",
      cal.is_scheduled("vet0", last) is True and cal.is_scheduled("vet0", after) is None)

import subprocess
code = ("import json, hashlib, xt_planning as X; from datetime import date; "
        "d = X.sample_data([{'process': 'Pick', 'shift': 'early', 'target': 6, 'source_departments': ['Receive']}], "
        "today=date(2026, 10, 1), weeks=6); "
        "print(hashlib.md5(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest())")
digests = {subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          env=dict(os.environ, PYTHONHASHSEED=str(seed)),
                          cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))).stdout.strip()
           for seed in (1, 2, 3)}
check("the sample is the same in every web worker (it once followed the hash seed)", len(digests) == 1, digests)

print("\n9. The overview, the evidence page and the Configuration tab")
html = pc.get("/ld-management/cross-training?tab=model&mview=standards&sample=1&basis=history", follow_redirects=True).get_data(as_text=True)
import re as _re
links = [x.replace("&amp;", "&") for x in _re.findall(r'class="xtw-cell[^"]*" href="([^"]+)"', html)]
check("the standards overview links to individual path shifts", "xtw-table" in html and len(links) >= 10, len(links))
pc.get("/ld-management/cross-training?tab=model&mview=config&sample=1", follow_redirects=True)
back = pc.get("/ld-management/cross-training?tab=model&mview=standards&sample=1", follow_redirects=True).get_data(as_text=True)
check("after opening Configuration, the Standards workspace still opens directly", "xtw-table" in back
      and '<h2 class="xs-title">Configuration' not in back)
check("configuration controls are on the settings view", 'id="xs-config"' not in html and "mview=config" in html)
if links:
    r = pc.get(links[0], follow_redirects=True)
    page = r.get_data(as_text=True)
    check("a selected path shift opens its evidence and assumptions", r.status_code == 200 and
          all(x in page for x in ("xtw-verdict", "Source capacity available", "Assumptions and limits")))
check("an unknown standard goes back to the tab with a reason",
      "not in the current evaluation" in pc.get("/ld-management/cross-training/model/standard?cell=nothing%7Cearly&sample=1",
                                                follow_redirects=True).get_data(as_text=True))
html = pc.get("/ld-management/cross-training?tab=model&mview=config&sample=1", follow_redirects=True).get_data(as_text=True)
check("Configuration holds the questions, the settings, the policies and what it has learned",
      all(x in html for x in ('id="xs-questions"', 'id="xs-config"', 'id="xs-policies"', "Fewest shifts to move a target"))
      and "Questions are off on sample data" in html)
check("and Insights shows veteran and cross-trainee rates per process",
      "Rates per process" in pc.get("/ld-management/cross-training?tab=insights",
                                    follow_redirects=True).get_data(as_text=True))

print("\n9b. Targets that are a share of headcount")
# Standards are set as a percentage of their sources' headcount on the
# shift. The replay recommended counts only, and a manager edits the
# percentage; a count alone could not be typed in, and did not follow
# headcount when it moved.
pr = X.evaluate(world(vets=4), [{"process": "Pack", "shift": "early", "target": 1, "pct": 0.1, "headcount": 10,
                                 "source_departments": ["Pick"], "label": "Pick to Pack"}], {})
pc_cell = pr["cells"][("Pack", "early")]
check("a percentage standard's recommendation is stated as the share that reaches it",
      pc_cell["verdict"] == "increase" and pc_cell["pct"] == 0.1 and pc_cell["headcount"] == 10
      and pc_cell.get("new_pct") == 0.3 and pc_cell.get("new_pct_target") == 3, (pc_cell["verdict"], pc_cell.get("new_pct")))
check("and the evidence says what the share is now and what it becomes",
      any("10% of the 10 people in its sources on earlys, which is 1. 3 is 30% of them" in x for x in pc_cell["evidence"]),
      pc_cell["evidence"])
top, line = application._xt_cell_text(pc_cell, 0.95)
check("the grid shows both the count and the share", "1 (10%)" in top and "Increase to 3 (30% of 10)" in line, (top, line))
check("a share is rounded up, so it never delivers fewer than asked",
      X.pct_for(7, 30) == 0.24 and round(30 * 0.24) >= 7 and X.pct_for(1, 3) == 0.34 and X.pct_for(5, 0) is None)
fixed = X.evaluate(world(vets=4), [{"process": "Pack", "shift": "early", "target": 1, "source_departments": ["Pick"],
                                    "label": "Pick to Pack"}], {})["cells"][("Pack", "early")]
check("a fixed-count target stays a count", fixed.get("new_pct") is None and "%" not in application._xt_cell_text(fixed, .95)[0])

print("\n9c. Labour balance: the swing in each team's own volume (3 Dec)")
# The site's strategy, from its senior: keep each team's veteran share high
# (the rate follows), lend from a team's quiet shifts to another's busy
# ones against who SSPOT has rostered, and train no more cross-trainees
# than the busy shifts call for.
def swing_world(off_mondays=0, days=14):
    """Receive owns Stow: 20,000 units on Mondays (the whole team's work)
    down to 10,000 on Fridays (half of it).
    Pack owns Pack: the other way round. 20 people each at 100 an hour, 10-hour
    shifts. `off_mondays` of Receive's people are rostered off on Mondays."""
    start = date(2026, 11, 2)                       # a Monday
    hours, roster, cal, pday, aday = [], [], [], [], []
    for dept, proc in (("Receive", "Stow"), ("Pack", "Pack")):
        for i in range(20):
            login = f"zqs_{dept.lower()}{i}"
            code = f"C{dept[0]}{'OFFMON' if dept == 'Receive' and i < off_mondays else 'ALL'}"
            roster.append({"employee_login": login, "shift_pattern": code, "shift": "early"})
            hours.append({"employee_login": login, "fclm_mapped": dept, "merged_function": proc,
                          "trained_status": "Trained", "shift_pattern": code, "shift": "early"})
    for n in range(days):
        d = start + timedelta(days=n)
        if d.weekday() > 4:
            continue
        ds = d.isoformat()
        for code in ("CRALL", "CROFFMON", "CPALL"):
            if code == "CROFFMON" and d.weekday() == 0:
                continue
            cal.append({"shift_code": code, "side": "IB", "shift": "early", "work_date": ds, "hours": 10.0, "pattern": "Day"})
        stow = 20000 - 2500 * d.weekday()           # Mon 20,000 .. Fri 10,000
        pack = 10000 + 2500 * d.weekday()           # Mon 10,000 .. Fri 20,000
        for dept, proc, vol in (("Receive", "Stow", stow), ("Pack", "Pack", pack)):
            pday.append({"work_date": ds, "shift": "early", "process": proc, "department": dept, "units": vol,
                         "hours": vol / 100, "plan_units": vol, "plan_rate": 100})
            here = [i for i in range(20) if not (dept == "Receive" and i < off_mondays and d.weekday() == 0)]
            for k, i in enumerate(here):            # as many on the process as the volume needs
                busy = k < vol / 1000
                aday.append({"work_date": ds, "shift": "early", "employee_login": f"zqs_{dept.lower()}{i}",
                             "process": proc if busy else "Indirect", "units": 1000 if busy else 0, "hours": 10})
    return X.Prepared({"roster": roster, "hours": hours, "calendar": cal, "process_day": pday, "associate_day": aday},
                      today=start + timedelta(days=days + 1), window_weeks=max(2, days // 7))


bal = X.labour_balance(swing_world(), {"absence_pct": 0})
rcv = bal[("receive", "early")]
check("1M on a Monday and 500k on a Friday, in miniature: a 50% swing, Mondays busiest, Fridays quietest",
      rcv["swing"] == 0.5 and rcv["busiest_weekday"] == "Mondays" and rcv["quietest_weekday"] == "Fridays",
      {k: rcv[k] for k in ("swing", "busiest_weekday", "quietest_weekday")})
check("so on its quiet shifts half its rostered people are spare",
      rcv["spare_quiet"] == 10 and rcv["available_median"] == 20 and rcv["veteran_share"] == 1.0, rcv)
off = swing_world(off_mondays=8, days=28)
bal_off = X.labour_balance(off, {"absence_pct": 0})
check("the SSPOT roster counts: eight rostered off on Mondays leave Receive eight short there",
      bal_off[("receive", "early")]["short_days"] >= 3 and bal_off[("receive", "early")]["spare_busy"] == -8,
      {k: bal_off[("receive", "early")][k] for k in ("short_days", "spare_busy")})
cell_b = X.balance_for_cell(off, bal_off, "stow", "early", ["pack"], 20, 2)
check("and the pool that covers it is eight, from a source with people spare on those Mondays",
      cell_b["pool_for_busy_days"] == 8 and cell_b["sources_spare_on_short_days"] >= 8 and cell_b["overcapacity"],
      cell_b)
check("a target of 8 there is not overcapacity",
      not X.balance_for_cell(off, bal_off, "stow", "early", ["pack"], 8, 1)["overcapacity"])
ev = X.evaluate(swing_world(), [{"process": "Stow", "shift": "early", "target": 6, "source_departments": ["Pack"],
                                 "label": "Pack to Stow"}], {"absence_pct": 0})["cells"][("Stow", "early")]
check("a standard into a team that is never short is overcapacity, and the evidence says why",
      ev["balance"]["overcapacity"] and any("cover for absence, not for volume" in x for x in ev["evidence"])
      and any("more cross-trainees than the volume calls for" in x for x in ev["evidence"]), ev["evidence"][-3:])
pick = X.check_prediction(off, dict(ev, balance=cell_b, target=8), {"action": "increase", "target": 15}, {"absence_pct": 0})
check("and a model's pick above the busy-day pool is flagged as overcapacity",
      pick and any("overcapacity" in f for f in pick["flags"]), pick and pick["flags"])

print("\n9d. Peak is the test, not the risk (10 Dec)")
# SCN2 shipped peak at full capacity with SNS 14 trained against 30, and
# every target stayed: inside the protected season a decrease became a
# hold, so the page went on asking for 16 more people to be trained.


def peak_world(trained=6, used=6, met=True, today=None, start=date(2026, 11, 20), days=20,
               capacity=None, on_line=1.0):
    """Receive owns Stow with 16 veterans. Of Pack's 30, `trained` are
    trained in Stow and `used` of them work it on every Peak shift; the
    weeks before Peak, Receive's veterans do Stow alone. With `met` false,
    the plan asks for 4,000 more a shift than was shipped. With
    `capacity` (lines of xt_planning.parse_capacity), Stow's units go
    through FCLM's "Stow Line / Stow Each" stream, `on_line` of them,
    the rest through "Stow Line / Stow Manual"."""
    hours, roster, cal, pday, aday, streams = [], [], [], [], [], []
    for dept, proc, n in (("Receive", "Stow", 16), ("Pack", "Pack", 30)):
        for i in range(n):
            login = f"zpk_{dept.lower()}{i}"
            roster.append({"employee_login": login, "shift_pattern": "CALL", "shift": "early"})
            hours.append({"employee_login": login, "fclm_mapped": dept, "merged_function": proc,
                          "trained_status": "Trained", "shift_pattern": "CALL", "shift": "early"})
            if dept == "Pack" and i < trained:
                hours.append({"employee_login": login, "fclm_mapped": dept, "merged_function": "Stow",
                              "trained_status": "Trained", "shift_pattern": "CALL", "shift": "early"})
    first = start - timedelta(days=35)
    for k in range((start - first).days + days):
        d = first + timedelta(days=k)
        ds, inpeak = d.isoformat(), d >= start
        cal.append({"shift_code": "CALL", "side": "IB", "shift": "early", "work_date": ds, "hours": 10.0, "pattern": "Day"})
        stow = 16000 + 1000 * used if inpeak else 14000
        pday.append({"work_date": ds, "shift": "early", "process": "Stow", "department": "Receive", "units": stow,
                     "hours": stow / 100, "plan_units": stow if met else stow + 4000, "plan_rate": 100})
        streams.append({"work_date": ds, "shift": "early", "process_name": "Stow Line", "function_name": "Stow Each",
                        "process": "Stow", "units": stow * on_line})
        streams.append({"work_date": ds, "shift": "early", "process_name": "Stow Line", "function_name": "Stow Manual",
                        "process": "Stow", "units": stow * (1 - on_line)})
        pday.append({"work_date": ds, "shift": "early", "process": "Pack", "department": "Pack",
                     "units": 20000, "hours": 200, "plan_units": 20000, "plan_rate": 100})
        for i in range(16):
            busy = inpeak or i < 14
            aday.append({"work_date": ds, "shift": "early", "employee_login": f"zpk_receive{i}",
                         "process": "Stow" if busy else "Indirect", "units": 1000 if busy else 0, "hours": 10})
        lent = used if inpeak else 0
        for i in range(30):
            proc = "Stow" if i < lent else ("Pack" if i < lent + 20 else "Indirect")
            aday.append({"work_date": ds, "shift": "early", "employee_login": f"zpk_pack{i}", "process": proc,
                         "units": 0 if proc == "Indirect" else 1000, "hours": 10})
    return X.Prepared({"roster": roster, "hours": hours, "calendar": cal, "process_day": pday, "associate_day": aday,
                       "capacity": {"lines": capacity, "share": 85, "streams": streams} if capacity else None},
                      today=today or start + timedelta(days=days), window_weeks=8)


PEAK = {"absence_pct": 0, "seasons": X.parse_seasons(X.DEFAULT_SEASONS)[0], "protect_weeks": 8}
PEAK_PATH = [{"process": "Stow", "shift": "early", "target": 20, "source_departments": ["Pack"], "label": "Pack to Stow"}]


def peak_cell(**kw):
    return X.evaluate(peak_world(**kw), PEAK_PATH, PEAK)["cells"][("Stow", "early")]


pc = peak_cell()
check("peak shipped with 6 trained against 20: the replay lowers the target to 6, in the season",
      pc["verdict"] == "decrease" and pc["new_target"] == 6 and pc["season_met"] == pc["season_shifts"] == 20,
      {k: pc.get(k) for k in ("verdict", "new_target", "held_from", "season_met", "season_shifts")})
check("and says peak itself is the test, and that the cut untrains nobody",
      any("Peak itself is the test" in x and "untrains nobody" in x for x in pc["evidence"]), pc["evidence"][:6])
pre = peak_cell(today=date(2026, 11, 10))
check("before peak the pool is still held: the weeks ahead of a season keep the target",
      pre["verdict"] == "hold" and pre["target"] == 20, {k: pre.get(k) for k in ("verdict", "held_from", "season")})
check("and says why: rebuilding costs the training hours",
      any("rebuilding it costs 40 hours a head" in x for x in pre["evidence"]), pre["evidence"])
more = peak_cell(trained=12, used=6)
check("in the season a cut never goes below the people trained now (12, though 6 were used)",
      more["verdict"] == "decrease" and more["new_target"] == 12 and more["held_from"] == 6,
      {k: more.get(k) for k in ("verdict", "new_target", "held_from")})
check("and with the people trained close to the target, nothing moves",
      peak_cell(trained=19, used=6)["verdict"] == "keep")
miss = peak_cell(met=False)
check("peak shifts that missed plan say what data would tell labour from the building's capacity",
      miss.get("data_needed") and "capacity" in miss["data_needed"] and "0 of 20" in miss["data_needed"]
      and miss["data_needed"] in miss["evidence"] and not pc.get("data_needed"), miss.get("data_needed"))
from xt_targets import TargetReview
WS = {"min_shifts": 8, "coverage_bar": .95, "train_hours": {}, "default_train_hours": 40,
      "seasons": PEAK["seasons"], "protect_weeks": 8}
WS_PATH = {"target": 20, "trained": 6, "headcount": 30, "source_keys": ["pack"], "process_key": "stow",
           "qualification_key": "stow", "shift": "early", "sample": False}
ws = TargetReview(peak_world(), WS, {}).evaluate_path(WS_PATH, set())
check("the target workspace lowers it to 6 too, saying why",
      ws["options"][0]["key"] == "decrease" and ws["options"][0]["target"] == 6
      and "Peak itself is the test" in ws["options"][0]["reason"], [(o["key"], o["target"]) for o in ws["options"]])
ws_pre = TargetReview(peak_world(today=date(2026, 11, 10)), WS, {}).evaluate_path(WS_PATH, set())
check("and before peak the workspace keeps it", ws_pre["options"][0]["key"] in ("keep", "hold"),
      [(o["key"], o["target"]) for o in ws_pre["options"]])
ws_miss = TargetReview(peak_world(met=False), WS, {}).evaluate_path(WS_PATH, set())
check("and names the missing capacity data when peak shifts missed plan",
      any("capacity" in n for n in ws_miss.get("notes") or []), ws_miss.get("notes"))

print("\n9e. Machine capacity: a shift the lines capped is not short of people (10 Dec)")
lines, bad = X.parse_capacity(X.DEFAULT_CAPACITY + "\nnot a line\nPack Singles / Scan Verify Small = lots")
check("SCN2's capacity sheet reads, combined streams included, and bad lines are named",
      len(lines) == 8 and lines[-1]["tph"] == 6700
      and lines[-1]["streams"] == [("packsingles", "slamatpack"), ("packlevautofold", "smartpaper")]
      and bad == ["not a line", "Pack Singles / Scan Verify Small = lots"], (len(lines), bad))
# 2,000 an hour over a 10-hour shift, full at 85%: 17,000. Peak shipped
# 22,000 a shift against a plan of 26,000; the weeks before, 14,000.
STOW_LINE, _ = X.parse_capacity("Stow Line / Stow Each = 2000")
cap_world = peak_world(met=False, capacity=STOW_LINE)
cap = X.evaluate(cap_world, PEAK_PATH, PEAK)["cells"][("Stow", "early")]
check("peak shifts that shipped at the line's capacity count as met, and none before peak is capped",
      cap["capped_shifts"] == 20 and cap["season_met"] == 20 and len(cap_world.capped) == 20
      and all(d >= "2026-11-20" for d, _s, _p in cap_world.capped),
      {k: cap.get(k) for k in ("capped_shifts", "season_met", "season_shifts")})
check("so the target comes down to the people trained, with no data asked for",
      cap["verdict"] == "decrease" and cap["new_target"] == 6 and not cap.get("data_needed")
      and any("ran at the machines' capacity" in x and "Stow Line / Stow Each" in x for x in cap["evidence"]),
      (cap["verdict"], cap.get("new_target"), cap.get("data_needed")))
check("the shipped row is copied, never changed: the plan as read is kept on it",
      cap_world.pday[("2026-12-01", "early", "stow")]["capped"]["plan_units"] == 26000
      and cap_world.pday[("2026-12-01", "early", "stow")]["plan_units"] == 22000)
# 1,200 an hour is full at 10,200 a shift; half of peak's 22,000 is
# 11,000 through it, so the line is full but carries only half of Stow.
small, _ = X.parse_capacity("Stow Line / Stow Each = 1200")
half_world = peak_world(met=False, capacity=small, on_line=0.5)
half = X.evaluate(half_world, PEAK_PATH, PEAK)["cells"][("Stow", "early")]
check("a process worked half off a full line is not capped by it: people could still have moved more",
      half["capped_shifts"] == 0 and half["season_met"] == 0 and "stow" in half_world.capacity_known,
      half["capped_shifts"])
big, _ = X.parse_capacity("Stow Line / Stow Each = 3000")
check("a line well under its maximum caps nothing",
      X.evaluate(peak_world(met=False, capacity=big), PEAK_PATH, PEAK)["cells"][("Stow", "early")]["capped_shifts"] == 0)
ws_cap = TargetReview(peak_world(met=False, capacity=STOW_LINE), WS, {}).evaluate_path(WS_PATH, set())
check("the workspace reads the capped plan too: lowered to 6, not a hire",
      ws_cap["options"][0]["key"] == "decrease" and ws_cap["options"][0]["target"] == 6
      and not any("capacity" in n for n in ws_cap.get("notes") or []),
      [(o["key"], o["target"]) for o in ws_cap["options"]])

# The site's tables: the units through each stream come out of the
# stored FCLM rows with the stream's FCLM process name and LDIS process.
_c = db.get_db()
_c.execute("INSERT INTO fclm_streams (process_id, function_id, process_name, function_name, job, process) "
           "VALUES (?, ?, ?, ?, ?, ?)", ("9999001", "9999002", "Zz Cap Line", "Zz Scan", "Zz Job", "Zz Job"))
for login, units in (("zzcap1", 400), ("zzcap2", 600)):
    _c.execute("INSERT INTO fclm_stream_rows (span, period, shift, employee_login, process_id, function_id, "
               "function_name, units, hours) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
               ("day", "2031-01-05", "early", login, "9999001", "9999002", "Zz Scan", units, 5))
_c.commit()
_c.close()
try:
    got = [r for r in db.fclm_capacity_streams(since="2031-01-01") if r["process_name"] == "Zz Cap Line"]
    check("stored FCLM rows give each stream's units a shift, its FCLM process and its LDIS process",
          len(got) == 1 and got[0]["units"] == 1000 and got[0]["process"] == "Zz Job"
          and got[0]["function_name"] == "Zz Scan", got)
    _seeding = []
    _real_streams = db.get_fclm_streams
    db.get_fclm_streams = lambda: _seeding.append(1) or _real_streams()
    try:
        db.fclm_capacity_streams(since="2031-01-01")
    finally:
        db.get_fclm_streams = _real_streams
    # get_fclm_streams() seeds an empty map and renames processes across
    # the site; through the capacity read, a fresh site's model tab did.
    check("reading the streams for capacity never seeds the map or renames processes", not _seeding)
    loaded = db.load_planning_data(since="2031-01-01", capacity={"lines": STOW_LINE, "share": 85})
    check("and the planning data carries them when capacity is set, and not otherwise",
          loaded["capacity"]["lines"] == STOW_LINE and any(r["process"] == "Zz Job" for r in loaded["capacity"]["streams"])
          and db.load_planning_data(since="2031-01-01")["capacity"] is None)
finally:
    _c = db.get_db()
    _c.execute("DELETE FROM fclm_stream_rows WHERE process_id = ?", ("9999001",))
    _c.execute("DELETE FROM fclm_streams WHERE process_id = ?", ("9999001",))
    _c.commit()
    _c.close()
_seen = {}
_real_load = db.load_planning_data
def _spy_load(*a, **kw):
    _seen.update(kw)
    return _real_load(*a, **kw)
db.load_planning_data = _spy_load
try:
    application._XT_PREP_CACHE.clear()
    with application.app.test_request_context("/"):
        application._xt_prepared(False, 8, [], 9.5)
finally:
    db.load_planning_data = _real_load
    application._XT_PREP_CACHE.clear()
check("the site's prepared data is loaded with its machine capacity",
      (_seen.get("capacity") or {}).get("lines") and _seen["capacity"].get("share"), _seen.get("capacity"))
rolled = __import__("xt_processes").roll_up_sm_history({"capacity": {"lines": [], "streams": [
    {"process": "SP - SM1", "units": 5}, {"process": None, "units": 1}]}})
check("the SM streams count toward Pack Singles when SM is rolled up, like their hours",
      [r["process"] for r in rolled["capacity"]["streams"]] == ["Pack Singles", None], rolled["capacity"])

check("LDOC is told peak is the test, to state its assumption and say which data it needs",
      all(t in application.CLM_LLM_SYSTEM_PREDICT for t in ("the season is the test", "State the assumption",
                                                              "data_needed", "shifts_capped_by_machines")))

print("\n10. Questions that build the context")
slow = world(vets=4, xt_units=500)
paths = [{"process": "Pack", "shift": "early", "target": 2, "source_departments": ["Pick"]}]
st = dict(X.DEFAULTS, seasons=[{"name": "Peak", "start": "11-20", "end": "01-03", "protect": True}], min_shifts=11)
res = X.evaluate(slow, paths, st)
qs = application._xt_questions(slow, res, st, {"policy_rules": [{"kind": "process", "name": "Smart Paper", "known": False,
                                                                  "allowed": ["Pack Singles"]}],
                                                "policy_processes": ["Pack"]}, {})
kinds = {q["kind"]: q for q in qs}
check("it asks why cross-trainees run 50% under veterans, with the figures",
      "rate" in kinds and "50% lower" in kinds["rate"]["text"], [q["text"] for q in qs])
check("it asks whether a thinly evidenced standard really runs on that shift", "thin" in kinds)
check("it asks what a policy that matches nothing is called", "policy" in kinds and "Smart Paper" in kinds["policy"]["text"])
check("and whether there is a season besides Peak", "season" in kinds and "Besides Peak" in kinds["season"]["text"])
check("an answered question is not asked again",
      not any(q["kind"] == "rate" for q in application._xt_questions(
          slow, res, st, {"policy_rules": [], "policy_processes": []}, {"rate:pack": {"value": "learning"}})))

# Asking back. "Which cross-trainees, from where?" — on a process only its
# own department staffs, the answer showed who the replay was counting.
bd = X.rate_breakdown(slow, "Pack")
check("the evidence behind a rate question: the owner, how it was decided, veterans, cross-trainees by department",
      bd["owner"] == "PackDept" and bd["owner_how"] == "volume" and bd["vet"]["people"] == 4 and bd["vet"]["rate"] == 100
      and bd["by_dept"] == [{"department": "Pick", "people": 2, "hours": bd["by_dept"][0]["hours"], "rate": 50.0,
                             "pct_of_vet": 50}], bd)
check("and the people themselves, everyone who worked it, each with home department, units, rate and side",
      len(bd["people"]) == 6
      and [p["login"] for p in bd["people"] if p["group"] == "cross-trainee"] == ["pick0", "pick1"]
      and all(p["department"] == "PackDept" for p in bd["people"] if p["group"] == "veteran")
      and next(p for p in bd["people"] if p["login"] == "pick0")["units"] == 5000, bd["people"])
check("someone with no home department is shown apart, not counted as a cross-trainee",
      (X.rate_breakdown(world(stranger=True), "Pack")["no_home"] or {}).get("people") == 1
      and all(r["department"] for r in X.rate_breakdown(world(stranger=True), "Pack")["by_dept"]))
idx = X.department_xt_index(slow)
check("each department's cross-trainees against veterans, across the processes they work",
      idx == [{"department": "Pick", "hours": idx[0]["hours"], "people": 2, "processes": 1, "pct_of_vet": 50}], idx)
fake = {"_prep": slow, "questions": qs, "weeks": 14, "settings": st}
real_view = application.build_standards_view
application.build_standards_view = lambda scenario="general": fake
try:
    ac = client(SITE2)
    rq = next(q for q in qs if q["kind"] == "rate")
    ev = ac.get("/ld-management/cross-training/model/question?qid=" + rq["id"]).get_json()
    check("asked back, the page gets the evidence as a fragment, with no reload",
          ev["status"] == "ok" and "The replay treats <strong>PackDept</strong>" in ev["html"]
          and "pick0" in ev["html"] and "% of veterans" in ev["html"] and "The AI is off here" in ev["html"],
          ev.get("status"))
    off = ac.post("/ld-management/cross-training/model/question-ask",
                  data={"qid": rq["id"], "ask": "Which departments are they from?"}).get_json()
    check("with the AI off, a typed question says so rather than inventing an answer",
          off["status"] == "off" and not off["answer"])
    asked = []

    def ask_stub(body):
        payload = json.loads(body["messages"][0]["content"])
        asked.append(payload)
        return {"content": [{"type": "text", "text": json.dumps({"answer": [
            "They are all from Pick, at 50% of the veterans' rate.", "There are 7777 of them."],
            "people": ["pick0", "ghost99"]})}], "stop_reason": "end_turn"}
    os.environ["LDIS_BEDROCK_MODEL_ID"] = "stub-model"
    bedrock_client.set_transport(ask_stub)
    on = ac.post("/ld-management/cross-training/model/question-ask",
                 data={"qid": rq["id"], "ask": "Which departments are they from?"}).get_json()
    check("with it on, the answer keeps the sentences the evidence supports and drops an invented figure",
          on["status"] == "ok" and on["answer"] == ["They are all from Pick, at 50% of the veterans' rate."]
          and on["dropped"] == 1, on)
    sent_people = asked[-1]["evidence"]["breakdown"]["people"] if asked else []
    check("the model is told the question, the evidence and the manager's words, and every person who worked it",
          asked and asked[-1]["manager_asks"] == "Which departments are they from?"
          and {p["login"] for p in sent_people} == {"vet0", "vet1", "vet2", "vet3", "pick0", "pick1"}
          and all({"hours", "units", "rate", "group"} <= set(p) for p in sent_people), sent_people[:2])
    check("the people it names come back with the app's own figures; a login it made up is ignored",
          [p["login"] for p in on["people"]] == ["pick0"] and on["people"][0]["rate"] == 50.0
          and on["people"][0]["group"] == "cross-trainee" and on["people"][0]["hours"] == 100.0, on.get("people"))
    check("and the tables come back with the answer, computed with it", "The replay treats" in (on.get("html") or ""))
finally:
    application.build_standards_view = real_view
    bedrock_client.set_transport(None)
    os.environ.pop("LDIS_BEDROCK_MODEL_ID", None)
am = application.application.test_client()
with am.session_transaction() as sess:
    sess["login"], sess["role"], sess["auth_source"], sess["site"] = "am000000", "am", "manual", SITE2
check("an area manager cannot ask for the evidence, or ask the AI",
      am.get("/ld-management/cross-training/model/question?qid=rate:pack").status_code == 403
      and am.post("/ld-management/cross-training/model/question-ask",
                  data={"qid": "rate:pack", "ask": "x"}).status_code == 403)


def answers_setting(key):
    db.set_current_site(SITE2)
    value = db.get_app_setting(key)
    db.set_current_site("SCN2")
    return json.loads(value) if value else None


# The real tab, on sample data, handed the paper world's questions: the
# planning site holds no data at this point, so it would ask nothing.


def with_questions(scenario="general"):
    view = real_view(scenario)
    view["sample"], view["questions"] = False, qs
    return view


application.build_standards_view = with_questions
try:
    qpage = fc.get("/ld-management/cross-training?tab=model&mview=config&sample=1",
                   follow_redirects=True).get_data(as_text=True)
finally:
    application.build_standards_view = real_view
check("each open question can be asked about in place, outside the one Save",
      'class="xs-q-ask"' in qpage and 'class="xs-q-askbox"' in qpage and 'name="ask' not in qpage
      and "/model/question?" in qpage, qpage.count('data-qid='))
fc.post("/ld-management/cross-training/model/answer", data={"qid": "owner:smart paper", "value": "Pack Singles",
                                                             "process": "Smart Paper", "question": "Who owns it?"})
check("answering who owns a process sets the owner, and keeps the answer",
      answers_setting("xt_process_owners") == {"Smart Paper": "Pack Singles"}
      and answers_setting("xt_answers")["owner:smart paper"]["value"] == "Pack Singles")
fc.post("/ld-management/cross-training/model/answer", data={"qid": "owner:smart paper", "action": "forget"})
check("forgetting it undoes the owner", answers_setting("xt_process_owners") == {}
      and "owner:smart paper" not in answers_setting("xt_answers"))
fc.post("/ld-management/cross-training/model/answer", data={"qid": "priority:pick|early", "value": "ShipWork"})
check("answering which standard comes first sets the lending order",
      answers_setting("xt_lend_priority") == {"pick|early": ["shipwork"]})
r = fc.post("/ld-management/cross-training/model/answer", data={"qid": "season:other", "value": "",
                                                                 "note": "Prime Day = 07-31"}, follow_redirects=True)
check("a season that cannot be read is refused with the format", "Prime Day = 07-08 to 07-12" in r.get_data(as_text=True))
fc.post("/ld-management/cross-training/model/answer", data={"qid": "season:other", "value": "",
                                                             "note": "Prime Day = 07-08 to 07-12 protect"})
db.set_current_site(SITE2)
seasons = application._xt_eval_settings()["seasons"]
db.set_current_site("SCN2")
check("and one that can is added to the seasons the replay respects",
      [x["name"] for x in seasons] == ["Peak", "Prime Day"] and seasons[1]["protect"], seasons)
db.set_current_site(SITE2)
conn = db.get_db()
conn.execute("DELETE FROM app_settings WHERE key IN (?,?,?,?)",
             ("xt_answers", "xt_process_owners", "xt_lend_priority", "xt_seasons"))
conn.commit()
conn.close()
db.set_current_site("SCN2")

print("\n" + "=" * 62)
if fails:
    print(f"{len(fails)} CROSS-TRAINING PLANNING CHECK(S) FAILED")
    for name in fails:
        print("  -", name)
    sys.exit(1)
print("ALL CROSS-TRAINING PLANNING CHECKS PASSED")
