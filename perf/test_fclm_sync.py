"""The FCLM daily sync: reading Function Rollup, Process Path Rollup and
the Employee Roster in a manager's browser, and storing them as the
associate day, process day and roster the cross-training pages read.

Three layers, each tested where it runs:

1. The readers, in Chromium, against fixtures cut from the real SCN2
   reports of 27 Nov 2026: their exact header markup, invented people.
2. The server's attribution, on a registered scratch site: employee id
   to login, person to shift, FCLM function to process, line item to
   planned rate — and what it refuses.
3. The whole loop, in a browser: the real userscript, served by a live
   console, reading FCLM (the fixtures, behind a stubbed
   GM_xmlhttpRequest) and posting what it read.
"""
import json, os, re, sys, threading, time
from datetime import date, timedelta
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import application, db, xt_planning
from werkzeug.datastructures import MultiDict
from browser import chromium_path
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
fails = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  " + str(detail)) if detail and not cond else ""))
    if not cond:
        fails.append(name)


def fixture(name):
    return open(os.path.join(ROOT, "perf/fixtures", name), encoding="utf-8").read()


SCRIPT = open(os.path.join(ROOT, "static/floor_provider.user.js"), encoding="utf-8").read()
ROLLUP, PPR, ROSTER = fixture("fclm_function_rollup_day.html"), fixture("fclm_ppr_day.html"), fixture("fclm_employee_roster.html")
OLD_ROLLUP = fixture("function_rollup_pick.html")


def harness(*names):
    """The reader's pure functions lifted out of its IIFE, with every
    top-level constant, as test_floor.py does."""
    out = [m.group(0).strip() for m in re.finditer(r"(?m)^    var [A-Z][A-Z0-9_]* = .*$", SCRIPT)]
    for fn in names:
        m = re.search(r"(?ms)^    function " + fn + r"\(.*?\n    \}\n", SCRIPT)
        if not m:
            check(f"the reader still defines {fn}", False)
        else:
            out.append(m.group(0).replace("    function", "function"))
    return "\n".join(out)


def expected_rollup():
    """What the rollup fixture says, read independently of the reader:
    per row, the paid-hours Total cell and the last units Total cell."""
    rows = []
    for table in re.findall(r'<table id="function-(\d+)".*?</table>', ROLLUP, flags=re.S):
        pass
    for m in re.finditer(r'<table id="function-(\d+)"[^>]*>\s*<caption>\s*([^\[]+?)\s*\[', ROLLUP):
        start = m.end()
        body = ROLLUP[ROLLUP.index("<tbody>", start):ROLLUP.index("</tbody>", start)]
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", body, flags=re.S):
            eid = re.search(r"employeeId=(\d+)", tr).group(1)
            totals = re.findall(r'size-total highlighted">([^<]*)<', tr)
            rows.append({"employee_id": eid, "function": m.group(2).strip(),
                         "hours": float(totals[0]), "units": float(totals[1])})
    return rows


print("1. The readers, against the real reports' shape")
with sync_playwright() as p:
    b = p.chromium.launch(executable_path=chromium_path(), args=["--no-sandbox"])
    pg = b.new_context().new_page()
    pg.goto("about:blank")
    pg.add_script_tag(content=harness("headerIndex", "gridIndex", "unitsKey", "functionNameFor", "parseRollup",
                                      "cleanStation", "numberAt", "ownText", "pprNumber", "parsePPR",
                                      "parseRosterPage", "pprDayUrl", "rosterPageUrl", "pad", "fclmDate", "rollupUrl",
                                      "activePaths", "reportSpan", "rollupWeekUrl", "rollupDayUrl"))
    rollup = pg.evaluate("(h) => parseRollup(h, {key: 'each_stp', label: 'Each StP'})", ROLLUP)
    old = pg.evaluate("(h) => parseRollup(h, {key: 'pick', label: 'Pick'})", OLD_ROLLUP)
    ppr = pg.evaluate("(h) => parsePPR(h)", PPR)
    roster = pg.evaluate("(h) => parseRosterPage(h)", ROSTER)
    urls = pg.evaluate("""() => ({ppr: pprDayUrl('SCN2', '2026-11-26'), roster: rosterPageUrl('SCN2'),
        rollup: rollupUrl('SCN2', '1003016', new Date('2026-11-26T06:00'), new Date('2026-11-27T06:00'))})""")
    gate = pg.evaluate("""() => activePaths([
        {key: 'dock', process_id: '1003010'}, {key: 'idle', process_id: '1003063'},
        {key: 'unknown', process_id: '1999999'}, {key: 'padded', process_id: '01003010'}],
        [{process_ids: ['1003010', '1003063'], hours: 0}, {process_ids: ['1003010'], hours: 7.5},
         {process_ids: ['1003063'], hours: 0}])""")
    spans = pg.evaluate("""(h) => [reportSpan(h), reportSpan(h.replace('| Day 2026/11/27', '| Week 2026/11/22')),
                                   reportSpan('<html>no header</html>')]""", ROLLUP)
    week_url = pg.evaluate("() => rollupWeekUrl('SCN2', '1003016', '2026-08-09')")
    day_url = pg.evaluate("() => rollupDayUrl('SCN2', '1003016', '2026-10-20')")
    b.close()

want = expected_rollup()
check("every person in the three-row-header rollup is read", len(rollup) == len(want) == 6, (len(rollup), len(want)))
check("with the function's id, which the stream map is keyed on",
      {r.get("function_id") for r in rollup if r["function_name"] == "Stow Each Nike"} == {"4300034958"},
      {(r["function_name"], r.get("function_id")) for r in rollup})
by_key = {(r["employee_id"], r["function_name"]): r for r in rollup}
check("each person's paid hours are the Total column (the old reader found none)",
      all(abs((by_key.get((w["employee_id"], w["function"])) or {}).get("paid_hours", -1) - w["hours"]) < 1e-6 for w in want),
      [(r["employee_id"], r["paid_hours"]) for r in rollup])
check("and units are the units under the Total size band",
      all(abs((by_key.get((w["employee_id"], w["function"])) or {}).get("units", -1) - w["units"]) < 1e-6 for w in want))
check("function names come from each table's caption, not its filter buttons",
      {r["function_name"] for r in rollup} == {"Stow Each Nike", "Stow Each Nike Light"})
check("the unit type is named", {r["unit_type"] for r in rollup} == {"EACH"}, {r["unit_type"] for r in rollup})
check("the summary table and the tfoot totals are not people",
      not [r for r in rollup if not r["employee_id"].startswith("9000")])
check("the older two-row report still reads the same", len(old) == 6 and all(r["paid_hours"] for r in old)
      and {r["function_name"] for r in old} == {"MultiLowDensityPick", "RF Pick"})

check("every PPR line item is read", len(ppr) == 18, len(ppr))
first, second = ppr[0], ppr[1]
check("with its main and core process from the spanning header cells",
      first["main_process"] == "Inbound" and first["core_process"] == "Receive" and first["name"] == "Receive Dock",
      (first["main_process"], first["core_process"], first["name"]))
check("which carry down to the rows beneath them", second["core_process"] == "Receive"
      and second["name"] == "Each Receive - Small")
check("its stable id", second["id"] == "ppr.detail.inbound.receive.eachReceive.small", second["id"])
check("the process paths behind it, from its popup", "1003010" in first["process_ids"] and
      all(x.isdigit() for x in first["process_ids"]), first["process_ids"])
check("and its figures from the 'original' value, thousands separators removed",
      all(isinstance(i["volume"], (int, float)) for i in ppr) and any(i["volume"] > 1000 for i in ppr))
check("hours, rate, planned rate and hours at plan are numbers",
      all(i[k] is None or isinstance(i[k], (int, float)) for i in ppr for k in ("hours", "rate", "plan_rate", "plan_hours")))
check("the last row starts a new core process", ppr[-1]["core_process"] != "Receive")

check("every roster row is read", len(roster) == 6, len(roster))
check("by header, not class: the shift pattern is not the Exempt flag the page also marks shiftPattern",
      {r["shift_pattern"] for r in roster} == {"D58F83YA", "L58F8R80", "N57F6SEO"}, {r["shift_pattern"] for r in roster})
check("with login, id, start date and management area", roster[0]["user_id"] == "zqanna"
      and roster[0]["employee_id"] == "900000001" and roster[0]["start_date"] == "2026/01/27"
      and roster[0]["management_area_id"] == "18")
check("a process path the PPR shows no hours on is skipped, not read", gate["skipped"] == ["idle"], gate)
check("one with hours is read, and so is one the PPR does not mention",
      [p["key"] for p in gate["read"]] == ["dock", "unknown", "padded"], gate["read"])
check("a report's own header says what span it covers",
      spans[0] == {"span": "day", "start": "2026-11-27"} and spans[1] == {"span": "week", "start": "2026-11-22"}
      and spans[2] is None, spans)
check("a week is asked for as a week", "spanType=Week" in week_url and "startDateWeek=2026%2F08%2F09" in week_url)
check("an old day is asked for as FCLM's day, not an intraday window",
      "spanType=Day" in day_url and "startDateDay=2026%2F10%2F20" in day_url and "Intraday" not in day_url
      and "processId=1003016" in day_url, day_url)
check("the PPR is asked for one whole day", "spanType=Day" in urls["ppr"] and "startDateDay=2026%2F11%2F26" in urls["ppr"])
check("the roster asks for every column the sync reads",
      all(c.replace(" ", "+") in urls["roster"] for c in ("Shift+Pattern", "User+ID", "Employee+ID")))
check("a day's rollup runs from 06:00 to 06:00 the next morning",
      "startDateIntraday=2026%2F11%2F26&startHourIntraday=6" in urls["rollup"]
      and "endDateIntraday=2026%2F11%2F27&endHourIntraday=6" in urls["rollup"], urls["rollup"])

print("\n2. The server's attribution, on a scratch site")
SITE = "ZQ89"
db.init_global_db()
if not db.get_site(SITE):
    db.create_site(SITE, "FCLM sync scratch", "EU", "test")
db.set_current_site(SITE)
db.init_db()


def wipe(keep_map_off=None):
    conn = db.get_db()
    for table in ("employee_roster", "associate_day", "associate_week", "process_volume", "fclm_sync_log",
                  "xt_hours", "shift_calendar", "fclm_streams", "fclm_stream_rows", "fclm_ppr_raw"):
        conn.execute(f"DELETE FROM {table}")
    conn.execute("DELETE FROM app_settings WHERE key IN (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 ("fclm_sync_settings", "fclm_ppr_map", "xt_function_process_map", "fclm_week_state",
                  "fclm_area_departments", "fclm_intraday_horizon", "fclm_streams_seeded", "fclm_sql_names",
                  "fclm_rename_log"))
    conn.commit()
    conn.close()
    if MAP_OFF:
        db.set_app_setting("fclm_streams_seeded", "1", "test")
        db.set_app_setting("fclm_sql_names", "test", "test")


