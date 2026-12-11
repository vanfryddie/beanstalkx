"""Path-level replay, Standards parity and consultation checks."""
import json
import os
import re
import sys
import tempfile
from datetime import date, timedelta
from html import unescape
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import application as app
import bedrock_client as bedrock
import db
from xt_planning import Prepared
from xt_processes import roll_up_sm_history
from xt_targets import TargetReview

TODAY = date(2026, 12, 2)
SETTINGS = {"min_shifts": 8, "coverage_bar": .95, "train_hours": {}, "default_train_hours": 20}
SH = "early"
URL = "/ld-management/cross-training?tab=model"
CONSULT = "/ld-management/cross-training/model/standard-consult"


def fixture(demand=4800, planned=True, include_elsewhere=False, conflicting_shift=False):
    """There are two approved routes into the same Pack process."""
    depts = {"Pack": ("Pack Work", 2, 2), "Pick": ("Pick Work", 5, 1),
             "Receive": ("Receive Work", 6, 3)}
    roster, hours, process_day, work, calendar = [], [], [], [], []
    dates = [(TODAY - timedelta(days=i)).isoformat() for i in range(24, 0, -1)]
    for department, (process, count, qualified) in depts.items():
        for i in range(count):
            login = f"synthetic_target_{department.lower()}{i}"
            roster.append({"employee_login": login, "shift": SH, "shift_pattern": "DTEST"})
            for name in {process} | ({"Pack Work"} if i < qualified else set()):
                shift = "late" if conflicting_shift and department == "Pick" and name == "Pack Work" else SH
                hours.append({"employee_login": login, "fclm_mapped": department, "shift": shift,
                              "shift_pattern": "DTEST", "merged_function": name, "trained_status": "Trained"})
    for day in dates:
        calendar.append({"shift_code": "DTEST", "work_date": day, "hours": 10, "shift": SH})
        for department, (process, count, _) in depts.items():
            n = demand if department == "Pack" else 1200
            process_day.append({"work_date": day, "shift": SH, "process": process, "department": department,
                                "units": n, "hours": n / 100, "plan_units": n if planned else None, "plan_rate": 100})
            for i in range(count):
                login = f"synthetic_target_{department.lower()}{i}"
                booked = 10 if department == "Pack" else 2
                work.append({"work_date": day, "shift": SH, "process": process,
                             "employee_login": login, "hours": booked, "units": 100 * booked})
            if department != "Pack":
                work.append({"work_date": day, "shift": SH, "process": "Pack Work",
                             "employee_login": f"synthetic_target_{department.lower()}0", "units": 500, "hours": 5})
        if include_elsewhere:
            work.append({"work_date": day, "shift": SH, "process": "Support",
                         "employee_login": "synthetic_target_pick0", "hours": 7, "units": 0})
    return Prepared({"roster": roster, "hours": hours, "calendar": calendar, "process_day": process_day,
                     "associate_day": work}, today=TODAY)


def standard(dept, target, trained, headcount):
    return {"target": target, "trained": trained, "headcount": headcount, "source_keys": [dept],
            "process_key": "pack work", "qualification_key": "pack work", "shift": SH, "sample": False}


def check(label, assertion):
    assert assertion, label
    print("  PASS  " + label)


