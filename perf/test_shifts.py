"""Shift configuration: fixed working times that vary by day, and codes
whose days off rotate through a cycle.

The console used to read the first letter of a shift code and nothing
else. Everything that depends on "how many hours is this person
available" — every capacity and target figure — was dividing by one
number for the whole site, so these checks are mostly about the maths
coming out right on the days that are not a Tuesday.
"""
import os, sys
from datetime import date, timedelta
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db, application

fails = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  " + detail) if detail and not cond else ""))
    if not cond:
        fails.append(name)


def client(login="admin", role="admin"):
    application.application.config["TESTING"] = True
    c = application.application.test_client()
    with c.session_transaction() as s:
        s["login"], s["role"], s["auth_source"], s["site"] = login, role, "manual", "SCN2"
    return c


def wipe():
    # Codes reference the sets and rotations, so they go first.
    conn = db.get_db()
    for table in ("shift_codes", "shift_rotation_days", "shift_rotations",
                  "shift_time_days", "shift_time_sets"):
        conn.execute("DELETE FROM " + table)
    conn.commit()
    conn.close()


def fresh():
    db.end_request_scope()
    db.begin_request_scope()


db.set_current_site("SCN2")
db.init_db()
wipe()
fresh()

print("1. A day's paid hours")
check("an ordinary early", db.shift_day_hours("06:00", "16:30", 30) == 10.0,
      str(db.shift_day_hours("06:00", "16:30", 30)))
check("a shorter Friday", db.shift_day_hours("06:00", "14:30", 30) == 8.0)
check("a Saturday with no break", db.shift_day_hours("06:00", "12:00", 0) == 6.0)
# An end before the start is tomorrow morning, not a mistake — get this
# wrong and every night code reads as a negative day.
check("a night shift crosses midnight", db.shift_day_hours("22:00", "06:30", 30) == 8.0,
      str(db.shift_day_hours("22:00", "06:30", 30)))
check("exactly midnight to midnight is a full day",
      db.shift_day_hours("00:00", "00:00", 0) == 24.0, str(db.shift_day_hours("00:00", "00:00", 0)))
check("a missing time is no hours", db.shift_day_hours("", "16:30", 0) == 0.0)
check("and a break longer than the shift does not go negative",
      db.shift_day_hours("06:00", "08:00", 600) == 0.0)

print("\n2. Working times vary by day")
early = db.save_shift_time_set(None, "Early A", "early", [
    {"weekday": 0, "start_time": "06:00", "end_time": "16:30", "unpaid_break_minutes": 30},
    {"weekday": 1, "start_time": "06:00", "end_time": "16:30", "unpaid_break_minutes": 30},
    {"weekday": 2, "start_time": "06:00", "end_time": "16:30", "unpaid_break_minutes": 30},
    {"weekday": 3, "start_time": "06:00", "end_time": "16:30", "unpaid_break_minutes": 30},
    {"weekday": 4, "start_time": "06:00", "end_time": "14:30", "unpaid_break_minutes": 30},
    {"weekday": 5, "start_time": "06:00", "end_time": "12:00", "unpaid_break_minutes": 0},
    {"weekday": 6, "start_time": "", "end_time": ""},
], note="Mon-Thu long, short Friday, short Saturday", updated_by="admin")
fresh()
sets = db.get_shift_time_sets()
check("the set is stored", len(sets) == 1, str(len(sets)))
stored = sets[0]
check("with six days that have times", stored["days_with_times"] == 6, str(stored["days_with_times"]))
check("Monday is ten hours", stored["hours_by_weekday"][0] == 10.0)
check("Friday is eight", stored["hours_by_weekday"][4] == 8.0)
check("Saturday is six", stored["hours_by_weekday"][5] == 6.0)
check("and Sunday is not worked", stored["hours_by_weekday"][6] == 0.0)
check("the typical day is the average of the days worked",
      stored["typical_hours"] == round((10 * 4 + 8 + 6) / 6, 2), str(stored["typical_hours"]))

night = db.save_shift_time_set(None, "Night A", "night", [
    {"weekday": i, "start_time": "22:00", "end_time": "06:30", "unpaid_break_minutes": 30}
    for i in range(5)], updated_by="admin")
fresh()
check("a night set stores eight-hour days",
      next(s for s in db.get_shift_time_sets() if s["id"] == night)["hours_by_weekday"][0] == 8.0)