MAP_OFF = True
wipe()
# Sections 2 to 3d test attribution by function name against a hand-built
# vocabulary, so they run with no stream map: marked seeded and adopted,
# the map stays empty. Sections 3e and 3f test the map itself.
db.set_app_setting("fclm_streams_seeded", "1", "test")
db.set_app_setting("fclm_sql_names", "test", "test")
# Hours on Function: who belongs where, and the process vocabulary.
conn = db.get_db()
for login, dept, fn in (("zqanna", "Pack Singles", "Stow Each Nike"), ("zqbert", "RSP", "Stow Each Nike"),
                        ("zqcara", "RSP", "Stow Each Nike"), ("zqcara", "RSP", "Stow Each Nike Light"),
                        ("zqdan", "RSP", "Stow Each Nike Light"), ("zqeve", "RSP", "Stow Each Nike Light")):
    conn.execute("INSERT INTO xt_hours (fc, fclm_mapped, employee_id, employee_login, merged_function, trained_status, "
                 "shift_pattern, shift) VALUES (?,?,?,?,?,?,?,?)", ("ZQ89", dept, None, login, fn, "Trained", None, None))
conn.commit()
conn.close()

r = db.record_fclm_roster(roster, taken_by="test")
check("the roster read from FCLM is stored", r["status"] == "complete" and r["loaded"] == 6, r)
people = db.fclm_people()
check("employee ids resolve to logins and shifts", people.get("900000001") == ("zqanna", "early")
      and people.get("900000002") == ("zqbert", "late"), people.get("900000002"))
r = db.record_fclm_roster(roster[:1], taken_by="test")
conn = db.get_db()
n = conn.execute("SELECT COUNT(*) AS n FROM employee_roster").fetchone()["n"]
conn.close()
check("a small roster replaces a small one (under the 50-person floor the guard does not apply)",
      r["status"] == "complete" and n == 1)
db.record_fclm_roster(roster, taken_by="test")
conn = db.get_db()
for i in range(60):
    conn.execute("INSERT INTO employee_roster (employee_login, employee_id, shift_pattern, shift) VALUES (?,?,?,?)",
                 (f"zqfill{i}", f"9100{i:05d}", "D58F83YA", "early"))
conn.commit()
conn.close()
r = db.record_fclm_roster(roster, taken_by="test")
conn = db.get_db()
n = conn.execute("SELECT COUNT(*) AS n FROM employee_roster").fetchone()["n"]
logged = dict(conn.execute("SELECT * FROM fclm_sync_log WHERE kind = 'roster'").fetchone())
conn.close()
check("a roster under half the size of the one on record is refused, not loaded as 'most people left'",
      r["status"] == "refused" and n == 66 and logged["status"] == "refused", (r, n))
db.record_fclm_roster(roster, taken_by="test")          # still refused; put the small roster back by hand
conn = db.get_db()
conn.execute("DELETE FROM employee_roster WHERE employee_login LIKE ?", ("zqfill%",))
conn.commit()
conn.close()

DAY = (date.today() - timedelta(days=1)).isoformat()
rows = [{"employee_id": r["employee_id"], "process_key": "each_stp", "process_id": "1003016",
         "function_name": r["function_name"], "paid_hours": r["paid_hours"], "units": r["units"]} for r in rollup]
rows.append({"employee_id": "999999999", "process_key": "each_stp", "process_id": "1003016",
             "function_name": "Stow Each Nike", "paid_hours": 5, "units": 500})       # nobody we know
rows.append({"employee_id": "900000006", "process_key": "each_stp", "process_id": "1003016",
             "function_name": "Mystery Function", "paid_hours": 2, "units": 10})      # zqfinn: on the roster
ppr_items = [dict(i, process_ids=list(i["process_ids"]) + (["1003016"] if i["name"] == "Each Receive - Total" else []))
             for i in ppr]
result = db.record_fclm_day(DAY, rows, ppr_items, [], taken_by="test")
conn = db.get_db()
assoc = [dict(x) for x in conn.execute("SELECT * FROM associate_day WHERE work_date = ?", (DAY,)).fetchall()]
pvol = [dict(x) for x in conn.execute("SELECT * FROM process_volume WHERE work_date = ?", (DAY,)).fetchall()]
conn.close()
check("the day is stored complete", result["status"] == "complete", result)
check("every known person's work is an associate-day row under their login",
      {a["employee_login"] for a in assoc} == {"zqanna", "zqbert", "zqcara", "zqdan", "zqeve", "zqfinn"},
      {a["employee_login"] for a in assoc})
check("an FCLM id nobody can name is counted and left out, not guessed", result["unresolved_ids"] == 1)
check("each person sits on their own shift, from their shift pattern",
      {(a["employee_login"], a["shift"]) for a in assoc} >= {("zqanna", "early"), ("zqbert", "late"), ("zqcara", "night")})
check("FCLM function names land on the Hours on Function processes",
      {a["process"] for a in assoc} >= {"Stow Each Nike", "Stow Each Nike Light"})
check("an FCLM function with no process is kept under its own name and reported",
      any(a["process"] == "Mystery Function" for a in assoc)
      and any(x.startswith("Mystery Function") for x in result["unmapped_functions"]), result["unmapped_functions"])
cara = sum(a["hours"] for a in assoc if a["employee_login"] == "zqcara")
want_cara = sum(w["hours"] for w in want if w["employee_id"] == "900000003")
check("hours are carried exactly", abs(cara - want_cara) < 0.02, (cara, want_cara))
sen_early = next((v for v in pvol if v["process"] == "Stow Each Nike" and v["shift"] == "early"), None)
check("the process day is the associate day summed per process and shift",
      sen_early and abs(sen_early["hours"] - sum(a["hours"] for a in assoc if a["process"] == "Stow Each Nike"
                                                 and a["shift"] == "early")) < 0.02, sen_early)
check("with its owning department from Hours on Function",
      sen_early and sen_early["department"] == "RSP", sen_early and sen_early["department"])
each_total = next(i for i in ppr_items if i["name"] == "Each Receive - Total")
check("and its planned rate from the most specific PPR line item that its process path feeds",
      sen_early and abs(sen_early["plan_rate"] - round(each_total["volume"] / each_total["plan_hours"], 2)) < 0.01,
      (sen_early and sen_early["plan_rate"], each_total["volume"], each_total["plan_hours"]))
rate, line = db.fclm_plan_rate(["1003010"], ppr_items)
check("of several matching lines a '- Total' wins, then the narrowest", line and line.endswith("Total"), line)
db.set_app_setting("fclm_ppr_map", json.dumps({"Receive Dock": "Stow Each Nike"}), "test")
db.record_fclm_day(DAY, rows, ppr_items, [], taken_by="test")
conn = db.get_db()
manual = conn.execute("SELECT plan_rate FROM process_volume WHERE work_date = ? AND process = ? AND shift = 'early'",
                      (DAY, "Stow Each Nike")).fetchone()["plan_rate"]
conn.close()
check("a manual line-item mapping overrides the automatic one", abs(manual - round(first["volume"] / first["plan_hours"], 2)) < 0.01
      if first["plan_hours"] else manual == first["plan_rate"], manual)
conn = db.get_db()
n = conn.execute("SELECT COUNT(*) AS n FROM associate_day WHERE work_date = ?", (DAY,)).fetchone()["n"]
conn.close()
check("reading a day again replaces it rather than doubling it", n == len(assoc), (n, len(assoc)))
# Read again over a whole day, with one path failing this time: the
# path's rows from the whole read stay, so the day stays whole. It once
# shrank — a complete day of two processes became one.
again = db.record_fclm_day(DAY, [r for r in rows if r.get("process_key") != "each_stp"], ppr_items, ["each_stp"],
                           taken_by="test")
conn = db.get_db()
after = {x["process"] for x in conn.execute("SELECT DISTINCT process FROM associate_day WHERE work_date = ?",
                                            (DAY,)).fetchall()}
conn.close()
check("a read of a whole day where one path fails keeps that path's rows, and the day stays whole",
      again["status"] == "complete" and again.get("kept_from_earlier_read") in (["each_stp"], "all")
      and {"Stow Each Nike", "Stow Each Nike Light"} <= after, (again["status"], after))
# The read above came back with nothing at all, so it never reached the
# partial-read path. This one reads another path and fails Each StP: the
# new path's rows replace only that path, and Each StP's rows from the
# whole read stay. A review found the first version of this test passing
# with every partial read wiping the day.
other = {"employee_id": "900000006", "process_key": "pack_single", "process_id": "1002993",
         "function_name": "Pack Single", "paid_hours": 3, "units": 120}
conn = db.get_db()
stp_before = conn.execute("SELECT COUNT(*) AS n FROM fclm_stream_rows WHERE span = 'day' AND period = ? "
                          "AND process_id = ?", (DAY, "1003016")).fetchone()["n"]
conn.close()
mixed = db.record_fclm_day(DAY, [other], ppr_items, ["each_stp"], taken_by="test")
conn = db.get_db()
after = {x["process"] for x in conn.execute("SELECT DISTINCT process FROM associate_day WHERE work_date = ?",
                                            (DAY,)).fetchall()}
stp_rows = conn.execute("SELECT COUNT(*) AS n FROM fclm_stream_rows WHERE span = 'day' AND period = ? "
                        "AND process_id = ?", (DAY, "1003016")).fetchone()["n"]
conn.close()
check("a read where one path fails and another comes back replaces only the path it read",
      stp_rows == stp_before > 0 and {"Stow Each Nike", "Stow Each Nike Light"} <= after
      and mixed["status"] == "complete", (mixed["status"], stp_rows, stp_before, after))
db.record_fclm_day(DAY, rows, ppr_items, [], taken_by="test")      # back to the day the later checks expect
FRESH =(date.today() - timedelta(days=5)).isoformat()
partial = db.record_fclm_day(FRESH, rows, ppr_items, ["pack_single"], taken_by="test")
check("a first read with a failed process is stored but marked partial", partial["status"] == "partial")
check("and is due again", FRESH in [d["date"] for d in db.fclm_due_days()])
db.record_fclm_day(FRESH, rows, ppr_items, [], taken_by="test")
check("once complete it is not due", FRESH not in [d["date"] for d in db.fclm_due_days()])
due = db.fclm_due_days()
check("the newest missing days come first, a few per run",
      len(due) == db.get_fclm_sync_settings()["days_per_run"] and due[0]["date"] > due[1]["date"], len(due))
