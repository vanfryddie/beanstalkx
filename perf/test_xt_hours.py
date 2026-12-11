"""Hours first: veterans, then cross-trainees up to a share, then hires
(11 Dec). And the vet / cross-trainee share of the qualified pool shown
on the Standards cards and the Cross Learning Model.

Every world here is invented: logins are synthetic_hours_*."""
import os
import sys
import tempfile
from datetime import date, timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db
import ops_plan
import xt_planning
from xt_planning import Prepared

TODAY = date(2026, 9, 1)          # a Tuesday, outside every season
SH = "early"
fails = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  " + str(detail)) if detail and not cond else ""))
    if not cond:
        fails.append(name)


def world(vets=2, vet_hours=10, xt_hours=5, plan_factor=1.6, pick_people=5, pick_hours=2,
          days=24, plan=None, lend_rules=None, receive=False):
    """Pack owns Pack Work; Pick (and optionally Receive) lend to it. Every
    shift is ten hours and everyone is rostered every day, so a veteran's
    available hours are ten a day."""
    depts = {"Pack": ("Pack Work", vets), "Pick": ("Pick Work", pick_people)}
    if receive:
        depts["Receive"] = ("Receive Work", pick_people)
    roster, hours, process_day, work, calendar = [], [], [], [], []
    dates = [(TODAY - timedelta(days=i)).isoformat() for i in range(days, 0, -1)]
    for dept, (process, count) in depts.items():
        for i in range(count):
            login = f"synthetic_hours_{dept.lower()}{i}"
            roster.append({"employee_login": login, "shift": SH, "shift_pattern": "DHRS"})
            for name in {process} | ({"Pack Work"} if i == 0 else set()):
                hours.append({"employee_login": login, "fclm_mapped": dept, "shift": SH, "shift_pattern": "DHRS",
                              "merged_function": name, "trained_status": "Trained"})
    for day in dates:
        calendar.append({"shift_code": "DHRS", "work_date": day, "hours": 10, "shift": SH})
        pack_units = 0
        for i in range(vets):
            work.append({"work_date": day, "shift": SH, "process": "Pack Work",
                         "employee_login": f"synthetic_hours_pack{i}", "hours": vet_hours, "units": 100 * vet_hours})
            pack_units += 100 * vet_hours
        if xt_hours:
            work.append({"work_date": day, "shift": SH, "process": "Pack Work",
                         "employee_login": "synthetic_hours_pick0", "hours": xt_hours, "units": 100 * xt_hours})
            pack_units += 100 * xt_hours
        process_day.append({"work_date": day, "shift": SH, "process": "Pack Work", "department": "Pack",
                            "units": pack_units, "plan_units": pack_units * plan_factor, "plan_rate": 100})
        for dept, (process, count) in depts.items():
            if dept == "Pack":
                continue
            for i in range(count):
                work.append({"work_date": day, "shift": SH, "process": process,
                             "employee_login": f"synthetic_hours_{dept.lower()}{i}", "hours": pick_hours,
                             "units": 100 * pick_hours})
            process_day.append({"work_date": day, "shift": SH, "process": process, "department": dept,
                                "units": 100 * pick_hours * count, "plan_units": 100 * pick_hours * count,
                                "plan_rate": 100})
    return Prepared({"roster": roster, "hours": hours, "calendar": calendar, "process_day": process_day,
                     "associate_day": work, "plan": plan, "lend_rules": lend_rules or []}, today=TODAY)


def cover(prep, sources=("Pick",), target=4, **settings):
    return xt_planning.hours_cover(prep, "Pack Work", SH, list(sources), target, settings)


def plan_for(window_assign, ahead_assign, window=True):
    """A weekly plan for Pack Work's side: so much a day on the window's
    dates (or, with window=False, only on this plan week's), and so much
    a day for the ten weeks after."""
    key = ops_plan.path_key("Pack Work")
    week = TODAY - timedelta(days=TODAY.weekday() + 1)
    days = {}
    for i in range(-56, 70):
        d = TODAY + timedelta(days=i)
        if d < TODAY and window:
            days[d.isoformat()] = {"assign": window_assign}
        elif week <= d < week + timedelta(days=7) and not window:
            days[d.isoformat()] = {"assign": window_assign}
        elif d >= TODAY:
            days[d.isoformat()] = {"assign": ahead_assign}
    return {"days": {"OB": days}, "sides": {key: "OB"}, "paths": {}, "rates": {}, "actual_rates": {}, "weeks": []}


print("\n1. Veterans first")
h = cover(world(vets=3, vet_hours=6, xt_hours=5, plan_factor=1.0))
check("veterans with hours to spare leave no gap: no cross-trainees for volume",
      h["past"]["gap_hours"] == 0 and h["recommended"] == 0 and h["key"] == "decrease", h and h["past"])