print("\n3. Days off rotate")
# Six days, then four, then five: a five-day average reached by
# rotating, which is the thing a single "days per week" number cannot
# describe.
rotation = db.save_shift_rotation(None, "6-4-5", 3, {
    0: [True, True, True, True, True, True, False],
    1: [True, True, False, True, False, False, False],
    2: [True, True, True, True, True, False, False],
}, anchor_monday="2026-11-02", updated_by="admin")
fresh()
stored = db.get_shift_rotations()[0]
check("the cycle is three weeks", len(stored["weeks"]) == 3)
check("six days in the first", stored["weeks"][0]["days"] == 6)
check("three in the second", stored["weeks"][1]["days"] == 3)
check("five in the third", stored["weeks"][2]["days"] == 5)
check("averaging across the cycle", stored["average_days"] == round(14 / 3, 2),
      str(stored["average_days"]))
check("and it names the days off",
      stored["weeks"][1]["off"] == ["Wed", "Fri", "Sat", "Sun"], str(stored["weeks"][1]["off"]))
check("an anchor that is not a Monday is moved back to one",
      db.get_shift_rotations()[0]["anchor_monday"] == "2026-11-02")

print("\n4. A code is times plus rotation, on a real calendar")
db.save_shift_code("D05A5CBY", shift="early", time_set_id=early, rotation_id=rotation,
                   updated_by="admin")
fresh()
codes = db.get_shift_codes()
code = codes[0]
check("the code resolves its times", (code["time_set"] or {}).get("name") == "Early A")
check("and its rotation", (code["rotation"] or {}).get("name") == "6-4-5")
check("it is configured", code["configured"])
check("average hours a week come from both",
      code["average_hours"] == round((10 * 4 + 8 + 6 + 10 + 10 + 10 + 10 * 4 + 8) / 3, 2),
      str(code["average_hours"]))

anchor = date(2026, 11, 2)
week0 = [db.shift_code_day("D05A5CBY", anchor + timedelta(days=d), codes=codes) for d in range(7)]
check("the first cycle week works six days",
      sum(1 for d in week0 if d["working"]) == 6, str(sum(1 for d in week0 if d["working"])))
check("Saturday of it is six hours", week0[5]["hours"] == 6.0, str(week0[5]["hours"]))
check("and Sunday is off, with a reason",
      not week0[6]["working"] and week0[6]["reason"] in ("rostered off", "no times for this weekday"),
      str(week0[6]))
week1 = [db.shift_code_day("D05A5CBY", anchor + timedelta(days=7 + d), codes=codes) for d in range(7)]
check("the second works three", sum(1 for d in week1 if d["working"]) == 3)
check("and says the day off is rostered, not untimed",
      week1[2]["reason"] == "rostered off", str(week1[2]))
check("the cycle repeats after three weeks",
      db.shift_code_day("D05A5CBY", anchor + timedelta(weeks=3), codes=codes)["cycle_week"] == 0)
check("and week two of the cycle is reported as week two",
      db.shift_code_day("D05A5CBY", anchor + timedelta(weeks=1), codes=codes)["cycle_week"] == 1)

span = db.shift_code_hours_between("D05A5CBY", anchor, anchor + timedelta(days=20), codes=codes)
check("hours across a whole cycle add up",
      span["days"] == 14 and span["hours"] == round(54 + 30 + 48, 2), str(span))
check("and nothing in it was assumed", not span["assumed"])

print("\n5. An unconfigured code is assumed, and says so")
unknown = db.shift_code_day("N99XXXXX", date(2026, 11, 23), codes=codes)
check("it still answers", unknown["working"] is True)
check("at the fallback length", unknown["hours"] == db.SHIFT_FALLBACK_HOURS)
check("but is not claimed as configured", unknown["configured"] is False)
check("and says why", unknown["reason"] == "code not configured", str(unknown["reason"]))
check("a weekend is still off under the fallback",
      not db.shift_code_day("N99XXXXX", date(2026, 11, 29), codes=codes)["working"])
assumed = db.shift_code_hours_between("N99XXXXX", date(2026, 11, 23), date(2026, 11, 29), codes=codes)
check("a span built on the fallback is flagged", assumed["assumed"] is True, str(assumed))

print("\n6. A retired code works no days")
db.save_shift_code("D05A5CBY", shift="early", time_set_id=early, rotation_id=rotation,
                   active=False, updated_by="admin")