conn = db.get_db()
d2 = (date.today() - timedelta(days=2)).isoformat()
for code, start in (("D58F83YA", "05:00"), ("DXX1", "05:00"), ("DXX2", "06:00")):
    conn.execute("INSERT INTO shift_calendar (cohort, work_date, shift_code, side, shift, pattern, start_at, end_at, hours) "
                 "VALUES (?,?,?,?,?,?,?,?,?)", (code + "-OB", d2, code, "OB", "early", "Day", f"{d2} {start}:00", None, 8.75))
conn.execute("INSERT INTO shift_calendar (cohort, work_date, shift_code, side, shift, pattern, start_at, end_at, hours) "
             "VALUES (?,?,?,?,?,?,?,?,?)", ("DCEN-OB", d2, "DCEN", "OB", "early", "Central", f"{d2} 10:45:00", None, 8.75))
conn.commit()
conn.close()
window = next(d for d in db.fclm_due_days() if d["date"] == d2)
check("a day starts when most of that day's early codes start (Central left out)",
      window["window_start"] == f"{d2}T05:00", window)
check("and runs 24 hours", window["window_end"].startswith((date.fromisoformat(d2) + timedelta(days=1)).isoformat() + "T05:00"))
check("without a calendar it falls back to the setting", db.fclm_day_start("2001-01-01") == "05:00" or
      db.fclm_day_start("2001-01-01") == "06:00")

prep = xt_planning.Prepared(db.load_planning_data(), window_weeks=4)
mix = xt_planning.labour_mix(prep, DAY, DAY)
row = next((r for r in mix["detail"] if r["process"] == "Stow Each Nike" and r["shift"] == "early"), None)
conn = db.get_db()
early = [dict(x) for x in conn.execute("SELECT employee_login, hours FROM associate_day WHERE work_date = ? AND "
                                        "process = ? AND shift = 'early'", (DAY, "Stow Each Nike")).fetchall()]
conn.close()
rsp = sum(x["hours"] for x in early if x["employee_login"] in ("zqbert", "zqcara", "zqdan", "zqeve"))
check("what the sync stored feeds the labour mix: RSP's own people as veterans, Pack Singles' as cross-trainees",
      row and abs(row["vet"]["hours"] - round(rsp, 1)) < 0.11
      and abs(row["xt"]["hours"] - round(sum(x["hours"] for x in early) - rsp, 1)) < 0.11
      and row["xt"]["pct"] is not None, row and (row["vet"], row["xt"], early))

print("\n3. The routes")


def wait_reapply(limit=60):
    """Re-attributing stored history runs in the background after a map
    or group save; wait for it as the page would, then read the result."""
    t0 = time.time()
    while time.time() - t0 < limit:
        state = db.reapply_state()
        if state.get("state") in ("done", "failed"):
            return state
        time.sleep(0.2)
    return db.reapply_state()


def client(role="admin", login="admin", site=SITE):
    application.application.config["TESTING"] = True
    c = application.application.test_client()
    with c.session_transaction() as s:
        s["login"], s["role"], s["auth_source"], s["site"] = login, role, "manual", site
    return c


c = client()
plan = c.get("/fclm/sync/plan").get_json()
check("the plan names the site, its processes and the days due", plan["allowed"] and plan["warehouse_id"] == SITE
      and plan["processes"] and plan["days"], plan.get("allowed"))
check("a role that may not post floor data is told there is nothing to do",
      client(role="viewer", login="someone").get("/fclm/sync/plan").get_json()["allowed"] is False)
check("signed out, nothing at all", application.application.test_client().get("/fclm/sync/plan").status_code == 401)
r = c.post("/fclm/sync/day", json={"date": "2001-01-01", "rows": [], "ppr": []})
check("a day outside the sync window is refused", r.status_code == 400)
r = c.post("/fclm/sync/day", json={"date": date.today().isoformat(), "rows": [], "ppr": []})
check("so is today, which is not over", r.status_code == 400)
r = c.post("/fclm/sync/day", json={"date": DAY, "rows": "nope", "ppr": []})
check("rows that are not a list are refused", r.status_code == 400)
r = c.post("/fclm/sync/day", json={"date": DAY, "rows": [{}] * (application.FCLM_MAX_ROWS + 1), "ppr": []})
check("an oversized post is refused", r.status_code == 413)
r = c.post("/fclm/sync/day", json={"date": DAY, "rows": [dict(x, paid_hours="<script>") for x in rows[:2]] + rows[2:],
                                  "ppr": ppr_items, "failed": []})
check("a posted day is stored, and a non-number is not taken as hours", r.status_code == 200
      and r.get_json()["status"] == "complete")
r = client(role="viewer", login="someone").post("/fclm/sync/day", json={"date": DAY, "rows": [], "ppr": []})
check("someone who may not post floor data cannot post a day", r.status_code == 403)
r = c.post("/fclm/sync/roster", json={"rows": roster})
check("the roster route stores what it is given", r.get_json()["status"] == "complete")
r = c.post("/fclm/sync/settings", data={"enabled": "1", "backfill_days": "500"}, follow_redirects=True)
check("a backfill over 400 days is refused", "between 1 and 400" in r.get_data(as_text=True))
c.post("/fclm/sync/settings", data={"enabled": "1", "backfill_days": "10", "days_per_run": "2", "day_start": "05:30",
                                    "ppr_map": "Receive Dock = Stow Each Nike"})
check("valid settings are kept", db.get_fclm_sync_settings()["backfill_days"] == 10
      and len(db.fclm_due_days()) == 2)
c.post("/fclm/sync/settings", data={"enabled": "", "backfill_days": "10"})
check("switching the sync off quiets the reader", c.get("/fclm/sync/plan").get_json()["allowed"] is False)
c.post("/fclm/sync/settings", data={"enabled": "1", "resync": "1"})
check("'read every day again' makes yesterday due again", DAY in [d["date"] for d in db.fclm_due_days()])
html = c.get("/ld-management/settings?tab=data").get_data(as_text=True)
check("the Data Upload tab shows the sync and where each file comes from",
      "Daily from FCLM" in html and "Sync now" in html and "synced daily" in html
      and "Built from FCLM — no upload" in html and "not FCLM" in html and "Trained status:" in html)
served = c.get("/floor/provider.user.js").get_data(as_text=True)


def matched(script, url):
    """Would the extension inject this script on `url`? Its @match lines,
    as the extension reads them: scheme://host/path, `*` the only wildcard."""
    for pattern in re.findall(r"(?m)^// @match\s+(\S+)", script):
        if re.fullmatch(re.escape(pattern).replace(r"\*", ".*"), url.split("?")[0]):
            return True
    return False


# The bug of 27 Nov: the script matched only /overview* and the
# cross-training pages, so on L&D Settings, where its Sync now button
# is, it never loaded — and the browser test, which injected it by hand,
# could not see that.
for page in ("/ld-management/settings", "/ld-management/cross-training", "/overview", "/scorecards"):
    check(f"the served script is injected on {page}", matched(served, "http://localhost" + page))
check("the served reader knows where to post", "/fclm/sync/plan" in served and "/fclm/sync/day" in served
      and "__LDIS_FCLM" not in served and "1.5.0-" in served)

print("\n3b. Hours on Function, derived from FCLM")
P = db.fclm_proficiency
check("20 hours in 60 days is Proficient, exactly at the line", P(20, 20, 20) == "Proficient")
check("19.9 in 60 but 20 in 90 is Practice", P(19.9, 20, 20) == "Practice")
check("under 20 in 90 but 20 in 180 is Refresh", P(5, 19.9, 20) == "Refresh")
check("under 20 in 180 is Lapsed", P(5, 10, 19.9) == "Lapsed")
check("Proficient, Practice and Refresh are Trained; Lapsed is not",
      [db.fclm_trained(x) for x in ("Proficient", "Practice", "Refresh", "Lapsed")] ==
      ["Trained", "Trained", "Trained", "Not Trained"])

wipe()
db.set_current_site(SITE)
db.record_fclm_roster(roster + [{"user_id": "zqmia", "employee_id": "900000099", "name": "Manager,Mia",
                                 "shift_pattern": "D58F83YA", "management_area_id": "18"}], taken_by="test")
TODAY = date.today()
asof = TODAY - timedelta(days=1)


def worked(login, process, days_ago, hours):
    conn = db.get_db()
    conn.execute("INSERT INTO associate_day (work_date, shift, employee_login, process, units, hours, source) "
                 "VALUES (?,?,?,?,?,?,?) ON CONFLICT (work_date, shift, employee_login, process) DO UPDATE SET "
                 "hours = associate_day.hours + excluded.hours",
                 ((asof - timedelta(days=days_ago)).isoformat(), "early", login, process, 100, hours, "fclm"))
    conn.commit()
    conn.close()


worked("zqanna", "Pack Singles", 3, 12); worked("zqanna", "Pack Singles", 40, 13)       # 25 in 60
worked("zqbert", "Pack Singles", 10, 15); worked("zqbert", "Pack Singles", 70, 10)      # 15 in 60, 25 in 90
worked("zqcara", "Pack Singles", 150, 25)                                                # 25 in 180 only
worked("zqdan", "Pack Singles", 5, 10)                                                   # 10 in 180
worked("zqanna", "Indirect", 2, 40)                                                      # not a function
worked("zqanna", "Pack Singles", 200, 99)                                                # older than 180
worked("zqgone", "Pack Singles", 3, 30)                                                  # not on the roster
db.set_app_setting("fclm_area_departments", json.dumps({"18": "Pack Singles", "3": "RSP", "2": "Receive"}), "test")
rows, report = db.derive_hours_on_function(TODAY)
by = {(r["employee login"], r["Merged Functions"]): r for r in rows}
check("60/90/180-day totals add the right days", by[("zqanna", "Pack Singles")]["Total_Hours_60"] == 25
      and by[("zqanna", "Pack Singles")]["Total_Hours_180"] == 25, by.get(("zqanna", "Pack Singles")))
check("and the statuses follow the formula",
      [by[(l, "Pack Singles")]["Proficiency Status"] for l in ("zqanna", "zqbert", "zqcara", "zqdan")] ==
      ["Proficient", "Practice", "Refresh", "Lapsed"])
check("Lapsed is Not Trained", by[("zqdan", "Pack Singles")]["Trained Status"] == "Not Trained")
check("indirect time is not a function anyone is trained on", ("zqanna", "Indirect") not in by)
check("someone no longer on the roster is not in it", not any(r["employee login"] == "zqgone" for r in rows)
      and report["not_on_roster"] == 1)
check("home department comes from the roster's management area",
      by[("zqanna", "Pack Singles")]["fclm mapped"] == "Pack Singles" and by[("zqbert", "Pack Singles")]["fclm mapped"] == "RSP")
check("the manager's login is found by name", by[("zqanna", "Pack Singles")]["supervisor login"] == "zqmia",
      by[("zqanna", "Pack Singles")]["supervisor login"])