check("cross-trainee hours booked while veterans had hours unused are counted as avoidable",
      h["avoidable_xt_hours"] == 5 * 24, h["avoidable_xt_hours"])
check("and the evidence says no cross-training is needed for volume",
      any("no cross-training is needed" in line for line in xt_planning.hours_lines(h)))
check("the veteran share of hours is what was worked", h["vet_hour_share"] == round(18 / 23, 3), h["vet_hour_share"])

print("\n2. The gap: cross-trainees up to the share, hires past it")
prep = world()                                   # 25 h booked, plan 1.6x done: need 40, veterans 20, gap 20
h = cover(prep)
check("the gap is the need past the veterans' available hours",
      h["past"]["gap_hours"] == 20 * 24, h["past"])
check("cross-trainees cover up to a quarter of the work, the rest is hires",
      h["past"]["ct_hours"] == 10 * 24 and h["past"]["hire_hours"] == 10 * 24, h["past"])
check("sized as people on a busy shift: 10 h is one cross-trainee, 10 h one hire",
      h["recommended"] == 1 and h["hire"] == 1, (h["recommended"], h["hire"]))
check("a target of 4 is lowered to that lean figure", h["key"] == "decrease")
wide = cover(prep, ct_max_share=0.6)
check("a wider share moves the gap from hires to cross-trainees",
      wide["past"]["ct_hours"] == 20 * 24 and wide["past"]["hire_hours"] == 0 and wide["recommended"] == 2 and not wide["hire"],
      wide["past"])
check("within 10% of the target (at least one) the target is kept", cover(prep, target=2)["key"] == "keep" and cover(prep, target=3)["key"] == "decrease")

print("\n3. What the sources can spare")
busy = world(pick_hours=10)                      # Pick's people are fully on their own work
h = cover(busy)
check("sources with nothing spare cover nothing: the gap is all hires",
      h["past"]["ct_hours"] == 0 and h["recommended"] == 0 and h["past"]["capacity_short"], h["past"])
check("and the evidence says the sources are short", any("less than the cover" in l for l in xt_planning.hours_lines(h)))
blocked = world(lend_rules=[{"department": "Pick", "shift": None, "weekdays": list(range(7))}])
check("a lending rule leaves the department nothing to lend", cover(blocked)["source_spare_mean"] == 0)

print("\n4. Several standards into one process share one gap")
prep = world(receive=True)
split = xt_planning.shared_cover(prep, "Pack Work", SH, [("a", ["Pick"], 3), ("b", ["Receive"], 4)], {})
whole = cover(prep, sources=("Pick", "Receive"), target=7)
check("the parts add up to the cover sized once on all the sources",
      split["a"]["recommended"] + split["b"]["recommended"] == whole["recommended"], (split["a"]["recommended"], split["b"]["recommended"], whole["recommended"]))
check("each part says it is shared", split["a"]["shared_by"] == 2 and any("2 standards feed" in l for l in xt_planning.hours_lines(split["a"])))
check("a home standard is left out", xt_planning.shared_cover(prep, "Pack Work", SH, [("h", ["Pack"], 5)], {}) == {})

print("\n5. The weekly plan's next ten weeks")
flat = cover(world(plan=plan_for(1000, 1000)))
check("a plan running at the window's volume gives the window's answer",
      flat["ahead"] and flat["ahead"]["ct_people"] == flat["past"]["ct_people"] and flat["basis"] == "plan",
      flat["ahead"])
up = cover(world(plan=plan_for(1000, 2000)))
check("a plan doubling the volume needs more cross-trainees and more hires",
      up["ahead"]["factor"] == 2 and up["recommended"] > flat["recommended"] and up["hire"] > flat["hire"],
      (up["ahead"], flat["ahead"]))
check("the plan's figure leads, and history is shown beside it",
      up["basis"] == "plan" and up["past"]["ct_people"] == flat["past"]["ct_people"])
check("the evidence names the plan's days and volume", any("weekly plan's next" in l and "200%" in l for l in xt_planning.hours_lines(up)))
week = cover(world(plan=plan_for(1000, 1500, window=False)))
check("with no plan for the window, the multiple is against this week's plan",
      week["ahead"] and week["ahead"]["basis"] == "this week" and week["ahead"]["factor"] > 1, week["ahead"])
check("no plan uploaded: history only", cover(world())["ahead"] is None and cover(world())["basis"] == "history")

print("\n6. The season rules on the workspace")
import application
peak = [{"name": "Peak", "start": "08-20", "end": "09-30", "protect": True}]
later = [{"name": "Peak", "start": "10-01", "end": "10-30", "protect": True}]


