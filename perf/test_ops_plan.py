"""The weekly operations plan: reading GalaxyBI's PDF print, storing it per
week, and the forecast the Cross Learning Model makes from it.

The plans are invented and printed here as PDFs with the same layout as
SCN2's wk49 (10 Dec): a title page, department pages of weekday rows, and
rate pages whose columns are actuals, averages and the forecast. The
forecast is tested on a site small enough to work out on paper: Receive
owns Stow with 16 veterans at 100 an hour on a 10-hour shift, so 16,000
units a shift is what it can do alone; Pack has 30 people and lends.

Set LDIS_PLAN_PDF to a real plan print to also check the reader on it
(never committed: it is the site's plan).
"""
import os, sys, zlib
from datetime import date, timedelta
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("LDIS_BEDROCK_MODEL_ID", None)
import db, application, ops_plan, xt_planning as X

fails = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  " + str(detail)) if detail and not cond else ""))
    if not cond:
        fails.append(name)


# -- a PDF printed the way GalaxyBI prints ------------------------------------

def pdf(pages):
    """A PDF with one text line per entry, top to bottom, in Helvetica (a
    standard font, so nothing is embedded): enough for a text layer."""
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", None,
               "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for lines in pages:
        body = "BT /F1 7 Tf 20 800 Td 9 TL\n" + "".join(
            "(" + ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") Tj T*\n" for ln in lines) + "ET"
        stream = zlib.compress(body.encode("latin-1"))
        objects.append(f"<< /Length {len(stream)} /Filter /FlateDecode >>\nstream\n".encode("latin-1") + stream
                       + b"\nendstream")
        content = len(objects)
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 1200 842] /Contents {content} 0 R "
                       f"/Resources << /Font << /F1 3 0 R >> >> >>")
        kids.append(len(objects))
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>"
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + (obj if isinstance(obj, bytes) else obj.encode("latin-1")) + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


DAYS = ("SUNDAY", "MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY")


def fmt(v):
    if v is None:
        return "-"
    return f"{v:,.0f}" if float(v).is_integer() else f"{v:,}"


def plan_pdf(week, assign, site="ZQ92", rates=None, name=None):
    """A plan print for the week starting `week` (a Sunday): IB's
    Assignments a weekday for that week and the six after, from
    `assign(day)`, a Week Capacity row, and a rate page with the paths
    Stow (inbound), Pack Singles (outbound) and their totals."""
    weeks = [week + timedelta(weeks=k) for k in range(7)]
    head = ["Value Week Week Number", "Type Key", " ".join(w.isoformat() for w in weeks),
            " ".join(str(w.isocalendar()[1]) for w in weeks)]
    ib = ["IB HQ"] + head
    for i, d in enumerate(DAYS):
        ib.append(("Week Capacity " if i == 0 else "") + d + " " + " ".join(fmt(assign(w + timedelta(days=i)) * 1.1)
                                                                         for w in weeks))
    ib.append("Total Capacity " + " ".join(fmt(sum(assign(w + timedelta(days=i)) * 1.1 for i in range(7))) for w in weeks))
    for i, d in enumerate(DAYS):
        ib.append(("Assignments " if i == 0 else "") + d + " " + " ".join(fmt(assign(w + timedelta(days=i))) for w in weeks))
    ib.append("S&OP 21DP S&OP " + " ".join(fmt(sum(assign(w + timedelta(days=i)) for i in range(7))) for w in weeks))
    ib.append("% Stafed to S&OP " + " ".join(["-15.1%", "-.2%", "0%", "4.4%", "-", "1%", "2%"]))
    sop = ["EU S&OP WoW", "Value Date Week Number", "Type Key", head[2], head[3],
           "Total Inbound Forecast Value " + " ".join(fmt(1000000 + k) for k in range(7)),
           "Prior S&OP " + " ".join(fmt(900000 + k) for k in range(7)),
           "Delta vs. Prior S&OP " + " ".join(fmt(-129273) for _ in range(7)),
           "% Delta " + " ".join("-3.9%" for _ in range(7))]
    past = [week - timedelta(weeks=k) for k in range(4, -1, -1)]
    cols = past + [week, week] + weeks[1:]
    rate_head = ["Value Column Type Week Week Number", "Actual 2Wk Avg 4Wk Avg Forecast",
                 " ".join(c.isoformat() for c in cols), "Line Item Pack Type " + " ".join(str(c.isocalendar()[1]) for c in cols)]
    rates = rates or {"Stow": 150.0, "Pack Singles - Total": 160.5}
    rate_page = ["Undiluted Rates by Path"] + rate_head + [
        "Stow Units " + " ".join(fmt(rates["Stow"] - 10) for _ in past) + " 141.2 142.8 "
        + " ".join(fmt(rates["Stow"]) for _ in weeks[1:]),
        "IB Total Units " + " ".join("120.9" for _ in cols),
        "Pack Singles - Small Units " + " ".join("-" for _ in cols),
        "Pack Singles - Total Units " + " ".join(fmt(rates["Pack Singles - Total"]) for _ in cols),
        "OB TOTAL Units " + " ".join("84.5" for _ in cols)]
    printed = week + timedelta(days=7)
    title = ["GalaxyBI : Online Print File EU", f"Report Name : {name or 'wk' + str(week.isocalendar()[1] + 1)}",
             f"Report Date : {printed.isoformat()}", "Plan Id : 00000000-test", f"Site : {site}"]
    return pdf([title, sop, ib, rate_page])