def engine():
    pick = standard("pick", 1, 1, 5)
    receive = standard("receive", 4, 3, 6)
    review = TargetReview(fixture(), SETTINGS, {})
    a, b = review.evaluate_path(pick, {"receive"}), review.evaluate_path(receive, {"pick"})
    check("same destination yields different route-specific calls", a["options"][0]["key"] == "keep"
          and b["options"][0]["key"] == "decrease" and b["options"][0]["target"] == 3)
    check("recommended coverage holds the other approved source fixed",
          a["peer_sources"] == ["Receive"] and b["peer_sources"] == ["Pick"]
          and b["options"][0]["coverage"] == 1)
    check("route evidence reflects only its own observed people and hours",
          a["peak"] == b["peak"] == 1 and a["source_hours"] == 120)
    check("destination hours share and home qualifications use the same shift",
          a["home_qualified"] == 2 and a["home_share"] == 2 / 3 and a["external_share"] == 1 / 3)
    a = TargetReview(fixture(demand=6000), SETTINGS, {}).evaluate_path(pick, {"receive"})
    check("a larger workload yields a feasible path-specific increase",
          a["options"][0]["key"] == "increase" and a["options"][0]["target"] == 2)
    a = review.evaluate_path(dict(pick, trained=2), {"receive"})
    check("a roster mismatch prevents a numerical recommendation",
          a["options"][0]["key"] == "hold" and a["pool_match"] is False and a["coverage"] is None)
    a = TargetReview(fixture(conflicting_shift=True), SETTINGS, {}).evaluate_path(pick, {"receive"})
    check("a qualification recorded on a different shift does not count towards this path shift",
          a["roster_qualified"] == 0 and a["options"][0]["key"] == "hold")
    a = review.evaluate_path(pick, {"pick", "receive"})
    check("shared source standards cannot double-count the same pool",
          a["options"][0]["key"] == "hold" and any("same source" in w for w in a["warnings"]))
    a = TargetReview(fixture(include_elsewhere=True), SETTINGS, {}).evaluate_path(pick, {"receive"})
    check("hours already booked elsewhere reduce current capacity",
          a["coverage"] == 0 and a["options"][0]["key"] == "increase")
    b = TargetReview(fixture(planned=False), SETTINGS, {}).evaluate_path(receive, {"pick"})
    check("cuts based on completed volume must pass the workload stress test",
          b["options"][0]["key"] != "decrease" or b["options"][0]["volume_factor"] == 1.10)


# The site's rules (3 Dec): cross-trainees are judged against the home
# team's rate (90% good, 80% the minimum), the plan is context, a change
# inside 10% of the target is noise, and a switch of source is offered only
# between departments on the same side.
def world(shares=None, sizes=None, qualified=None, demand=6000, plan_rate=100, days=24, xt_hours=6):
    """Pack Work, owned by Pack (rate 100). Other departments' cross-trainees
    work it at `shares` of that rate; each has its own work too."""
    shares = shares or {"Pick": 0.6, "Ship": 0.95, "Receive": 0.95}
    sizes = sizes or {"Pack": 4, "Pick": 20, "Ship": 20, "Receive": 20}
    qualified = qualified or {"Pick": 8, "Ship": 6, "Receive": 6}
    own = {"Pack": "Pack Work", "Pick": "Pick Work", "Ship": "Ship Work", "Receive": "Receive Work"}
    roster, hours, pday, work, cal = [], [], [], [], []
    dates = [(TODAY - timedelta(days=i)).isoformat() for i in range(days, 0, -1)]
    for dept, n in sizes.items():
        for i in range(n):
            login = f"zqw_{dept.lower()}{i}"
            roster.append({"employee_login": login, "shift": SH, "shift_pattern": "DTEST"})
            names = {own[dept]} | ({"Pack Work"} if dept != "Pack" and i < qualified.get(dept, 0) else set())
            for name in names:
                hours.append({"employee_login": login, "fclm_mapped": dept, "shift": SH, "shift_pattern": "DTEST",
                              "merged_function": name, "trained_status": "Trained"})
    for day in dates:
        cal.append({"shift_code": "DTEST", "work_date": day, "hours": 10, "shift": SH})
        for dept, n in sizes.items():
            volume = demand if dept == "Pack" else 600 * n
            pday.append({"work_date": day, "shift": SH, "process": own[dept], "department": dept, "units": volume,
                         "hours": volume / 100, "plan_units": volume, "plan_rate": plan_rate if dept == "Pack" else 100})
            for i in range(n):
                login = f"zqw_{dept.lower()}{i}"
                if dept == "Pack":
                    work.append({"work_date": day, "shift": SH, "process": "Pack Work", "employee_login": login,
                                 "hours": 10, "units": 1000})
                else:
                    work.append({"work_date": day, "shift": SH, "process": own[dept], "employee_login": login,
                                 "hours": 4, "units": 400})
                    if i < 2:
                        work.append({"work_date": day, "shift": SH, "process": "Pack Work", "employee_login": login,
                                     "hours": xt_hours, "units": 100 * shares[dept] * xt_hours})
    return Prepared({"roster": roster, "hours": hours, "calendar": cal, "process_day": pday, "associate_day": work},
                    today=TODAY)