check("an area with no department is reported", report["areas_without_department"] == [], report)

# FCLM is the only source of trained status now: no setting holds it
# back, and it does not wait for 180 days. It used to, and every page
# that reads trained status sat on the last LDMT upload for the whole
# backfill, looking as if the standards never updated.
conn = db.get_db()
conn.execute("DELETE FROM app_settings WHERE key = ?", ("fclm_hours_built_from",))
conn.commit()
conn.close()
r = db.rebuild_hours_from_fclm(taken_by="test", today=TODAY)
conn = db.get_db()
stored = {(x["employee_login"], x["merged_function"]): dict(x) for x in conn.execute("SELECT * FROM xt_hours").fetchall()}
conn.close()
check("trained status is rebuilt from FCLM straight away, short history or not, through the old importer",
      r["status"] == "complete" and len(stored) == len(rows) and r["coverage"] < 177, (r.get("status"), len(stored)))
check("and the pages read it as they read an upload: status, trained, hours, shift",
      stored[("zqbert", "Pack Singles")]["proficiency_status"] == "Practice"
      and stored[("zqbert", "Pack Singles")]["trained_status"] == "Trained"
      and stored[("zqbert", "Pack Singles")]["hours_90"] == 25 and stored[("zqbert", "Pack Singles")]["shift"] == "late")
check("it says where it came from", db.xt_hours_freshness()["from_fclm"])
check("with nothing new from FCLM it is not rebuilt again",
      db.rebuild_hours_from_fclm(taken_by="test", today=TODAY)["status"] == "up to date")
conn = db.get_db()
conn.execute("INSERT INTO fclm_sync_log (sync_date, kind, status, taken_at) VALUES (?,?,?,?)",
             ((TODAY - timedelta(days=1)).isoformat(), "day", "complete", "2999-01-01T00:00:00"))
conn.commit()
conn.close()
worked("zqdan", "Pack Singles", 1, 15)                                                   # now 25 in 60
r = db.rebuild_hours_from_fclm(taken_by="test", today=TODAY)
conn = db.get_db()
dan = conn.execute("SELECT proficiency_status FROM xt_hours WHERE employee_login = ? AND merged_function = ?",
                   ("zqdan", "Pack Singles")).fetchone()
conn.close()
check("a new day from FCLM rebuilds it the same day, and someone's status moves with their hours",
      r["status"] == "complete" and dan["proficiency_status"] == "Proficient", (r.get("status"), dict(dan or {})))
import xt_planning
prep = xt_planning.Prepared(db.load_planning_data(), today=TODAY)
check("the cross-training standards read it: zqdan's FCLM hours make them trained on Pack Singles",
      "zqdan" in prep.trained.get("pack singles", set()), sorted(prep.trained.get("pack singles", set())))
db.add_ambassador_process_definition("Pack Singles", "Pack Singles", "test")
hours = {p["process"]: p for p in db.get_ambassador_process_hours("zqanna", "Pack Singles")}
check("and so does ambassador readiness: last-60-day hours on a tracked process come from FCLM",
      hours.get("Pack Singles") and hours["Pack Singles"]["hours_60"] == 25, hours)
conn = db.get_db()
conn.execute("DELETE FROM ambassador_process_definitions WHERE department = ?", ("Pack Singles",))
conn.commit()
conn.close()
conn = db.get_db()
snaps = conn.execute("SELECT COUNT(*) AS n FROM xt_rollup_snapshots WHERE filename = ? AND taken_at >= ?",
                     (db.FCLM_HOURS_FILENAME, db._now()[:10])).fetchone()["n"]
conn.close()
check("rebuilt twice today, Insights keeps one census for the day", snaps == 1, snaps)

# A downgrade the history read so far cannot prove is held: zqcara's 25
# hours are 150 days back, so derived she is Refresh. Recorded Proficient,
# she stays Proficient until the 60 days that would show it are all read.
conn = db.get_db()
conn.execute("UPDATE xt_hours SET proficiency_status = 'Proficient', trained_status = 'Trained' "
             "WHERE employee_login = 'zqcara' AND merged_function = 'Pack Singles'")
conn.execute("DELETE FROM fclm_sync_log WHERE kind = 'day'")
conn.commit()
conn.close()
r = db.rebuild_hours_from_fclm(taken_by="test", today=TODAY, force=True)


def status_of(login):
    conn = db.get_db()
    row = conn.execute("SELECT proficiency_status FROM xt_hours WHERE employee_login = ? AND merged_function = ?",
                       (login, "Pack Singles")).fetchone()
    conn.close()
    return row["proficiency_status"] if row else None


check("a downgrade the history read so far cannot prove is held, and counted",
      status_of("zqcara") == "Proficient" and r.get("held", 0) >= 1, (status_of("zqcara"), r.get("held")))
check("an upgrade is never held", status_of("zqdan") == "Proficient")
conn = db.get_db()
for d in range(1, 181):
    conn.execute("INSERT INTO fclm_sync_log (sync_date, kind, status) VALUES (?,?,?) ON CONFLICT (sync_date, kind) "
                 "DO UPDATE SET status = excluded.status", ((TODAY - timedelta(days=d)).isoformat(), "day", "complete"))
conn.commit()
conn.close()
db.rebuild_hours_from_fclm(taken_by="test", today=TODAY, force=True)
check("once the history is read in full, the derived status stands", status_of("zqcara") == "Refresh", status_of("zqcara"))
conn = db.get_db()
conn.execute("DELETE FROM fclm_sync_log WHERE kind = 'day'")
conn.commit()
conn.close()

conn = db.get_db()
conn.execute("DELETE FROM app_settings WHERE key = ?", ("fclm_area_departments",))
conn.execute("UPDATE xt_hours SET fclm_mapped = ? WHERE employee_login = ?", ("Receive", "zqdan"))
conn.commit()
conn.close()
db.set_app_setting("fclm_area_departments", json.dumps({"3": "RSP (by hand)"}), "test")
learned = db.learn_area_departments("test")
check("the area map is learned from Hours on Function where it is not set by hand",
      learned.get("18") == "Pack Singles" and learned.get("2") == "Receive", learned)
check("and a mapping set by hand is kept", learned.get("3") == "RSP (by hand)")
c = client()
c.post("/fclm/sync/settings", data={"enabled": "1", "backfill_days": "180", "area_map": "18 = Pack Singles\n3 = RSP"})
check("the settings form saves 180 days of history and the area map", db.get_fclm_sync_settings()["backfill_days"] == 180
      and db.get_area_departments() == {"18": "Pack Singles", "3": "RSP"})
r = c.get("/ld-management/settings?tab=data")
html = r.get_data(as_text=True)
check("and its form lets 180 days through (it once capped the field at 120, so the browser refused to save it)",
      'name="backfill_days" min="1" max="400"' in html)
check("there is no choice of source for trained status, and no upload for it",
      'name="hours_source"' not in html and "Rebuilt from FCLM after every sync" in html
      and "section='xt_hours'" not in html)
check("the CSV import no longer offers Hours on Function", "xt_hours" not in db.CSV_IMPORT_SECTIONS
      and '<option value="xt_hours"' not in html)
r = c.post("/ld-management/cross-training/planning-data/upload", data={"kind": "hours"}, follow_redirects=True)
check("and a posted Hours on Function file is refused with the reason",
      "built from FCLM after every sync" in r.get_data(as_text=True))
r = c.post("/fclm/sync/settings", data={"enabled": "1", "rebuild_hours": "1"}, follow_redirects=True)
check("and 'rebuild now' rebuilds it", "Trained status rebuilt from FCLM" in r.get_data(as_text=True))

print("\n3c. Older history, a week at a time")
wipe()
db.set_current_site(SITE)
db.record_fclm_roster(roster, taken_by="test")
first_daily = db.fclm_daily_start()
check("days are read on their own back to a week boundary near the detail limit",
      first_daily.weekday() == 6 and 98 <= (date.today() - first_daily).days < 105, first_daily)
due_days = db.fclm_due_days()
check("so the plan's days never reach past it", all(d["date"] >= first_daily.isoformat() for d in due_days))
weeks = db.fclm_due_weeks()
check("and the weeks before it are planned as weeks, newest first, touching the boundary",
      weeks and weeks[0]["week_start"] == (first_daily - timedelta(days=7)).isoformat()
      and weeks[0]["week_start"] > weeks[-1]["week_start"], weeks[:2])
wk = weeks[0]["week_start"]
week_rows = [{"employee_id": r["employee_id"], "function_name": r["function_name"], "paid_hours": 10.0, "units": 1000}
             for r in rollup]
res = db.record_fclm_week(wk, week_rows, [{"span": "week", "start": wk}], [], taken_by="test")
conn = db.get_db()
stored_week = [dict(x) for x in conn.execute("SELECT * FROM associate_week").fetchall()]
conn.close()
check("a week FCLM confirms as a week is stored as one", res["status"] == "complete" and stored_week
      and all(x["week_start"] == wk for x in stored_week), res)
check("and the site is marked as answering week spans", db.fclm_weeks_supported() is True)
check("and coverage counts it as seven days", db.fclm_history_coverage(180) == 7)
c2 = (date.fromisoformat(wk) - timedelta(days=7)).isoformat()
res = db.record_fclm_week(c2, week_rows, [{"span": "day", "start": c2}], [], taken_by="test")
check("a 'week' that comes back as a day is not stored as a week", res["status"] == "unsupported")
check("and the site goes back to reading every day", db.fclm_weeks_supported() is False and not db.fclm_due_weeks()
      and len(db.fclm_due_days()) == db.get_fclm_sync_settings()["days_per_run"])
db.set_app_setting("fclm_week_state", json.dumps({"supported": True, "weekday": 6}), "test")
db.set_app_setting("fclm_area_departments", json.dumps({"18": "Pack Singles", "3": "RSP", "2": "Receive"}), "test")
asof = date.today() - timedelta(days=1)
conn = db.get_db()
conn.execute("INSERT INTO associate_day (work_date, shift, employee_login, process, units, hours, source) VALUES "
             "(?,?,?,?,?,?,?)", ((asof - timedelta(days=5)).isoformat(), "early", "zqanna", "Stow Each Nike", 10, 4, "fclm"))
conn.execute("INSERT INTO associate_week (week_start, employee_login, process, units, hours, source) VALUES (?,?,?,?,?,?)",
             (first_daily.isoformat(), "zqanna", "Stow Each Nike", 10, 50, "fclm"))     # overlaps the daily range