# -- 1. Reading the print --------------------------------------------------------
print("1. Reading a plan print")
W = date(2026, 11, 29)
flat = plan_pdf(W, lambda d: 100000 + d.weekday() * 1000, name="wk49")
p = ops_plan.parse_plan_pdf(flat)
check("the title page gives the report, its date and the site",
      (p["report_name"], p["report_date"], p["site"]) == ("wk49", "2026-12-06", "ZQ92"), p)
check("the plan is for the week its own columns start", p["plan_week"] == "2026-11-29", p["plan_week"])
check("every titled page is a section", p["sections"] == ["EU S&OP WoW", "IB HQ", "Undiluted Rates by Path"],
      p["sections"])
cells = {(r["section"], r["item"], r["week_start"], r["kind"]): r["value"] for r in p["rows"]}
check("a weekday row is read under the group named on its first line (Assignments / MONDAY)",
      cells.get(("IB HQ", "Assignments / MONDAY", "2026-11-29", "plan")) == 100000.0
      and cells.get(("IB HQ", "Assignments / SUNDAY", "2026-12-06", "plan")) == 106000.0,
      sorted(k for k in cells if k[1].startswith("Assign"))[:3])
check("the total under the weekdays stays in its group",
      ("IB HQ", "Week Capacity / Total Capacity", "2026-11-29", "plan") in cells)
check("a row after the weekdays is not put in their group",
      ("IB HQ", "S&OP 21DP S&OP", "2026-11-29", "plan") in cells)
check("percentages, negatives and '-.2%' are numbers; '-' is no figure",
      cells.get(("IB HQ", "% Stafed to S&OP", "2026-11-29", "plan")) == -15.1
      and cells.get(("IB HQ", "% Stafed to S&OP", "2026-12-06", "plan")) == -0.2
      and ("IB HQ", "% Stafed to S&OP", "2026-12-27", "plan") not in cells)
check("the S&OP rows hang under their type", cells.get(("EU S&OP WoW", "Total Inbound / Delta vs. Prior S&OP",
                                                        "2026-11-29", "plan")) == -129273.0)
kinds = {(r["week_start"], r["kind"]) for r in p["rows"] if r["section"] == "Undiluted Rates by Path"
         and r["item"] == "Stow"}
check("rate columns: weeks ended by the print date are actual, repeated dates averages, the rest the plan",
      ("2026-11-29", "actual") in kinds and ("2026-11-29", "avg") in kinds and ("2026-12-06", "plan") in kinds
      and ("2026-11-22", "actual") in kinds and ("2026-12-06", "actual") not in kinds, sorted(kinds))
check("the pack-type column ('Units') is not part of the path",
      any(r["item"] == "Pack Singles - Total" for r in p["rows"]))
check("an all-dash row stores nothing", not any(r["item"] == "Pack Singles - Small" for r in p["rows"]))
for bad, what in ((b"not a pdf", "garbage bytes"), (pdf([["Hello", "Nothing here 1 2 3"]]), "a PDF with no plan")):
    try:
        ops_plan.parse_plan_pdf(bad)
        check(f"{what} is refused", False)
    except ops_plan.PlanError as e:
        check(f"{what} is refused, with a reason", bool(str(e)), e)