fresh()
retired = db.shift_code_day("D05A5CBY", anchor, codes=db.get_shift_codes())
check("it is off", not retired["working"] and retired["reason"] == "code retired", str(retired))
db.save_shift_code("D05A5CBY", shift="early", time_set_id=early, rotation_id=rotation,
                   active=True, updated_by="admin")
fresh()

print("\n7. Coverage, so a page can say how much of its answer is a guess")
# Coverage compares the codes the roster actually carries against the
# ones configured, so the code it is asked about has to be one the data
# holds — configured here rather than assumed, because which codes a
# site's roster carries differs from database to database.
seen = db.seen_shift_codes()          # {code: people on it}
check("the roster carries at least one code", len(seen) >= 1, str(seen)[:120])
check("and says how many people are on each", all(n >= 0 for n in seen.values()))
if seen:
    busiest = max(seen, key=lambda code: seen[code])
    db.save_shift_code(busiest, shift="early", time_set_id=early, rotation_id=rotation,
                       active=True, updated_by="admin")
    fresh()
coverage = db.shift_coverage()
check("the codes in the data are counted", coverage["codes_seen"] >= 1, str(coverage))
check("configured ones are known apart", coverage["codes_configured"] >= 1, str(coverage))
check("and so are the people behind them",
      coverage["people_covered"] >= 1 if coverage["people"] else True, str(coverage))
check("and the share of people is reported",
      coverage["pct"] is not None and 0 <= coverage["pct"] <= 100, str(coverage["pct"]))
check("with the unmapped codes named", isinstance(coverage["codes_unconfigured"], list))

print("\n8. The capacity maths uses the real length of the day")
# The point of all of the above: a Saturday's hours divided by a
# Tuesday's length overstates the people it took.
fresh()
codes = db.get_shift_codes()
monday = application._xt_shift_day_hours("early", date(2026, 11, 2), codes=codes)
friday = application._xt_shift_day_hours("early", date(2026, 11, 6), codes=codes)
saturday = application._xt_shift_day_hours("early", date(2026, 11, 7), codes=codes)
check("Monday is ten", monday["hours"] == 10.0 and monday["configured"], str(monday))
check("Friday is eight", friday["hours"] == 8.0, str(friday))
check("Saturday is six", saturday["hours"] == 6.0, str(saturday))
late = application._xt_shift_day_hours("late", date(2026, 11, 2), codes=codes)
check("a shift with no configured code falls back",
      late["hours"] == db.SHIFT_FALLBACK_HOURS and not late["configured"], str(late))
# Two sets on one shift: the length used is the one most of the shift is
# on, never the average of two lengths, which is a day nobody works.
other = db.save_shift_time_set(None, "Early B", "early", [
    {"weekday": i, "start_time": "06:00", "end_time": "12:30", "unpaid_break_minutes": 30}
    for i in range(6)], updated_by="admin")
db.save_shift_code("D05A5CBZ", shift="early", time_set_id=other, updated_by="admin")
db.save_shift_code("D05A5CCA", shift="early", time_set_id=other, updated_by="admin")
fresh()
mixed = application._xt_shift_day_hours("early", date(2026, 11, 2), codes=db.get_shift_codes())
check("the commonest length wins over the average",
      mixed["hours"] == 6.0, f"{mixed} (two codes on 6h, one on 10h)")

print("\n9. The settings page")
c = client()
page = c.get("/ld-management/settings?tab=shifts", follow_redirects=True)
check("it renders", page.status_code == 200, str(page.status_code))
body = page.get_data(as_text=True)
for probe in ("Working times", "Rotations", "Shift codes", "Early A", "6-4-5"):
    check(f"it shows {probe}", probe in body)
check("and previews what the configuration produces", "The next 4 weeks" in body)

print("\n10. Saving through the page")
before = len(db.get_shift_time_sets())
c.post("/ld-management/settings/shifts/times", data={
    "name": "Late A", "shift": "late",
    "start_0": "14:00", "end_0": "23:30", "break_0": "30",
    "start_1": "14:00", "end_1": "23:30", "break_1": "30",
})
fresh()
late_set = next((s for s in db.get_shift_time_sets() if s["name"] == "Late A"), None)
check("a working-time set can be added from the form", late_set is not None)
if late_set:
    check("with the hours it was given", late_set["hours_by_weekday"][0] == 9.0,
          str(late_set["hours_by_weekday"][0]))
    check("and only the days that had times", late_set["days_with_times"] == 2,
          str(late_set["days_with_times"]))