def lead(seasons, trained):
    prep = world()
    p = {"process_key": "pack work", "shift": SH, "source_keys": ["pick"], "qualification_key": "pack work",
         "target": 4, "trained": trained, "path_id": "1"}
    hc = xt_planning.shared_cover(prep, "Pack Work", SH, [("1", ["pick"], 4)], {})["1"]
    evidence = {"options": [{"key": "keep", "target": 4}], "warnings": [], "summary": ["rate"]}
    settings = {"seasons": seasons, "protect_weeks": 8, "train_hours": {}, "default_train_hours": 40}
    application._xt_hours_first(prep, settings, p, evidence, "pack", hc)
    return evidence["options"][0], evidence


o, e = lead([], 3)
check("out of season the lean figure leads: lower 4 to 1", o["key"] == "decrease" and o["target"] == 1 and o["basis"] == "hours", o)
check("the summary is the hours argument, the rate review kept beside it",
      e["summary"][0].startswith("Veterans worked") and e["rate_summary"] == ["rate"] and len(e["summary"]) == 4, e["summary"])
o, _e = lead(peak, 2)
check("inside a protected season a decrease untrains nobody: no lower than the 2 trained now",
      o["key"] == "decrease" and o["target"] == 2, o)
o, _e = lead(peak, 4)
check("and with everyone trained the target is kept", o["key"] == "keep" and o["target"] == 4, o)
o, _e = lead(later, 3)
check("in the weeks before a protected season the pool is held", o["key"] == "hold" and o["target"] == 4, o)

print("\n7. Vet / CT share of the qualified pool")
with tempfile.TemporaryDirectory() as temp, patch.object(db, "DB_PATH", os.path.join(temp, "app.db")), \
        patch.object(db, "GLOBAL_DB_PATH", os.path.join(temp, "registry.db")):
    db.init_db()
    conn = db.get_db()
    people = [("synthetic_hours_pack0", "Pack", "Pack Work"), ("synthetic_hours_pack1", "Pack", "Pack Work"),
              ("synthetic_hours_pack2", "Pack", "Pack Work"), ("synthetic_hours_pick0", "Pick", "Pack Work"),
              ("synthetic_hours_pick1", "Pick", "Pick Work")]
    for login, dept, process in people:
        conn.execute("INSERT INTO xt_hours (employee_login, full_name, fclm_mapped, shift, merged_function, "
                     "trained_status, proficiency_status, last_date_on_process) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (login, login, dept, SH, process, "Trained", "Proficient", TODAY.isoformat()))
    conn.commit()
    check("the cross-trainee share defaults to a quarter", application._xt_eval_settings()["ct_max_share"] == 0.25)
    changed, problems = application._xt_apply_eval_settings({"ct_max_share": "30"}, "admin")
    check("Configuration saves it as a percentage and the evaluation reads it as a share",
          not problems and application._xt_eval_settings()["ct_max_share"] == 0.3, (changed, problems))
    _c, problems = application._xt_apply_eval_settings({"ct_max_share": "130"}, "admin")
    check("and refuses a share over 100%", problems and application._xt_eval_settings()["ct_max_share"] == 0.3, problems)
    homes = db.xt_process_home_departments()
    home = db._xt_home_for(homes, "Pack Work")
    counts = db._xt_shift_counts(conn, ["Pick"], "Pack Work", SH, 30, pct=0.5, home=home)
    conn.close()
    check("the home department is found for the process", home == "Pack", home)
    check("veterans are the home team's qualified, cross-trainees the sources'",
          counts["vet_qualified"] == 3 and counts["ct_qualified"] == 1 and counts["vet_share"] == 0.75, counts)
    from flask import Flask, render_template_string
    flask_app = Flask("t", template_folder=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates"))
    with flask_app.app_context():
        page = render_template_string('{% from "_xt_cards_macro.html" import xt_cards %}{{ xt_cards(rows) }}',
                                      xt_drop_days=30, rows=[{"key": "k", "label": "Pick to Pack", "pct_label": "50%",
                                                              "shifts": {s: dict(counts) for s in ("early", "late", "night")}}])
    check("each card carries the small Vet / CT figure in its corner", "Vet 75% · CT 25%" in page)
    no_home = dict(counts, vet_share=None)
    with flask_app.app_context():
        page = render_template_string('{% from "_xt_cards_macro.html" import xt_cards %}{{ xt_cards(rows) }}',
                                      xt_drop_days=30, rows=[{"key": "k", "label": "x", "pct_label": "1",
                                                              "shifts": {s: no_home for s in ("early", "late", "night")}}])
    check("no home department, no figure", "Vet " not in page)

if fails:
    print(f"FAIL: {len(fails)} check(s) failed")
    sys.exit(1)
print("PASS: hours first")