real = os.environ.get("LDIS_PLAN_PDF")
if real and os.path.exists(real):
    rp = ops_plan.parse_plan_pdf(open(real, "rb").read())
    rc = {(r["section"], r["item"], r["week_start"], r["kind"]): r["value"] for r in rp["rows"]}
    check("the real print: every section read", len(rp["sections"]) >= 15 and len(rp["rows"]) > 5000,
          (len(rp["sections"]), len(rp["rows"])))
    inputs = ops_plan.plan_inputs([rp])
    check("the real print: each department's weekdays and the paths' departments",
          inputs["days"].get("OB") and inputs["sides"].get("packsingle") == "OB"
          and inputs["sides"].get("eachtransferin") == "IB", inputs["sides"].get("packsingle"))
else:
    print("  (LDIS_PLAN_PDF not set: the real print is not checked)")

# -- 2. Several plans, one figure a week ---------------------------------------------
print("2. Which plan speaks for which week")
older = ops_plan.parse_plan_pdf(plan_pdf(W, lambda d: 100000))
newer = ops_plan.parse_plan_pdf(plan_pdf(W + timedelta(weeks=1), lambda d: 200000))
chosen = ops_plan.choose([newer, older])
check("a week keeps the plan made for it, not a later one that had seen it",
      chosen[("IB HQ", "Assignments / MONDAY", "2026-11-29")] == 100000.0)
check("a later week takes the latest plan made before it",
      chosen[("IB HQ", "Assignments / MONDAY", "2026-12-06")] == 200000.0
      and chosen[("IB HQ", "Assignments / MONDAY", "2027-01-17")] == 200000.0)
# A section printed with columns from before its plan's own week (none
# of SCN2's do) must not overwrite what the earlier plan said of them.
stray = {"plan_week": "2026-12-06", "rows": [{"section": "IB HQ", "item": "Assignments / MONDAY",
                                              "week_start": "2026-11-29", "kind": "plan", "value": 9.0}]}
check("a plan's figure for a week before its own is never taken",
      ops_plan.choose([older, stray])[("IB HQ", "Assignments / MONDAY", "2026-11-29")] == 100000.0)
inputs = ops_plan.plan_inputs([older, newer])
check("each department's planned units land on dates (Sunday first)",
      inputs["days"]["IB"]["2026-11-30"]["assign"] == 100000.0 and "capacity" in inputs["days"]["IB"]["2026-11-30"])
check("a path's department is where the rate pages print it",
      inputs["sides"].get("stow") == "IB" and inputs["sides"].get("packsingle") == "OB", inputs["sides"])
check("names meet across the plan and FCLM ('Chutings - Total', 'Chuting', 'V-Returns Pack')",
      ops_plan.path_key("Pack Chuting - Total") == ops_plan.path_key("Chuting")
      and ops_plan.path_key("V-Returns Pack") == ops_plan.path_key("V-Return Pack - Total")
      and ops_plan.path_key("Sort-Flow") == ops_plan.path_key("Flow Sort - Total"))


# -- 3. The forecast ----------------------------------------------------------------
print("3. The forecast")
START = date(2026, 11, 1)          # a Sunday; four weeks of history with plans
TODAY = date(2026, 11, 29)
WEEKLY = {0: 1.0, 1: 1.6, 2: 0.7, 3: 1.3, 4: 1.25, 5: 1.0}