conn.commit()
conn.close()
derived, _ = db.derive_hours_on_function()
anna = next(r for r in derived if r["employee login"] == "zqanna" and r["Merged Functions"] == "Stow Each Nike")
week_hours = sum(x["hours"] for x in stored_week if x["employee_login"] == "zqanna" and x["process"] == "Stow Each Nike")
check("weeks before the daily range add to the 180-day total, not to the 60-day one",
      anna["Total_Hours_60"] == 4 and anna["Total_Hours_180"] == 4 + week_hours, anna)
check("and a week that overlaps the daily range is not counted on top of its days",
      anna["Total_Hours_180"] < 4 + week_hours + 50)
r = client().post("/fclm/sync/week", json={"week_start": "2001-01-07", "rows": []})
check("a week outside the window is refused", r.status_code == 400)
r = client().post("/fclm/sync/week", json={"week_start": weeks[1]["week_start"], "rows": week_rows,
                                           "spans": [{"span": "week", "start": weeks[1]["week_start"]}],
                                           "timing": {"reports": 3, "ms": 4500, "bytes": 3000000, "seconds": 2.1,
                                                      "evil": "<script>"}})
check("the week route stores a week, with its timings and nothing else", r.status_code == 200
      and r.get_json()["status"] == "complete" and r.get_json()["timing"] == {"reports": 3, "ms": 4500,
                                                                             "bytes": 3000000, "seconds": 2.1},
      r.get_json())

print("\n3d. Older days, past FCLM's intraday history")
# The incident: FCLM answers an intraday Function Rollup for about five
# weeks back. Every older day came back with nobody on it, was logged
# "empty", and was planned again on every run — the history never got
# past 26 October however often it was read.
wipe()
db.set_current_site(SITE)
db.record_fclm_roster(roster, taken_by="test")
conn = db.get_db()
for back in range(1, 29):
    conn.execute("INSERT INTO fclm_sync_log (sync_date, kind, status, detail) VALUES (?,?,?,?)",
                 ((date.today() - timedelta(days=back)).isoformat(), "day", "complete", "{}"))
conn.commit()
conn.close()
plan = {d["date"]: d for d in db.fclm_due_days()}
back = lambda n: (date.today() - timedelta(days=n)).isoformat()
check("days inside 30 are read as an intraday window, older ones as FCLM's day",
      plan[back(29)]["span"] == "intraday" and plan[back(30)]["span"] == "intraday"
      and plan[back(31)]["span"] == "day" and plan[back(34)]["span"] == "day", {k: v["span"] for k, v in plan.items()})
res = db.record_fclm_day(back(29), [], [], [], taken_by="test", span="intraday")
check("an intraday read that comes back empty is logged as empty, with the span it tried",
      res["status"] == "empty" and res["span"] == "intraday")
check("and teaches where FCLM's intraday history ends", db.fclm_intraday_horizon() == 28, db.fclm_intraday_horizon())
plan = {d["date"]: d for d in db.fclm_due_days()}
check("so that day, and every day past it, is read by day next time",
      plan[back(29)]["span"] == "day" and plan[back(30)]["span"] == "day", {k: v["span"] for k, v in plan.items()})
day = back(29)
conn = db.get_db()
conn.execute("INSERT INTO associate_day (work_date, shift, employee_login, process, units, hours, source) "
             "VALUES (?,?,?,?,?,?,?)", (day, "early", "zqanna", "Stow Each Nike", 10, 4, "fclm"))
conn.commit()
conn.close()


def stored_on(d):
    conn = db.get_db()
    n = conn.execute("SELECT COUNT(*) AS n FROM associate_day WHERE work_date = ?", (d,)).fetchone()["n"]
    conn.close()
    return n


db.record_fclm_day(day, [], [], [], taken_by="test", span="day")
check("an empty answer leaves what an earlier read stored (it once deleted the day first)", stored_on(day) == 1)
res = db.record_fclm_day(day, rows, ppr_items, [], taken_by="test", span="day",
                         spans=[{"span": "day", "start": back(30)}])
check("a report that answers for another date is not filed under this one",
      res["status"] == "wrong_span" and res["answered_for"] == [back(30)] and stored_on(day) == 1, res)
res = db.record_fclm_day(day, week_rows, ppr_items, [], taken_by="test", span="day",
                         spans=[{"span": "day", "start": day}])
check("read by day, with the report saying it is that day, it is stored complete",
      res["status"] == "complete" and res["span"] == "day" and stored_on(day) > 1, res)
check("and is no longer due", day not in [d["date"] for d in db.fclm_due_days()])
r = client().post("/fclm/sync/day", json={"date": back(31), "rows": rows, "ppr": [], "span": "day",
                                          "spans": [{"span": "day", "start": back(32)}]})
check("the day route passes the span and checks the dates too", r.status_code == 200
      and r.get_json()["status"] == "wrong_span", r.get_json())
served = client().get("/floor/provider.user.js").get_data(as_text=True)
check("the served reader reads old days by day and says which span it used",
      "rollupDayUrl" in served and "body.span" in served and "@version      1.5.0" in served)

print("\n3e. One process, several FCLM streams")
MAP_OFF = False
# The site's labour tool maps each process path + function to a job, and
# a job can take several of them. Keyed by the name alone, "Scan Packages"
# under OB Problem Solve and under V-Returns Support were one process.
wipe()
db.set_current_site(SITE)
db.record_fclm_roster(roster, taken_by="test")
streams = db.get_fclm_streams()
smap = db.fclm_stream_map()
check("the map is seeded from the labour tool's mapping: 138 streams from 36 process paths",
      len(streams) == 138 and len({r["process_id"] for r in streams}) == 36, (len(streams), len({r["process_id"] for r in streams})))
check("several streams make one process: RF Pick, MultiLowDensityPick and MultiFlow Picking",
      smap[("1003001", "4300000184")] == smap[("1003001", "4300016826")] == smap[("1003001", "4300012734")])
check("and one function name under two paths is two processes (OBPS and VRET packing)",
      smap[("1002985", "4300000109")] != smap[("1003059", "4300000109")])
check("a stream the source gave to two jobs keeps the first, and the page can say so",
      next(r for r in streams if r["process_id"] == "1002994" and r["function_id"] == "4300010621")["job"]
      == "AFE - Process Guide" and ("1002994", "4300010621") in db.FCLM_STREAM_SEED_CONFLICTS)
check("every stream counts as the SQL's job, named exactly as the SQL names it",
      all(r["process"] == r["job"] for r in streams) and smap[("1003001", "4300000184")] == "RSP - AR Pick")
read = {p["process_id"] for p in db.fclm_read_processes()}
check("the sync reads every path the map names, the Ship Dock ones included",
      {"1720696278899", "1720696536911", "1003029", "1003030"} <= read and "1002993" in read)
DAY3 = (date.today() - timedelta(days=3)).isoformat()
emp = roster[0]["employee_id"]
stream_rows = [{"employee_id": emp, "process_id": "1002985", "function_id": "4300000109", "function_name": "Scan Packages",
                "paid_hours": 3.0, "units": 300},
               {"employee_id": emp, "process_id": "1003059", "function_id": "4300000109", "function_name": "Scan Packages",
                "paid_hours": 2.0, "units": 100},
               {"employee_id": emp, "process_id": "1003001", "function_id": "4300000184", "function_name": "RF Pick",
                "paid_hours": 1.0, "units": 90},
               {"employee_id": emp, "process_id": "1003001", "function_id": "4300012734", "function_name": "MultiFlow Picking",
                "paid_hours": 2.0, "units": 210},
               {"employee_id": emp, "process_id": "1999999", "function_id": "4399999999", "function_name": "Brand New Thing",
                "paid_hours": 1.5, "units": 0}]


def day_processes(d):
    conn = db.get_db()
    out = {r["process"]: (r["hours"], r["units"]) for r in conn.execute(
        "SELECT process, SUM(hours) AS hours, SUM(units) AS units FROM associate_day WHERE work_date = ? GROUP BY process",
        (d,)).fetchall()}
    conn.close()
    return out


res = db.record_fclm_day(DAY3, stream_rows, [], [], taken_by="test")
got = day_processes(DAY3)
pick = smap[("1003001", "4300000184")]
check("a day is attributed stream by stream: the two Pick streams add up, the two Scan Packages stay apart",
      got.get(pick) == (3.0, 300.0) and got.get(smap[("1002985", "4300000109")]) == (3.0, 300.0)
      and got.get(smap[("1003059", "4300000109")]) == (2.0, 100.0), got)
check("a stream the map does not have counts under its own name, and is listed to be mapped",
      "Brand New Thing" in got and any(u["function_id"] == "4399999999" for u in db.fclm_unmapped_streams())
      and res["by_stream"] == 4, res)
# Rows read before the reader sent function ids are stored with the
# function's name in the id's place. Matched by id alone they missed the
# map, and an older name-only map sent them to names like "Stow Each
# Nike" that no standard uses (2 Dec: 1,670 hours in five weeks).
DAY5 = (date.today() - timedelta(days=6)).isoformat()
db.set_app_setting("xt_function_process_map", json.dumps({"stow each nike": "Stow Each Nike Old"}), "test")
db.record_fclm_day(DAY5, [{"employee_id": emp, "process_id": "1002976", "function_name": "Stow Each Nike",
                           "paid_hours": 4.0, "units": 400}], ppr_items, [], taken_by="test")
got5 = day_processes(DAY5)
check("a row stored without a function id is matched by its path and function name, as FCLM gives them",
      got5.get("RSP - Stow") == (4.0, 400.0) and "Stow Each Nike Old" not in got5 and "Stow Each Nike" not in got5, got5)
check("and is not listed as unmapped", not any(u["process_id"] == "1002976" and u["function_name"] == "Stow Each Nike"
                                               for u in db.fclm_unmapped_streams()))
conn = db.get_db()
conn.execute("DELETE FROM app_settings WHERE key = ?", ("xt_function_process_map",))
conn.commit()
conn.close()
c = client()
r = c.post("/fclm/streams", data={"mode": "add", "paste": f"process_id,function_id,job,process\n1999999,4399999999,New - Thing,{pick}"},
           follow_redirects=True)
wait_reapply()
check("a mapping pasted as CSV is added, and the day already read is attributed again without reading FCLM",
      "Stream map saved: 139 streams" in r.get_data(as_text=True) and day_processes(DAY3).get(pick) == (4.5, 300.0)
      and "Brand New Thing" not in day_processes(DAY3), day_processes(DAY3))
streams = db.get_fclm_streams()
form = {"stream_rows": str(len(streams))}
for i, row in enumerate(streams):
    form.update({f"pid_{i}": row["process_id"], f"fid_{i}": row["function_id"], f"job_{i}": row["job"],
                 f"process_{i}": "Pick Multiflow" if row["function_id"] == "4300012734" else row["process"],
                 f"pname_{i}": row["process_name"] or "", f"fname_{i}": row["function_name"] or ""})
    if row["function_id"] == "4399999999":
        form[f"remove_{i}"] = "1"