def rules():
    S = dict(SETTINGS)
    sides = {"pick": "ob", "ship": "ob", "receive": "ib", "pack": "ib"}

    def path(dept, target, trained, headcount):
        return {"target": target, "trained": trained, "headcount": headcount, "source_keys": [dept],
                "process_key": "pack work", "qualification_key": "pack work", "shift": SH, "sample": False,
                "label": "x"}

    def review(prep):
        r = TargetReview(prep, S, {})
        r.sides = sides
        return r

    e = review(world()).evaluate_path(path("pick", 8, 8, 20), set())
    alts = [a["department"] for a in e["alternatives"]]
    check("a source under 80% of the home team's rate is graded below the minimum",
          e["source_share"] == 0.6 and e["source_grade"] == "below")
    check("and a faster source on the same side is offered first, with its cost",
          e["options"][0]["key"] == "switch" and e["options"][0]["source"] == "Ship"
          and "95% of the home team's rate" in e["options"][0]["reason"]
          and e["summary"][1] == e["options"][0]["reason"])
    check("never one on the other side, however fast", "Receive" not in alts and "Ship" in alts)
    e = review(world(demand=10000)).evaluate_path(path("pick", 8, 8, 20), set())
    check("where this source cannot cover the work at any size, a source that can is named even at a higher cost",
          e["need"] is None and any(a["department"] == "Ship" and a["recommended"] for a in e["alternatives"]))
    big = world(demand=20000, sizes={"Pack": 4, "Pick": 20, "Ship": 60, "Receive": 20},
                qualified={"Pick": 8, "Ship": 40, "Receive": 6})
    need = review(big).evaluate_path(path("ship", 30, 40, 60), set())["need"]
    e = review(big).evaluate_path(path("ship", need - 1, 40, 60), set())
    check("a target one short of what the replay needs is kept: inside 10% is noise",
          e["options"][0]["key"] == "keep" and e["summary"][0] == f"Keep the target at {need - 1}.")
    e = review(big).evaluate_path(path("ship", need - 10, 40, 60), set())
    check("a real shortfall is raised, and says nobody needs training when enough are qualified",
          e["options"][0]["key"] == "increase" and e["options"][0]["new_trainees"] == 0
          and "nobody needs training" in e["options"][0]["reason"] and "nobody needs training" in " ".join(e["summary"]))
    e = review(world(plan_rate=300)).evaluate_path(path("ship", 6, 6, 20), set())
    check("a stale plan does not hold or raise a path the home team's rate says is covered",
          e["options"][0]["key"] in ("keep", "decrease") and any("of plan; the plan is context" in x for x in e["summary"]))
    text = " ".join(e["summary"])
    check("the summary is in plain words: no raw ratios or hit counts",
          "hits" not in text and "coverage 1.0" not in text and e["summary"][0].endswith("."))