c.post("/ld-management/settings/shifts/rotation", data={
    "name": "Four on", "cycle_weeks": "2", "anchor_monday": "2026-11-04",
    "day": ["0:0", "0:1", "0:2", "0:3", "1:1", "1:2", "1:3", "1:4"],
})
fresh()
four = next((r for r in db.get_shift_rotations() if r["name"] == "Four on"), None)
check("a rotation can be added from the form", four is not None)
if four:
    check("with four days in each week",
          [w["days"] for w in four["weeks"]] == [4, 4], str([w["days"] for w in four["weeks"]]))
    check("and the anchor pulled back to its Monday",
          four["anchor_monday"] == "2026-11-02", str(four["anchor_monday"]))

seen = sorted(db.seen_shift_codes())
if seen:
    c.post("/ld-management/settings/shifts/codes", data={
        "code": seen[:1], "time_set_id": [str(late_set["id"] if late_set else "")],
        "rotation_id": [str(four["id"] if four else "")], "active": seen[:1],
    })
    fresh()
    mapped = next((x for x in db.get_shift_codes() if x["code"] == seen[0]), None)
    check("a code can be mapped from the table", mapped and mapped["configured"], str(mapped))

print("\n11. Who may configure shifts")
viewer = client("am000000", "am")
check("an area manager cannot open the tab",
      "Working times" not in viewer.get("/ld-management/settings?tab=shifts",
                                        follow_redirects=True).get_data(as_text=True))
for route in ("times", "rotation", "codes"):
    check(f"nor post to {route}",
          viewer.post(f"/ld-management/settings/shifts/{route}",
                      data={"name": "x"}).status_code in (302, 403))

wipe()
fresh()

print("\n12. Codes the SSPOT calendar schedules need no setting up")
# SSPOT schedules cohorts — the code plus a side, -IB, -OB, -IC — and the
# roster carries the base code. Nothing read the calendar here, so a site
# with a full SSPOT export showed every code unconfigured (1 Dec). An
# invented code on a scratch site: four whole weeks alternating six days
# and four, the OB side alone on the last Sunday.
import csv, io
db.init_global_db()
if not db.get_site("ZQ84"):
    db.create_site("ZQ84", "Shift scratch", "EU", "test")
db.set_current_site("ZQ84")
db.init_db()
conn = db.get_db()
for table in ("shift_calendar", "shift_codes", "shift_rotation_days", "shift_rotations",
              "shift_time_days", "shift_time_sets"):
    conn.execute("DELETE FROM " + table)
conn.commit()
conn.close()
fresh()
START = date(2026, 3, 2)                                   # a Monday
out = io.StringIO()
w = csv.writer(out)
w.writerow(["Calendar Day", "FC", "Cohort", "Shift Pattern", "Main Process", "Shift Start Date", "Start Time", "End Time"])
for week in range(4):
    for wd in (range(6) if week % 2 == 0 else range(4)):
        day = START + timedelta(days=7 * week + wd)
        start, end = ("10:45", "18:00") if wd == 5 else ("06:00", "14:45")
        w.writerow([f"{day} 00:00:00", "ZQ84", "D99TESTA-IB", "Day", "INBOUND", "2025-01-01 00:00:00",
                    f"{day} {start}:00", f"{day} {end}:00"])
EXTRA = START + timedelta(days=27)                         # the last Sunday, so four whole weeks
w.writerow([f"{EXTRA} 00:00:00", "ZQ84", "D99TESTA-OB", "Day", "OUTBOUND", "2025-01-01 00:00:00",
            f"{EXTRA} 06:00:00", f"{EXTRA} 14:45:00"])
loaded = db.ingest_shift_calendar_csv(out.getvalue().encode(), "sspot_invented.csv")
check("the invented calendar loads", loaded["loaded"] == 21, str(loaded))
fresh()
codes = db.get_shift_codes()
entry = next((c for c in codes if c["code"] == "D99TESTA"), None)
check("the base code is configured from SSPOT, with no -IB or -OB on it",
      entry and entry["source"] == "sspot" and entry["configured"] and not any("-" in c["code"] for c in codes),
      str(entry and entry.get("source")))
day = lambda week, wd: START + timedelta(days=7 * week + wd)
check("a scheduled weekday works the calendar's hours", db.shift_code_day("D99TESTA", day(0, 0), codes=codes)
      == {"working": True, "hours": 8.75, "configured": True, "shift": "early", "source": "sspot", "reason": None},
      str(db.shift_code_day("D99TESTA", day(0, 0), codes=codes)))