c.post("/fclm/streams", data=form)
wait_reapply()
got = day_processes(DAY3)
check("edited in the table and saved once: a stream moved to its own process, one removed, history redone",
      got.get("Pick Multiflow") == (2.0, 210.0) and got.get(pick) == (1.0, 90.0) and "Brand New Thing" in got, got)
before = len(db.get_fclm_streams())
r = c.post("/fclm/streams", data={"stream_rows": "1", "pid_0": "abc", "fid_0": "1", "process_0": "X"}, follow_redirects=True)
check("a row without numeric ids is refused, and nothing is changed",
      "needs a process path id" in r.get_data(as_text=True) and len(db.get_fclm_streams()) == before)
sql = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data_templates",
                        "fclm_streams_default.csv")).read()
check("the default mapping ships as a CSV the page can load back", sql.startswith("process_id,process_name,function_id"))
r = c.post("/fclm/streams", data={"mode": "replace", "paste": (
    "SELECT (SELECT labor_warehouse_id FROM params) AS warehouse_id, '1003001' as process_id, 'Pick' AS process_name, "
    "'4300000184' AS function_id, 'RF Pick' AS function_name ,'1003001---4300000184' AS unique_key ,'RSP - AR Pick' AS short_job_name\n"
    "UNION ALL SELECT (SELECT labor_warehouse_id FROM params) AS warehouse_id, '1003001' as process_id, 'Pick' AS process_name, "
    "'4300000184' AS function_id, 'RF Pick' AS function_name ,'1003001---4300000184' AS unique_key ,'RSP - Other' AS short_job_name")},
    follow_redirects=True)
check("the labour tool's SQL is read as it is, and a stream given to two jobs is reported",
      "Stream map saved: 1 streams" in r.get_data(as_text=True) and "given to more than one job" in r.get_data(as_text=True))
html = c.get("/ld-management/settings?tab=data").get_data(as_text=True)
check("the Data Upload tab shows the map, editable, with one save", 'id="fclm-streams"' in html and 'name="pid_0"' in html
      and "Save the map" in html)
wipe()

print("\n3f. Every process name is the SQL's")
# The site asked for LDIS to use the labour tool's SQL job names
# throughout. A name that is exactly one job is renamed everywhere on its
# own; one that is several jobs (Pack Singles is four) or none is left
# for a manager to choose, and renamed everywhere when they save.
wipe()
db.set_current_site(SITE)
conn = db.get_db()
conn.execute("DELETE FROM xt_standards")
conn.execute("DELETE FROM internal_xt_targets")
conn.execute("DELETE FROM ambassador_process_definitions")
conn.execute("DELETE FROM xt_training_costs")
for i, (label, source, target) in enumerate((("STOW -> P2R", "RSP", "Pick To Rebin"), ("SM -> STOW", "Pack Singles", "Stow Each Nike"),
                                             ("IB -> SM", "Receive", "Pack Singles"))):
    conn.execute("INSERT INTO xt_standards (sort_order, scenario, std_key, label, xt_group, source, target, pct_early, "
                 "pct_late, pct_night) VALUES (?,?,?,?,?,?,?,?,?,?)", (i, "general", f"k{i}", label, "ob", source, target, 5, 5, 5))
conn.execute("INSERT INTO internal_xt_targets (sort_order, direction, label, source_dept, target_process) VALUES (?,?,?,?,?)",
             (1, "Outbound", "AFE Rebin", "Chutings", "Rebin"))
conn.execute("INSERT INTO internal_xt_targets (sort_order, direction, label, source_dept, target_process) VALUES (?,?,?,?,?)",
             (2, "Outbound", "P2R Pack", "Pack Multis", "Pack"))
conn.execute("INSERT INTO ambassador_process_definitions (department, process, added_by, added_at) VALUES (?,?,?,?)",
             ("RSP", "SmartPaper", "test", db._now()))
conn.execute("INSERT INTO xt_training_costs (process, train_hours, updated_at) VALUES (?,?,?)", ("Decant", 30, db._now()))
conn.execute("DELETE FROM xt_scenario_lines")
conn.execute("INSERT INTO xt_scenario_lines (scenario_id, process, shift, planned_units) VALUES (?,?,?,?)",
             (1, "pick to rebin", "early", 5000))
conn.commit()
conn.close()
db.set_app_setting("xt_staffing_policies", "Pack Singles = Pack Singles\nRebin = Chutings\ndept:Ship Dock = home", "test")
db.get_fclm_streams()                                     # seeds, then adopts the SQL's names
conn = db.get_db()
targets = sorted(r["target"] for r in conn.execute("SELECT target FROM xt_standards").fetchall())
internal = conn.execute("SELECT target_process FROM internal_xt_targets WHERE label = 'AFE Rebin'").fetchone()["target_process"]
p2r = conn.execute("SELECT target_process FROM internal_xt_targets WHERE label = 'P2R Pack'").fetchone()["target_process"]
amb = conn.execute("SELECT process FROM ambassador_process_definitions").fetchone()["process"]
cost = conn.execute("SELECT process FROM xt_training_costs").fetchone()["process"]
line = conn.execute("SELECT process FROM xt_scenario_lines").fetchone()["process"]
conn.close()
check("a scenario's line, keyed lower-case as the evaluation reads it, is renamed and stays lower-case",
      line == "rsp - pick to rebin", line)
check("names that are exactly one job are renamed everywhere on their own",
      targets == ["Pack Singles", "RSP - Pick To Rebin", "RSP - Stow"] and amb == "SP - Auto SLAM" and cost == "IB - Decant",
      (targets, amb, cost))
check("and a name the SQL splits or does not have is left as it was", internal == "Rebin")
check("a short word is not renamed on a guess: P2R's 'Pack' is not 'VRET - Pack', though that job ends in it",
      p2r == "Pack", p2r)
status = db.sql_rename_status()
pending = {p["name"]: p for p in status["pending"]}
check("those are listed for a choice, with the jobs they could be",
      set(pending) == {"Pack Singles", "Rebin", "Pack"} and pending["Pack Singles"]["candidates"][:4]
      == ["OB - PCNS", "SM MIX", "SP - SM1", "SP - SM2"] and "AFE - Rebin" in pending["Rebin"]["candidates"]
      and "staffing policies" in pending["Rebin"]["where"], pending)
c = client()
page = c.get("/ld-management/settings?tab=data").get_data(as_text=True)
check("the Data Upload tab asks for them, all on one form", 'id="fclm-rename"' in page and page.count('name="new_') == 3)
form = {"rename_rows": "3"}
for i, name in enumerate(sorted(pending)):
    form[f"old_{i}"] = name
    form[f"new_{i}"] = {"Pack Singles": "SP - SM1", "Rebin": "AFE - Rebin", "Pack": "RSP - Multipack"}[name]
r = c.post("/fclm/rename", data=form, follow_redirects=True)
conn = db.get_db()
targets = sorted(r2["target"] for r2 in conn.execute("SELECT target FROM xt_standards").fetchall())
# By label: with two internal targets, an unordered read is the engine's choice (Postgres differs from SQLite).
internal = conn.execute("SELECT target_process FROM internal_xt_targets WHERE label = 'AFE Rebin'").fetchone()["target_process"]
conn.close()
policies = db.get_app_setting("xt_staffing_policies")
check("one save renames every choice everywhere: standards, internal targets, staffing policies",
      targets == ["RSP - Pick To Rebin", "RSP - Stow", "SP - SM1"] and internal == "AFE - Rebin"
      and policies.splitlines()[:2] == ["SP - SM1 = Pack Singles", "AFE - Rebin = Chutings"]
      and "dept:Ship Dock = home" in policies, (targets, internal, policies))
check("a department is not a process: the policy's departments keep their names",
      "= Pack Singles" in policies and "= Chutings" in policies)
check("after which every name in LDIS is the SQL's, and the page says so",
      not db.sql_rename_status()["pending"]
      and "Every process name in LDIS is the SQL" in c.get("/ld-management/settings?tab=data").get_data(as_text=True))
r = c.post("/fclm/rename", data={"rename_rows": "1", "old_0": "RSP - Stow", "new_0": "Not A Job"}, follow_redirects=True)
check("a name that is not a job in the SQL is refused", "Not A Job is not a job in the SQL" in r.get_data(as_text=True))
conn = db.get_db()
conn.execute("DELETE FROM xt_standards")
conn.execute("DELETE FROM internal_xt_targets")
conn.execute("DELETE FROM ambassador_process_definitions")
conn.execute("DELETE FROM xt_training_costs")
conn.execute("DELETE FROM xt_scenario_lines")
conn.execute("DELETE FROM app_settings WHERE key IN (?,?,?)", ("xt_staffing_policies", "fclm_sql_names", "fclm_rename_log"))
conn.commit()
conn.close()
wipe()

print("\n3g. A rename is a few statements, not two a row")
# Renaming went row by row, two round trips a row; renaming a busy process
# over a season of associate days on RDS ran past the load balancer's
# minute and was cut off half done (1 Dec). The old version is kept here
# as the reference: the same rows, renamed both ways, must come out the
# same, clashes added together included.


def rename_rows_by_row(conn, table, key_cols, value_cols, old, new):
    rows = [dict(r) for r in conn.execute(f"SELECT * FROM {table} WHERE process = ?", (old,)).fetchall()]
    for r in rows:
        where = " AND ".join(f"{c} = ?" for c in key_cols)
        params = [r[c] for c in key_cols]
        clash = conn.execute(f"SELECT * FROM {table} WHERE process = ? AND {where}", [new] + params).fetchone()
        if clash:
            sets = ", ".join(f"{c} = COALESCE({c}, 0) + ?" for c in value_cols)
            if sets:
                conn.execute(f"UPDATE {table} SET {sets} WHERE process = ? AND {where}",
                             [r[c] or 0 for c in value_cols] + [new] + params)
            conn.execute(f"DELETE FROM {table} WHERE process = ? AND {where}", [old] + params)
        else:
            conn.execute(f"UPDATE {table} SET process = ? WHERE process = ? AND {where}", [new, old] + params)
    return len(rows)


def seed_days():
    conn = db.get_db()
    conn.execute("DELETE FROM associate_day WHERE employee_login LIKE ?", ("zqren%",))
    for i in range(40):
        for proc in (("Old Name",) if i % 3 else ("Old Name", "New Name")):
            conn.execute("INSERT INTO associate_day (work_date, shift, employee_login, process, units, hours) "
                         "VALUES (?,?,?,?,?,?)", (f"2026-10-{1 + i % 20:02d}", "early" if i < 20 else "late",
                                                  f"zqren{i % 7}", proc, 10.0 + i, 1.5 + i / 10))
    conn.commit()
    conn.close()