def busy(d):
    """The IB plan: weekly volume moving a lot between weeks, so a weekday
    alone cannot predict it; the week after TODAY is the busiest."""
    return 3_000_000 * WEEKLY.get((d - START).days // 7, 1.0) * (1.0 if d.weekday() < 5 else 0.5)


def plan_world(actual=lambda d, a: 0.004 * a, plans=(0, 1, 2, 3, 4), capacity=None, today=TODAY):
    """Stow's units each past day are `actual(day, plan units)`; vets do
    them at 100 an hour. Plans are uploaded for the weeks listed."""
    rows = [ops_plan.parse_plan_text(ops_plan.pdf_text_pages(plan_pdf(START + timedelta(weeks=k), busy)))
            for k in plans]
    plan = ops_plan.plan_inputs(rows)
    plan["paths"] = {"Stow": ["Stow"]}
    hours, roster, cal, pday, aday, streams = [], [], [], [], [], []
    for dept, proc, n in (("Receive", "Stow", 16), ("Pack", "Pack", 30)):
        for i in range(n):
            login = f"zop_{dept.lower()}{i}"
            roster.append({"employee_login": login, "shift_pattern": "OPL", "shift": "early"})
            hours.append({"employee_login": login, "fclm_mapped": dept, "merged_function": proc,
                          "trained_status": "Trained", "shift_pattern": "OPL", "shift": "early"})
    for k in range(6 * 7):
        d = START + timedelta(days=k)
        ds = d.isoformat()
        cal.append({"shift_code": "OPL", "side": "IB", "shift": "early", "work_date": ds, "hours": 10.0, "pattern": "Day"})
        if d >= today:
            continue
        stow = actual(d, busy(d))
        pday.append({"work_date": ds, "shift": "early", "process": "Stow", "department": "Receive", "units": stow,
                     "hours": stow / 100, "plan_units": stow, "plan_rate": 100})
        streams.append({"work_date": ds, "shift": "early", "process_name": "Stow Line", "function_name": "Stow Each",
                        "process": "Stow", "units": stow})
        pday.append({"work_date": ds, "shift": "early", "process": "Pack", "department": "Pack", "units": 20000,
                     "hours": 200, "plan_units": 20000, "plan_rate": 100})
        for i in range(16):
            aday.append({"work_date": ds, "shift": "early", "employee_login": f"zop_receive{i}", "process": "Stow",
                         "units": stow / 16, "hours": stow / 16 / 100})
        for i in range(30):
            aday.append({"work_date": ds, "shift": "early", "employee_login": f"zop_pack{i}",
                         "process": "Pack" if i < 20 else "Indirect", "units": 1000 if i < 20 else 0, "hours": 10})
    return X.Prepared({"roster": roster, "hours": hours, "calendar": cal, "process_day": pday, "associate_day": aday,
                       "capacity": {"lines": capacity, "share": 85, "streams": streams} if capacity else None,
                       "plan": plan}, today=today, window_weeks=8)


SETTINGS = {"absence_pct": 0}
PATH = [{"process": "Stow", "shift": "early", "target": 4, "source_departments": ["Pack"], "label": "Pack to Stow"}]


def stow_cell(prep, target=4):
    return X.evaluate(prep, [dict(PATH[0], target=target)], SETTINGS)["cells"][("Stow", "early")]


prep = plan_world()
f = X.plan_forecast(prep, "stow")
check("Stow is read as inbound, from where the plan prints it", f and f["side"] == "IB", f and f["side"])
check("where Stow follows the plan, the plan wins and its record says so: 0% off over 4 weeks, past weekdays far off",
      f["method"] == "plan" and f["plan_error"] == 0 and f["history_error"] > 0.15 and f["weeks_tested"] == 4,
      {k: f[k] for k in ("method", "plan_error", "history_error", "weeks_tested")})
check("its learnt share is what Stow carried of IB's plan (0.4%)", abs(f["share"] - 0.004) < 1e-9, f["share"])
monday = next(x for x in f["ahead"] if x["day"] == "2026-11-30")
check("the busy week ahead: Monday 30 Nov is 0.4% of 3.75M = 15,000 units",
      abs(monday["units"] - 15000) < 1, monday)
check("the plan's rate for the path comes with it", f["plan_rate"] == 150.0, f["plan_rate"])
outlook = X.plan_outlook(prep, SETTINGS)
o = outlook[("receive", "early")]
check("Receive would need 15 on the plan's busiest weekday, 16 there: no shortfall",
      o["busiest"]["needed"] == 15.0 and o["available"] == 16 and o["short_days"] == 0, o["busiest"])
check("the forecast runs to the plans' last day ahead (the latest plan's seventh week)",
      o["last_day"] == "2027-01-16", o["last_day"])

WEEKLY[4] = 1.8
prep = plan_world()
o = X.plan_outlook(prep, SETTINGS)[("receive", "early")]
check("a plan of 5.4M on a weekday: 21.6 people needed, 16 there, short 5.6",
      o["busiest"]["needed"] == 21.6 and o["short_high"] == 5.6 and o["short_days"] > 0, o["busiest"])
cell = stow_cell(prep)
check("the standard's evidence carries the plan: a pool of 6 covers the busy days",
      cell["plan"] and cell["plan"]["pool"] == 6 and any("A pool of 6 covers it" in x for x in cell["evidence"]),
      [x for x in cell["evidence"] if "plan" in x])
check("and the plan's record: within 0% over 4 weeks, past weekdays alone further off",
      any("within 0% over 4 uploaded weeks" in x for x in cell["evidence"]), cell["evidence"][-4:])
check("a target of 4 is below what the plan's busy days call for",
      cell["plan"]["below_plan"] and any("below the 6 the plan's busy days call for" in x for x in cell["evidence"]))
big = stow_cell(prep, target=20)
check("a target of 20 is above it", big["plan"]["above_plan"]
      and any("above what the plan's volume calls for" in x for x in big["evidence"]))
check("the plan's rate is set beside the veterans' own",
      any("plan rates it at 150 units an hour; its veterans do 100" in x for x in cell["evidence"]))

noisy = plan_world(actual=lambda d, a: 14000.0 if d.weekday() < 5 else 7000.0)
f = X.plan_forecast(noisy, "stow")
check("where Stow does not follow the plan, past weekdays win, and the forecast says so",
      f["method"] == "history" and f["history_error"] == 0 and f["plan_error"] > 0,
      {k: f[k] for k in ("method", "plan_error", "history_error")})
cell = stow_cell(noisy)
check("in the evidence too", any("Past weekdays called this process's days better" in x for x in cell["evidence"]))

one = plan_world(plans=(3, 4))
f = X.plan_forecast(one, "stow")
check("with one past week of plans there is nothing to test: the plan is used, untested",
      f["method"] == "plan" and f["plan_error"] is None and f["weeks_tested"] == 0, f and {k: f[k] for k in ("method", "plan_error")})
check("and the evidence asks for earlier weeks' plans",
      any("uploading earlier weeks' plans tests it" in x for x in stow_cell(one)["evidence"]))

line = X.parse_capacity("Stow Line / Stow Each = 1800")[0]
capped = plan_world(capacity=line)
o = X.plan_outlook(capped, SETTINGS)[("receive", "early")]
check("a plan above the machines' capacity counts only what the line can take (1,800 x 85% x 10 h = 15,300)",
      o["busiest"]["units"] == 15300 and o["busiest"]["capped"] == ["Stow"], o["busiest"])
check("so no shortfall is read from volume the line cannot run",
      o["short_days"] == 0 and any("more than the machines can take" in x for x in stow_cell(capped)["evidence"]))

check("without a plan there is no outlook", X.plan_outlook(X.Prepared({"roster": [], "hours": []}), SETTINGS) == {})
bare = plan_world()
bare.plan = None
bare.__dict__.pop("_plan_outlook", None)
check("a site with no plan loaded gets no plan line", stow_cell(bare)["plan"] is None
      and not any("uploaded plan" in x for x in stow_cell(bare)["evidence"]))

# -- 4. Stored per week ----------------------------------------------------------------
print("4. Storing plans")
SITE = "ZQ92"
if not db.get_site(SITE):
    db.create_site(SITE, "Weekly plan scratch", "EU", "test")
db.set_current_site(SITE)
for p0 in db.list_ops_plans():
    db.delete_ops_plan(p0["plan_week"])
r1 = db.store_ops_plan(ops_plan.parse_plan_pdf(plan_pdf(W, busy)), "wk49.pdf", "admin")
r2 = db.store_ops_plan(ops_plan.parse_plan_pdf(plan_pdf(W - timedelta(weeks=1), busy)), "wk48.pdf", "admin")
again = db.store_ops_plan(ops_plan.parse_plan_pdf(plan_pdf(W, lambda d: 1.0)), "wk49b.pdf", "admin")
listed = db.list_ops_plans()
check("plans for two weeks are kept side by side; a week printed again replaces its plan",
      [x["plan_week"] for x in listed] == ["2026-11-29", "2026-11-22"] and again["replaced"] and not r1["replaced"]
      and listed[0]["file_name"] == "wk49b.pdf", listed)
check("the site the print names is checked against this one", r1["other_site"] is None)
inputs = db.ops_plan_inputs()
check("read back: the replaced plan's figures, the departments, and the paths from the stream map",
      inputs["days"]["IB"]["2026-11-30"]["assign"] == 1.0 and inputs["sides"].get("stow") == "IB"
      and isinstance(inputs.get("paths"), dict), inputs["days"]["IB"].get("2026-11-30"))
mark = db.ops_plan_mark()
db.delete_ops_plan("2026-11-22")
check("removing a plan removes its figures and moves the cache mark",
      [x["plan_week"] for x in db.list_ops_plans()] == ["2026-11-29"] and db.ops_plan_mark() != mark)
check("the planning data carries the plan", db.load_planning_data()["plan"]["weeks"] == ["2026-11-29"])
db.delete_ops_plan("2026-11-29")
check("and with none stored, nothing", db.load_planning_data()["plan"] is None)

# -- 5. Through the page ----------------------------------------------------------------
print("5. Upload and the page")
application.application.config["TESTING"] = True
c = application.application.test_client()
with c.session_transaction() as s:
    s["login"], s["role"], s["auth_source"], s["site"] = "admin", "admin", "manual", SITE
import io as _io
resp = c.post("/ld-management/cross-training/ops-plan/upload", data={"file": [
    (_io.BytesIO(plan_pdf(W, busy)), "wk49.pdf"), (_io.BytesIO(plan_pdf(W - timedelta(weeks=1), busy, site="XX1")), "wk48.pdf"),
    (_io.BytesIO(b"%PDF-1.4 nonsense"), "broken.pdf")]}, content_type="multipart/form-data", follow_redirects=True)
html = resp.get_data(as_text=True)
check("several plans upload at once", resp.status_code == 200 and "week of 2026-11-29" in html
      and "week of 2026-11-22" in html, resp.status_code)
check("a file that is not a plan is named, and the rest still load", "Not loaded: broken.pdf" in html)
check("a plan for another site is loaded but called out", "wk48.pdf is a plan for XX1" in html)
check("Data Upload lists the plans with a remove button", 'id="ops-plans"' in html and "2 weeks, 2026-11-22 to 2026-11-29" in html)
resp = c.post("/ld-management/cross-training/ops-plan/delete", data={"plan_week": "2026-11-22"}, follow_redirects=True)
check("a plan can be removed from the page", [x["plan_week"] for x in db.list_ops_plans()] == ["2026-11-29"])
check("an uploaded plan reaches the prepared data (and the cache key moves with it)",
      application._xt_prepared(False, 8, [], 9.5)[0].plan is not None)
viewer = application.application.test_client()
with viewer.session_transaction() as s:
    s["login"], s["role"], s["auth_source"], s["site"] = "someone", "am", "manual", SITE
resp = viewer.post("/ld-management/cross-training/ops-plan/upload",
                   data={"file": [(_io.BytesIO(plan_pdf(W, busy)), "wk49.pdf")]}, content_type="multipart/form-data")
check("only the L&D tier uploads plans", resp.status_code in (302, 403) and len(db.list_ops_plans()) == 1, resp.status_code)

prep = plan_world()
table = application._xt_plan_table(prep, SETTINGS)
with application.application.test_request_context():
    out = application.render_template("_xt_plan_outlook.html", v={"plan_outlook": table})
check("the outlook table: each team's busiest planned shift, people needed against there, and the forecast's record",
      "Weekly plan ahead" in out and "Receive" in out and "21.6" in out and "0% / " in out, out[:300])
check("LDOC is told how to use the plan", "weekly_plan_ahead" in application.LABOUR_STRATEGY
      and "machines' capacity" in application.LABOUR_STRATEGY)
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "application.py")).read()
check("and the plan goes in the predict payload", '"weekly_plan_ahead": c.get("plan")' in src)

for p0 in db.list_ops_plans():
    db.delete_ops_plan(p0["plan_week"])
db.set_current_site(db.DEFAULT_SITE_CODE)

print()
if fails:
    print(f"FAIL: {len(fails)} check(s) failed")
    sys.exit(1)
print("PASS: weekly operations plan")