def routes():
    prep = fixture()
    definitions = [{"id": 20, "pct": {SH: .2}}, {"id": 21, "pct": {SH: 2 / 3}}]
    paths = [
        {"id": 20, "kind": "standard", "group": "ib", "label": "PICK to PACK", "process": "Pack Work",
         "shift": SH, "target": 1, "trained": 1, "headcount": 5, "source_departments": ["Pick"]},
        {"id": 21, "kind": "standard", "group": "ob", "label": "RECEIVE to PACK", "process": "Pack Work",
         "shift": SH, "target": 4, "trained": 3, "headcount": 6, "source_departments": ["Receive"]},
        {"id": "internal_21", "kind": "internal", "direction": "Inbound", "label": "Internal Pick", "process": "Pick Work",
         "shift": SH, "target": 3, "trained": 5, "headcount": 5, "source_departments": ["Pick"]},
    ]
    calls = []

    def exchange(body):
        payload = json.loads(body["messages"][0]["content"])
        calls.append(payload)
        key = payload["recommended_option"] if len(calls) != 2 else "invented_target"
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps({
            "option": key, "advice": "The smaller target covers the recorded shifts.",
            "assumption": "The other source stays at its current qualified depth."})}]}

    with tempfile.TemporaryDirectory() as temp, patch.object(db, "DB_PATH", os.path.join(temp, "app.db")), \
            patch.object(db, "GLOBAL_DB_PATH", os.path.join(temp, "registry.db")), \
            patch.object(app, "_xt_paths_with_sources", return_value=paths), \
            patch.object(db, "get_xt_standard_defs", return_value=definitions), \
            patch.object(app, "_xt_prepared", return_value=(prep, {})), \
            patch.object(app, "_xt_eval_settings", return_value={**SETTINGS, "window_weeks": 8, "shift_hours": 10,
                                                                "process_aliases": {}}):
        client = app.app.test_client()
        with client.session_transaction() as session:
            session["login"], session["role"] = "admin", "admin"
        bedrock.set_transport(exchange)
        result = client.get(URL + "&xt_path=21&xt_shift=early", follow_redirects=True)
        page = result.get_data(as_text=True)
        check("primary model page contains approved and internal paths with complete case detail",
              result.status_code == 200 and "PICK to PACK" in page and "RECEIVE to PACK" in page
              and "Lower target to 1" in page and "Internal Pick" in page and "Internal cross-training standards" in page
              and "Planned volume &amp; scenarios" not in page and "Assumptions and limits" in page)
        check("the hours-first argument leads the selected path, veterans first, with the hires past the share",
              "Hours: veterans first" in page and "Lean target: 1 cross-trainee" in page and "to hire in Pack" in page)
        check("each cell and the panel carry the vet / cross-trainee share of the qualified pool",
              "Vet 40% · CT 60%" in page and "Qualified: Vet 40% · CT 60% (2 / 3)" in page)
        check("the selected route renders the consultation control using its exact standard ID",
              'name="xt_path" value="21"' in page and "Get LDOC’s recommendation" in page)
        req = {"scenario": "general", "xt_path": "21", "xt_shift": SH, "sample": "0",
               "weeks": "8", "question": "Can the source pool be smaller?"}
        response = client.post(CONSULT, json=req)
        pick = response.get_json()
        check("Claude chooses a server-checked option for the exact path and shift",
              response.status_code == 200 and pick["choice"]["target"] == 1 and calls[0]["trained"] == 3
              and calls[0]["configured_target"] == 4 and calls[0]["source_departments"] == ["Receive"])
        check("LDOC is given the hours argument with the evidence",
              calls[0]["evidence"]["hours"]["recommended"] == 1 and calls[0]["evidence"]["hours"]["ct_max_share"] == 0.25)
        check("consultation only receives aggregate evidence", "synthetic_target" not in json.dumps(calls))
        req["question"] = "Try another number"
        check("consultation rejects invented options", client.post(CONSULT, json=req).get_json()["status"] == "unchecked")
        direct = client.post(CONSULT, json=dict(req, xt_path="internal_21"))
        check("internal paths have their own consultation even when numeric IDs overlap",
              direct.status_code == 200 and calls[-1]["kind"] == "internal" and calls[-1]["configured_target"] == 3)
        check("unknown paths cannot be consulted", client.post(CONSULT, json=dict(req, xt_path="internal_99")).status_code == 404)
        check("consultation requires access", app.app.test_client().post(CONSULT, json=req).status_code == 401)
        bedrock.set_transport(None)


def sm_history():
    def volume(day, process, units, hours, plan_units, plan_rate):
        return {"work_date": day, "shift": SH, "process": process, "units": units, "hours": hours,
                "department": "Pack Singles", "plan_units": plan_units, "plan_rate": plan_rate}

    first, second = "2026-11-25", "2026-11-26"
    data = {"process_day": [volume(first, "SP - SM1", 140, 2, 160, 80), volume(first, "SM2", 200, 2, 200, 100),
                            volume(first, "SM MIX", 100, 1, 120, 120), volume(second, "Pack Singles", 550, 5, 550, 110),
                            volume(second, "SM1", 200, 2, 200, 100)],
            "associate_day": [dict(volume(first, job, 100, 1, None, None), employee_login="one")
                              for job in ("SP - SM1", "SP - SM2", "SM MIX")]}
    merged = roll_up_sm_history(data)
    totals = {r["work_date"]: r for r in merged["process_day"]}
    check("SM combines all three jobs' units and hours and weights planned UPH by planned hours",
          totals[first]["units"] == 440 and totals[first]["hours"] == 5 and totals[first]["plan_rate"] == 96)
    check("SM prefers the imported process total when the same shift has job detail",
          totals[second]["units"] == 550 and totals[second]["hours"] == 5)
    check("SM combines work by associate and shift without duplicating people",
          len(merged["associate_day"]) == 1 and merged["associate_day"][0]["units"] == 300)