def read_days():
    conn = db.get_db()
    out = sorted((r["work_date"], r["shift"], r["employee_login"], r["process"], round(r["units"], 4),
                  round(r["hours"], 4)) for r in conn.execute(
        "SELECT * FROM associate_day WHERE employee_login LIKE ?", ("zqren%",)).fetchall())
    conn.close()
    return out


db.set_current_site(SITE)
results = []
for fn in (rename_rows_by_row, db._rename_rows):
    seed_days()
    before = len(read_days())
    conn = db.get_db()
    n = fn(conn, "associate_day", ["work_date", "shift", "employee_login"], ["units", "hours"], "Old Name", "New Name")
    conn.commit()
    conn.close()
    results.append((n, read_days()))
check("renamed by statements, the rows come out exactly as renamed row by row",
      results[0] == results[1] and before > len(results[1][1]), (results[0][0], results[1][0], before,
                                                                  len(results[0][1]), len(results[1][1])))
check("and nothing keeps the old name", not [r for r in results[1][1] if r[3] == "Old Name"])
merged = [r for r in results[1][1] if r[3] == "New Name"]
check("a clash is added into the new-named row, not dropped",
      round(sum(r[4] for r in merged), 4) == round(sum(10.0 + i for i in range(40) for _ in
                                                        ((0,) if i % 3 else (0, 1))), 4),
      round(sum(r[4] for r in merged), 4))
# Derived days are written a few hundred rows to an INSERT: one INSERT a
# row was most of why re-deriving a season after a stream-map save ran
# past the minute. 250 rows cross two chunk boundaries.
rows = [("2026-10-05", "early", f"zqren{i:03d}", "Batch Name", "Fn", float(i), i / 100, "fclm", "now")
        for i in range(250)]
conn = db.get_db()
conn.execute("DELETE FROM associate_day WHERE employee_login LIKE ?", ("zqren%",))
calls = [0]


class Counting:
    # sqlite3's connection will not take a patched execute; count through this.
    def execute(self, *a, **k):
        calls[0] += 1
        return conn.execute(*a, **k)


db._insert_rows(Counting(), "associate_day", ["work_date", "shift", "employee_login", "process", "fclm_function",
                                              "units", "hours", "source", "uploaded_at"], rows)
conn.commit()
back = conn.execute("SELECT COUNT(*) AS n, SUM(units) AS u FROM associate_day WHERE employee_login LIKE ?",
                    ("zqren%",)).fetchone()
conn.close()
check("many rows go in a few statements, every one of them intact",
      calls[0] == 3 and back["n"] == 250 and round(back["u"], 2) == float(sum(range(250))), (calls[0], dict(back)))
conn = db.get_db()
conn.execute("DELETE FROM associate_day WHERE employee_login LIKE ?", ("zqren%",))
conn.commit()
conn.close()

print("\n3h. A process made of several jobs")
# Pack Singles is three jobs in the SQL under one FCLM path. Renamed to
# one of them (SM MIX), the other two's hours fell out of it (1 Dec). A
# group counts every stream of its jobs as one process, under its name.
wipe()
db.set_current_site(SITE)
db.record_fclm_roster(roster, taken_by="test")
db.get_fclm_streams()
conn = db.get_db()
conn.execute("DELETE FROM app_settings WHERE key IN (?,?)", ("fclm_process_groups", "fclm_reapply_state"))
conn.execute("DELETE FROM xt_standards")
conn.execute("INSERT INTO xt_standards (sort_order, scenario, std_key, label, source, target, pct_early) "
             "VALUES (?,?,?,?,?,?,?)", (1, "general", "zq-sm", "Pack Multis to SM MIX", "Pack Multis", "SM MIX", 2))
conn.commit()
conn.close()
SM = {r["job"]: r for r in db.get_fclm_streams_raw() if r["job"] in ("SM MIX", "SP - SM1", "SP - SM2")}
check("the seed map has the three jobs under one path", len(SM) == 3 and len({r["process_id"] for r in SM.values()}) == 1,
      sorted(SM))
DAY4 = (date.today() - timedelta(days=4)).isoformat()
sm_rows = [{"employee_id": emp, "process_id": r["process_id"], "function_id": r["function_id"],
            "function_name": r["function_name"], "paid_hours": h, "units": 100 * h}
           for r, h in zip(SM.values(), (1.0, 2.0, 3.0))]
db.record_fclm_day(DAY4, sm_rows, [], [], taken_by="test")
check("ungrouped, each job is its own process", {"SM MIX", "SP - SM1", "SP - SM2"} <= set(day_processes(DAY4)),
      day_processes(DAY4))
db.set_app_setting("fclm_rename_log", json.dumps([{"from": "Pack Singles", "to": "SM MIX", "at": "2026-12-01", "by": "t"}]),
                   "test")
status = db.sql_rename_status()
offer = next((g for g in status["group_suggestions"] if set(g["jobs"]) >= set(SM)), None)
check("the path that carries several jobs is offered as a group, under the path's name",
      offer is not None and offer["name"] == "Pack Singles", status["group_suggestions"][:3])
check("and a path named as LDIS once named a process comes first; the rest wait behind a fold",
      status["group_suggestions"][0] is offer and offer["used"]
      and any(not g["used"] for g in status["group_suggestions"]), [(g["name"], g["used"]) for g in status["group_suggestions"][:4]])


gc = client()
idx = status["group_suggestions"].index(offer) if offer else 0
form = {"group_rows": str(len(status["group_suggestions"]) + 1),
        f"gname_{idx}": "Pack Singles", f"gsuggest_{idx}": "1", f"gadd_{idx}": "1"}
data = list(form.items()) + [(f"gjobs_{idx}", j) for j in SM]
for k, g in enumerate(status["group_suggestions"]):
    if k != idx:
        data += [(f"gname_{k}", g["name"]), (f"gsuggest_{k}", "1")] + [(f"gjobs_{k}", j) for j in g["jobs"]]
t0 = time.time()
r = gc.post("/fclm/groups", data=MultiDict(data), follow_redirects=True)
answered = time.time() - t0
state = wait_reapply()
check("saving answers at once; the history is attributed again in the background",
      "being attributed again in the background" in r.get_data(as_text=True) and state.get("state") == "done",
      (round(answered, 2), state))
check("the group is stored, and only the suggestion that was ticked",
      db.get_process_groups() == {"Pack Singles": sorted(SM)}, db.get_process_groups())
check("every stream of its jobs counts as the group", all(db.fclm_stream_map()[(r["process_id"], r["function_id"])]
                                                          == "Pack Singles" for r in SM.values()))
got = day_processes(DAY4)
check("and the stored day has one process with all three jobs' hours",
      "Pack Singles" in got and abs(got["Pack Singles"][0] - 6.0) < 1e-6
      and not {"SM MIX", "SP - SM1", "SP - SM2"} & set(got), got)
conn = db.get_db()
target = conn.execute("SELECT target FROM xt_standards").fetchone()["target"]
conn.close()
check("a standard renamed to one of its jobs carries the group's name now", target == "Pack Singles", target)
check("the group's name is a valid process name: nothing asks to rename it",
      not any(p["name"] == "Pack Singles" for p in db.sql_rename_status()["pending"]))
html = gc.get("/ld-management/settings?tab=data").get_data(as_text=True)
check("the card shows the group and when the history was last attributed",
      'value="Pack Singles"' in html and "Stored history last attributed again" in html)
bad = gc.post("/fclm/groups", data=MultiDict([("group_rows", "2"), ("gname_0", "Pack Singles"), ("gorig_0", "Pack Singles")]
              + [("gjobs_0", j) for j in SM] + [("gname_1", "Other"), ("gjobs_1", "SM MIX"), ("gjobs_1", "RSP - AR Pick")]),
              follow_redirects=True).get_data(as_text=True)
check("a job in two groups is refused, and nothing is saved",
      "SM MIX is in both Pack Singles and Other" in bad and db.get_process_groups() == {"Pack Singles": sorted(SM)})
bad = gc.post("/fclm/groups", data=MultiDict([("group_rows", "1"), ("gname_0", "Solo"), ("gjobs_0", "SM MIX")]),
              follow_redirects=True).get_data(as_text=True)
check("so is a group of one job", "needs at least two jobs" in bad)
bad = gc.post("/fclm/groups", data=MultiDict([("group_rows", "1"), ("gname_0", "RSP - AR Pick"), ("gjobs_0", "SM MIX"),
                                    ("gjobs_0", "SP - SM1")]), follow_redirects=True).get_data(as_text=True)
check("and a group named as another job", "already the name of another job" in bad)
# A whole FCLM path as a member: "count these FCLM processes as one",
# without ticking each of its jobs.
pid_sm = next(iter(SM.values()))["process_id"]
bad = gc.post("/fclm/groups", data=MultiDict([("group_rows", "2"), ("gname_0", "Pack Singles"), ("gorig_0", "Pack Singles")]
              + [("gjobs_0", j) for j in SM] + [("gname_1", "Singles Path"), ("gjobs_1", f"path:{pid_sm}")]),
              follow_redirects=True).get_data(as_text=True)
check("a path whose streams another group already counts is refused",
      "would count in two groups" in bad and db.get_process_groups() == {"Pack Singles": sorted(SM)})
r = gc.post("/fclm/groups", data=MultiDict([("group_rows", "1"), ("gname_0", "Singles Path"), ("gorig_0", "Pack Singles"),
                                            ("gjobs_0", f"path:{pid_sm}")]), follow_redirects=True)
wait_reapply()
got = day_processes(DAY4)
check("a group of a whole FCLM path counts every stream on it, hours and units summed",
      db.get_process_groups() == {"Singles Path": [f"path:{pid_sm}"]}
      and all(db.fclm_stream_map()[(x["process_id"], x["function_id"])] == "Singles Path"
              for x in db.get_fclm_streams_raw() if x["process_id"] == pid_sm)
      and got.get("Singles Path") == (6.0, 600.0), (db.get_process_groups(), got))
html = gc.get("/ld-management/settings?tab=data").get_data(as_text=True)
check("and the card names the path, not its id alone", "(whole FCLM path " + pid_sm + ")" in html)
r = gc.post("/fclm/groups", data=MultiDict([("group_rows", "1"), ("gname_0", "Singles Path"), ("gorig_0", "Singles Path"),
                                            ("gremove_0", "1"), ("gjobs_0", f"path:{pid_sm}")]), follow_redirects=True)
wait_reapply()
r = gc.post("/fclm/groups", data=MultiDict([("group_rows", "1"), ("gname_0", "Pack Singles"),
                                  ("gremove_0", "1")] + [("gjobs_0", j) for j in SM]), follow_redirects=True)