check("and a Saturday its own, shorter day", db.shift_code_day("D99TESTA", day(0, 5), codes=codes)["hours"] == 7.25)
check("a day with no row is off, in the four-day week as in the six",
      not db.shift_code_day("D99TESTA", day(1, 4), codes=codes)["working"]
      and db.shift_code_day("D99TESTA", day(1, 4), codes=codes)["reason"] == "rostered off")
check("a day only one side works counts, as the replay counts it",
      db.shift_code_day("D99TESTA", EXTRA, codes=codes)["working"])
check("the code averages the five days a week it really works", entry and entry["average_days"] == 5.25
      and entry["average_hours"] == round((4 * 8.75 * 4 + 2 * 8.75 + 2 * 7.25 + 8.75) / 4, 2),
      str(entry and (entry["average_days"], entry["average_hours"])))
typical = entry["rotation"]["weeks"][0]["worked"] if entry else []
check("past the calendar it keeps that many days, on the weekdays it works most",
      typical == [True, True, True, True, True, False, False], str(typical))
after = day(5, 0)
state = db.shift_code_day("D99TESTA", after, codes=codes)
check("and says so on every date it reaches", state["working"] and state["source"] == "sspot_typical"
      and "beyond the SSPOT calendar" in state["reason"], str(state))
check("a code SSPOT does not know is still unconfigured, and costed as an assumption",
      not db.shift_code_day("N00NOPE", day(0, 0), codes=codes)["configured"])
span = db.shift_code_hours_between("D99TESTA", day(0, 0), day(3, 6), codes=codes)
check("hours over the calendar are the calendar's", span["days"] == 21 and not span["assumed"], str(span))
real_seen = db.seen_shift_codes
db.seen_shift_codes = lambda: {"D99TESTA": 12, "N00NOPE": 3}
# SSPOT schedules operations only; RME, IT and HR run codes of their own.
# N00NOPE is a maintenance code: the roster says so.
conn = db.get_db()
for i in range(3):
    conn.execute("INSERT INTO employee_roster (employee_login, shift_pattern, job_title, status) VALUES (?,?,?,?) "
                 "ON CONFLICT (employee_login) DO UPDATE SET shift_pattern = excluded.shift_pattern, "
                 "job_title = excluded.job_title, status = excluded.status",
                 (f"zqrme{i}", "N00NOPE", "Service Technician II", "Active"))
conn.commit()
conn.close()
try:
    fresh()
    cover = db.shift_coverage()
    check("coverage counts it, and says where its times came from",
          cover["codes_configured"] == 1 and cover["codes_from_sspot"] == 1 and cover["people_covered"] == 12
          and cover["sspot_first"] == START.isoformat(), str(cover))
    check("a code SSPOT does not schedule is another function's, not a gap",
          cover["other_codes"] == ["N00NOPE"] and cover["other_people"] == 3 and not cover["codes_unconfigured"]
          and cover["codes_seen"] == 1 and cover["pct"] == 100.0, str(cover))
    check("and the roster says whose", cover["other_titles"] == [("Service Technician II", 3)], str(cover["other_titles"]))
    c = client()
    with c.session_transaction() as sess:
        sess["site"] = "ZQ84"
    html = c.get("/ld-management/settings?tab=shifts", follow_redirects=True).get_data(as_text=True)
    check("the page says the times come from SSPOT", "from the SSPOT calendar" in html and "— from SSPOT —" in html)
    check("and its preview shows the code", "From SSPOT" in html)
    check("a file with no break columns says its hours still include breaks", "no break columns" in html)
    check("the maintenance code is listed as not in SSPOT, with its role, and not flagged",
          "Not in SSPOT" in html and "Service Technician II" in html and "Not mapped:" not in html)
    db.save_shift_time_set(None, "RME nights", "night",
                           [{"weekday": wd, "start_time": "21:00", "end_time": "06:30", "unpaid_break_minutes": 30}
                            for wd in range(4)])
    rme = [t for t in db.get_shift_time_sets() if t["name"] == "RME nights"][0]["id"]
    db.save_shift_code("N00NOPE", time_set_id=rme)
    fresh()
    cover = db.shift_coverage()
    check("set by hand, it is counted like any configured code",
          not cover["other_codes"] and cover["codes_configured"] == 2 and cover["people_covered"] == 15, str(cover))
    set_id = db.save_shift_time_set(None, "Hand set", "early",
                                    [{"weekday": wd, "start_time": "06:00", "end_time": "16:30",
                                      "unpaid_break_minutes": 30} for wd in range(4)])
    db.save_shift_code("D99TESTA", time_set_id=set_id)
    fresh()
    mine = next(c for c in db.get_shift_codes() if c["code"] == "D99TESTA")
    check("working times set by hand replace SSPOT for that code",
          mine["source"] == "manual" and db.shift_code_day("D99TESTA", day(0, 0))["hours"] == 10.0
          and not db.shift_code_day("D99TESTA", day(0, 5))["working"])
    db.save_shift_code("D99TESTA", time_set_id=None)
    fresh()
    check("and cleared, SSPOT takes it back", next(c for c in db.get_shift_codes()
                                                  if c["code"] == "D99TESTA")["source"] == "sspot")