def standards_parity():
    with tempfile.TemporaryDirectory() as temp, patch.object(db, "DB_PATH", os.path.join(temp, "app.db")), \
            patch.object(db, "GLOBAL_DB_PATH", os.path.join(temp, "registry.db")):
        db.init_global_db()
        db.init_db()
        conn = db.get_db()
        conn.execute("UPDATE xt_standards SET target='SM MIX' WHERE scenario=? AND label=?", ("general", "STOW/IB → SM"))
        entries = [("one", "SP - SM1", "RSP", SH, "Trained"), ("one", "SM MIX", "RSP", SH, "Trained"),
                   ("two", "SP - SM2", "Receive", SH, "Trained"), ("three", "SM MIX", "Receive", SH, "Trained"),
                   ("four", "SM1", "Pack Singles", SH, "Trained"), ("five", "SM2", "RSP", SH, "Untrained"),
                   ("two", "SM2", "Receive", "late", "Trained"), ("six", "Pax", "Receive", SH, "Trained")]
        for entry in entries:
            conn.execute("INSERT INTO xt_hours (employee_login, merged_function, fclm_mapped, shift, trained_status) "
                         "VALUES (?, ?, ?, ?, ?)", entry)
        conn.commit()
        conn.close()
        check("SM associates trained on multiple jobs appear once in the Standards drilldown",
              {r["employee_login"] for r in db.get_xt_trained_employees("stowib_sm", shift=SH)} == {"one", "two", "three"})
        client = app.app.test_client()
        with client.session_transaction() as session:
            session["login"], session["role"] = "admin", "admin"

        def standard_cells(html):
            return {(unescape(label), shift): (int(trained), int(target))
                    for label, cards in re.findall(r'data-path-label="([^"]+)"[^>]*>(.*?)</article>', html, re.S)
                    for shift, trained, target in re.findall(r'data-shift-label="(\w+)" data-actual="(\d+)" data-target="(\d+)"', cards)}

        def model_cells(html):
            return {(unescape(label), shift): (int(trained), int(target))
                    for label, shift, trained, target in re.findall(
                        r'aria-label="([^"\n]+), (Early|Late|Night) Shift, (\d+) trained, target (\d+), [^"]+"', html)}

        root = "/ld-management/cross-training"
        for scenario in ("general", "q1"):
            client.get(URL + f"&sample=1&scenario={scenario}", follow_redirects=True)
            standards = client.get(root + f"?tab=standards&scenario={scenario}", follow_redirects=True).get_data(as_text=True)
            result = client.get(URL + f"&scenario={scenario}", follow_redirects=True)
            html = result.get_data(as_text=True)
            cells = model_cells(html)
            check(f"{scenario} matches every live Standards cell after visiting Sample data",
                  result.status_code == 200 and len(cells) >= 57 and cells == standard_cells(standards))
            check(f"{scenario} uses internal fixed targets and SM qualification counts in the matrix",
                  cells["Pax", "Early"] == (1, 25) and cells["STOW/IB → SM", "Early"][0] == 3
                  and cells["STOW/IB → SM", "Late"][0] == 1 and "SM1, SM2, SM MIX" in html)


if __name__ == "__main__":
    engine()
    rules()
    routes()
    sm_history()
    # Built on a throwaway SQLite database (DB_PATH patched to a temporary
    # file). On Postgres that patch redirects nothing, and the section would
    # write its rows into the real default site's schema.
    if db.USE_POSTGRES:
        print("  SKIP  Standards parity runs on a temporary SQLite database only")
    else:
        standards_parity()
    print("ALL STANDARD TARGET CHECKS PASSED")