wait_reapply()
got = day_processes(DAY4)
check("removed, each job counts as itself again, history included",
      not db.get_process_groups() and {"SM MIX", "SP - SM1", "SP - SM2"} <= set(got) and "Pack Singles" not in got, got)
# Two saves while a run is going: one more run after it, never a second
# run beside it, which could finish last with the old map.
runs = []
real_reapply = db.reapply_fclm_streams


def slow_reapply(by=None):
    runs.append(threading.current_thread().name)
    time.sleep(0.4)
    return {"days": 0, "weeks": 0, "hours": "nothing"}


db.reapply_fclm_streams = slow_reapply
try:
    t1 = db.reapply_fclm_streams_async("test")
    time.sleep(0.1)
    t2 = db.reapply_fclm_streams_async("test")
    t3 = db.reapply_fclm_streams_async("test")
    t1.join()
finally:
    db.reapply_fclm_streams = real_reapply
check("saves during a run queue one more run on the same thread, never a second run beside it",
      t1 is t2 is t3 and len(runs) == 2 and db.reapply_state().get("state") == "done", (len(runs), db.reapply_state()))
conn = db.get_db()
conn.execute("DELETE FROM xt_standards")
conn.execute("DELETE FROM app_settings WHERE key IN (?,?,?)", ("fclm_process_groups", "fclm_reapply_state",
                                                              "fclm_rename_log"))
conn.commit()
conn.close()
wipe()

print("\n4. The whole loop, in a browser")
wipe()
db.set_current_site(SITE)
# The run must cross the intraday edge, so the script is seen asking for
# both kinds of day: the edge at 7 days back, and the four newest days
# already stored, puts the six due days at 5–10 days back.
PRESET_DONE = 4
db.set_app_setting("fclm_intraday_horizon", 7, "test")
conn = db.get_db()
for n in range(1, PRESET_DONE + 1):
    conn.execute("INSERT INTO fclm_sync_log (sync_date, kind, status, detail) VALUES (?,?,?,?)",
                 ((date.today() - timedelta(days=n)).isoformat(), "day", "complete", "{}"))
for login, dept, fn in (("zqanna", "Pack Singles", "Stow Each Nike"), ("zqbert", "RSP", "Stow Each Nike")):
    conn.execute("INSERT INTO xt_hours (fc, fclm_mapped, employee_login, merged_function, trained_status) "
                 "VALUES (?,?,?,?,?)", ("ZQ89", dept, login, fn, "Trained"))
conn.commit()
conn.close()
port = 5655
srv = make_server("127.0.0.1", port, application.application, threaded=True)
threading.Thread(target=srv.serve_forever, daemon=True).start()
time.sleep(0.5)
base = f"http://127.0.0.1:{port}"
STUB = """
window.__fclmAsked = [];
window.__phases = [];
document.addEventListener('ldis-floor-status', function (e) { window.__phases.push(e.detail || {}); });
window.__synced = new Promise(function (resolve) {
  document.addEventListener('ldis-fclm-synced', function (e) { resolve(e.detail); });
  setTimeout(function () { resolve({timeout: true}); }, 60000);
});
window.GM_xmlhttpRequest = function (opts) {
  window.__fclmAsked.push(opts.url);
  var body = '<html><body>nothing here</body></html>';
  var week = /startDateWeek=(\\d{4})%2F(\\d{2})%2F(\\d{2})/.exec(opts.url);
  var day = /startDate(?:Day|Intraday)=(\\d{4})%2F(\\d{2})%2F(\\d{2})/.exec(opts.url);
  var kind = opts.url.indexOf('spanType=Intraday') >= 0 ? 'Intraday' : 'Day';
  // Like FCLM, the report names the span it was asked for.
  if (opts.url.indexOf('functionRollup') >= 0 && opts.url.indexOf('processId=1003016') >= 0)
    body = week ? window.__fx.rollup.replace('| Day 2026/11/27', '| Week ' + week[1] + '/' + week[2] + '/' + week[3])
         : day ? window.__fx.rollup.replace('| Day 2026/11/27', '| ' + kind + ' ' + day[1] + '/' + day[2] + '/' + day[3])
         : window.__fx.rollup;
  else if (opts.url.indexOf('processPathRollup') >= 0) body = window.__fx.ppr.replace('</tbody>',
    '<tr class="lineItem"><td class="lineItemName"><div><a onmouseover="firePopup(\\'VRET\\',\\'1003034#1003056#\\',\\'x\\');">' +
    'VRET Idle</a></div></td><td class="unitType">EACH</td><td class="actualVolume numeric"><div class="original">0</div></td>' +
    '<td class="numeric actualTimeSeconds"><div class="original">0</div></td></tr></tbody>');
  else if (opts.url.indexOf('employeeRoster') >= 0) body = window.__fx.roster;
  setTimeout(function () { opts.onload({responseText: body, status: 200}); }, 120);
};
"""
with sync_playwright() as p:
    b = p.chromium.launch(executable_path=chromium_path(), args=["--no-sandbox"])
    ctx = b.new_context()
    pg = ctx.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(base + "/", wait_until="domcontentloaded")
    pg.fill("input[name=login_id]", "admin")
    pg.click("button[type=submit]")
    pg.wait_for_timeout(400)
    # Point the session at the scratch site, as the site switcher does,
    # and make sure it took before the reader is allowed to write: a
    # sync that landed on SCN2 would overwrite the real site's roster.
    pg.evaluate("""(site) => fetch('/site/switch', {method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/x-www-form-urlencoded'}, body: 'site_code=' + site})""", SITE)
    pg.goto(base + "/ld-management/settings?tab=data", wait_until="domcontentloaded")
    on_site = pg.evaluate("() => fetch('/fclm/sync/plan', {credentials: 'same-origin'}).then(r => r.json())")
    check("the browser session is on the scratch site", on_site.get("warehouse_id") == SITE, on_site.get("warehouse_id"))
    if on_site.get("warehouse_id") != SITE:
        b.close(); srv.shutdown()
        print("refusing to run the loop against", on_site.get("warehouse_id")); sys.exit(1)
    pg.evaluate("(fx) => { window.__fx = fx; }", {"rollup": ROLLUP, "ppr": PPR, "roster": ROSTER})
    pg.evaluate("() => {" + STUB + "}")
    pg.evaluate("() => { try { localStorage.removeItem('ldisFclmSyncCheckedAt'); } catch (e) {} }")
    served = pg.evaluate("(u) => fetch(u).then(r => r.text())", base + "/floor/provider.user.js")
    pg.evaluate("""(src) => { const s = document.createElement('script'); s.textContent = src;
                              document.head.appendChild(s); }""", served)
    # The page's own check finds the script; then Sync now is pressed
    # while the automatic run the script began on load is still reading.
    pg.wait_for_timeout(1500)
    presence = pg.inner_text("#fclmScript")
    pg.click("#fclmSyncNow")
    pg.wait_for_timeout(300)
    answered = pg.inner_text("#fclmSyncStatus")
    acks = pg.evaluate("() => window.__phases.filter(p => p.phase === 'fclm-ack')")
    done = pg.evaluate("() => window.__synced")
    finished = pg.inner_text("#fclmSyncStatus")
    asked = pg.evaluate("() => window.__fclmAsked")
    b.close()
srv.shutdown()
check("the reader ran without a page error", not errors, errors[:2])
check("the Data Upload card finds the installed script and names its version",
      "is installed in this browser" in presence and "1.5.0-" in presence, presence)
check("Sync now, pressed while the automatic run is reading, is answered at once that it is already reading",
      len(acks) == 1 and acks[0].get("running") is True, acks)
check("and the card shows that, or the progress after it — never 'no answer'",
      ("Already reading FCLM" in answered or "from FCLM:" in answered) and "No answer" not in answered, answered)
check("and the card reports the result when it finishes", "Done:" in finished or "Nothing was due" in finished, finished)
check("it finished a sync", done and not done.get("timeout"), done)
site_now = db.get_current_site()
db.set_current_site(SITE)
conn = db.get_db()
stored = conn.execute("SELECT COUNT(*) AS n FROM associate_day").fetchone()["n"]
logins = {x["employee_login"] for x in conn.execute("SELECT DISTINCT employee_login FROM associate_day").fetchall()}
synced_days = conn.execute("SELECT COUNT(*) AS n FROM fclm_sync_log WHERE kind = 'day' AND status = 'complete'").fetchone()["n"]
synced_weeks = conn.execute("SELECT COUNT(*) AS n FROM fclm_sync_log WHERE kind = 'week' AND status = 'complete'").fetchone()["n"]
week_rows_stored = conn.execute("SELECT COUNT(*) AS n FROM associate_week").fetchone()["n"]
rostered = conn.execute("SELECT COUNT(*) AS n FROM employee_roster").fetchone()["n"]
conn.close()
check("it read the roster first, so the day's people could be named", rostered == 6, rostered)
results = [x for x in (done.get("days") or []) if x]
check("then the due days and weeks, each stored complete", synced_days >= 1 and synced_weeks >= 1
      and synced_days - PRESET_DONE + synced_weeks == len(results), (synced_days, synced_weeks, len(results)))
rollups = [u for u in asked if "functionRollup" in u and "spanType=Week" not in u]
check("days inside the intraday edge are read as a window, days past it as FCLM's day",
      any("spanType=Intraday" in u for u in rollups) and any("spanType=Day&startDateDay=" in u for u in rollups)
      and all(("spanType=Intraday" in u) != ("spanType=Day" in u) for u in rollups), len(rollups))
check("weeks are stored as weeks", week_rows_stored > 0 and db.fclm_weeks_supported() is True, week_rows_stored)
check("and the people in them", logins >= {"zqanna", "zqbert"} and stored > 0, logins)
skipped = sum(len(x.get("skipped") or []) for x in results)
check("it read each PPR first, and skipped the process paths it showed no work on",
      skipped > 0 and all("each_stp" not in (x.get("skipped") or []) for x in results), skipped)
check("so FCLM was asked for one PPR per day or week, one rollup per working path, and the roster once",
      sum("employeeRoster" in u for u in asked) == 1
      and sum("processPathRollup" in u for u in asked) == len(results)
      and sum("functionRollup" in u for u in asked) == len(results) * len(db.fclm_read_processes()) - skipped,
      (len(asked), skipped))
check("and each read reports what it cost", all((x.get("timing") or {}).get("reports") for x in results))
check("and nothing but FCLM", all(u.startswith("https://fclm-portal.amazon.com/") for u in asked))

wipe()
db.set_current_site("SCN2")

print("\n" + "=" * 62)
if fails:
    print(f"{len(fails)} FCLM SYNC CHECK(S) FAILED")
    for name in fails:
        print("  -", name)
    sys.exit(1)
print("ALL FCLM SYNC CHECKS PASSED")