finally:
    db.seen_shift_codes = real_seen
    conn = db.get_db()
    for table in ("shift_calendar", "shift_codes", "shift_time_days", "shift_time_sets"):
        conn.execute("DELETE FROM " + table)
    conn.execute("DELETE FROM employee_roster WHERE employee_login LIKE ?", ("zqrme%",))
    conn.commit()
    conn.close()
    db.set_current_site("SCN2")
    fresh()

print("\n13. SSPOT break times come off the paid hours")
# The exports seen so far carry only start and end. SSPOT can add break
# times; they are read by shape, since layouts differ: a start and an end
# per break, or a length. A paid break stays in the hours.
db.set_current_site("ZQ84")
fresh()
DAY0 = date(2026, 3, 2)
layouts = {
    "start and end": (["Break 1 Start", "Break 1 End", "Paid Break Minutes"],
                      lambda d: [f"{d} 10:00:00", f"{d} 10:30:00", "15"]),
    "a length": (["Unpaid Break Duration", "Paid Break Duration"], lambda d: ["00:30", "00:15"]),
}
for name, (columns, values) in layouts.items():
    conn = db.get_db()
    conn.execute("DELETE FROM shift_calendar")
    conn.commit()
    conn.close()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Calendar Day", "FC", "Cohort", "Shift Pattern", "Main Process", "Shift Start Date",
                "Start Time", "End Time"] + columns)
    for offset in range(14):
        d = DAY0 + timedelta(days=offset)
        if d.weekday() < 5:
            w.writerow([f"{d} 00:00:00", "ZQ84", "D99BREAK-IB", "Day", "INBOUND", "2025-01-01 00:00:00",
                        f"{d} 06:00:00", f"{d} 16:30:00"] + values(d))
    loaded = db.ingest_shift_calendar_csv(out.getvalue().encode(), "sspot_breaks.csv")
    fresh()
    state = db.shift_code_day("D99BREAK", DAY0)
    entry = next(c for c in db.get_shift_codes() if c["code"] == "D99BREAK")
    check(f"breaks as {name}: a 10.5-hour shift with 30 unpaid minutes pays 10, the paid 15 stays in",
          loaded["with_breaks"] == 10 and state["hours"] == 10.0, str((loaded, state)))
    check(f"breaks as {name}: the times read back carry the break",
          entry["time_set"]["days"][0]["unpaid_break_minutes"] == 30 and entry["sspot"]["breaks"],
          str(entry["time_set"]["days"][0]))
conn = db.get_db()
gross = conn.execute("SELECT gross_hours, break_minutes FROM shift_calendar LIMIT 1").fetchone()
conn.close()
check("the gross span is kept beside the paid hours", gross["gross_hours"] == 10.5 and gross["break_minutes"] == 30,
      str(dict(gross)))
real_seen = db.seen_shift_codes
db.seen_shift_codes = lambda: {"D99BREAK": 4}
try:
    fresh()
    c = client()
    with c.session_transaction() as sess:
        sess["site"] = "ZQ84"
    html = c.get("/ld-management/settings?tab=shifts", follow_redirects=True).get_data(as_text=True)
    check("the page says the hours are less unpaid breaks", "less its unpaid breaks" in html)
finally:
    db.seen_shift_codes = real_seen
    conn = db.get_db()
    conn.execute("DELETE FROM shift_calendar")
    conn.commit()
    conn.close()
    db.set_current_site("SCN2")
    fresh()
print("\n" + "=" * 62)
print("ALL SHIFT CHECKS PASSED" if not fails else f"{len(fails)} FAILURE(S): {fails}")
sys.exit(1 if fails else 0)
