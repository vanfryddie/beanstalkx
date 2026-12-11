"""The weekly operations plan and the quarter review: reading GalaxyBI's PDF
print, storing it per week, and the target per standard a finished
quarter gives (no forecasting: the site has teams for that, 11 Dec).

The plans are invented and printed here as PDFs with the same layout as
SCN2's wk49 (10 Dec): a title page, department pages of weekday rows, and
rate pages whose columns are actuals, averages and the forecast. The
quarter review is tested on a site small enough to work out on paper: Receive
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


# -- 3. The quarter, looked back on ---------------------------------------------------
print("3. The quarter review")
Q_START, Q_END = date(2026, 7, 1), date(2026, 9, 30)


def busy(d):
    """IB's planned units a day in the plans printed for the quarter."""
    return 4_000_000.0 if d.weekday() == 4 else 3_200_000.0


def quarter_world(friday_plan=20000, friday_done=18000, capacity=None, xt_on_friday=0):
    """Q3 2026. Receive owns Stow: 16 veterans at 100 an hour, 10-hour
    shifts. Stow is planned 16,000 a day (the 16 do it) and `friday_plan`
    on Fridays, of which `friday_done` was processed. Pack has 30 people
    and needs 20 for its own work, so 10 can lend. October, after the
    quarter, plans 40,000 a day: a review of Q3 must not see it."""
    plans = [ops_plan.parse_plan_text(ops_plan.pdf_text_pages(plan_pdf(Q_START - timedelta(days=3) + timedelta(weeks=k), busy)))
             for k in (0, 6)]
    plan = ops_plan.plan_inputs(plans)
    plan["paths"] = {"Stow": ["Stow"]}
    hours, roster, cal, pday, aday, streams = [], [], [], [], [], []
    for dept, proc, n in (("Receive", "Stow", 16), ("Pack", "Pack", 30)):
        for i in range(n):
            login = f"zqr_{dept.lower()}{i}"
            roster.append({"employee_login": login, "shift_pattern": "QRV", "shift": "early"})
            hours.append({"employee_login": login, "fclm_mapped": dept, "merged_function": proc,
                          "trained_status": "Trained", "shift_pattern": "QRV", "shift": "early"})
    d = Q_START
    while d <= date(2026, 10, 31):
        ds = d.isoformat()
        cal.append({"shift_code": "QRV", "side": "IB", "shift": "early", "work_date": ds, "hours": 10.0, "pattern": "Day"})
        friday = d.weekday() == 4
        planned = 40000 if d > Q_END else (friday_plan if friday else 16000)
        done = 40000 if d > Q_END else (friday_done if friday else 16000)
        pday.append({"work_date": ds, "shift": "early", "process": "Stow", "department": "Receive", "units": done,
                     "hours": done / 100, "plan_units": planned, "plan_rate": 100})
        streams.append({"work_date": ds, "shift": "early", "process_name": "Stow Line", "function_name": "Stow Each",
                        "process": "Stow", "units": done})
        pday.append({"work_date": ds, "shift": "early", "process": "Pack", "department": "Pack", "units": 20000,
                     "hours": 200, "plan_units": 20000, "plan_rate": 100})
        lent = xt_on_friday if friday else 0
        vet_units = done - lent * 1000
        for i in range(16):
            aday.append({"work_date": ds, "shift": "early", "employee_login": f"zqr_receive{i}", "process": "Stow",
                         "units": vet_units / 16, "hours": vet_units / 16 / 100})
        for i in range(30):
            proc = "Stow" if i < lent else ("Pack" if i < lent + 20 else "Indirect")
            aday.append({"work_date": ds, "shift": "early", "employee_login": f"zqr_pack{i}", "process": proc,
                         "units": 0 if proc == "Indirect" else 1000, "hours": 10})
        d += timedelta(days=1)
    return X.Prepared({"roster": roster, "hours": hours, "calendar": cal, "process_day": pday, "associate_day": aday,
                       "capacity": {"lines": capacity, "share": 85, "streams": streams} if capacity else None,
                       "plan": plan}, today=date(2026, 11, 1), window_weeks=20)


SETTINGS = {"absence_pct": 0}


def review(prep, target):
    path = {"process": "Stow", "shift": "early", "target": target, "source_departments": ["Pack"], "label": "Pack to Stow"}
    return X.quarter_review(prep, [path], Q_START, Q_END, SETTINGS)


check("quarters: Q4 2026 runs Oct 1 to Dec 31, and the finished ones before 11 Dec are Q3, Q2, Q1, Q4 2025",
      X.quarter_of(date(2026, 12, 11))[1:] == (date(2026, 10, 1), date(2026, 12, 31))
      and [q[0] for q in X.last_quarters(date(2026, 12, 11))] == ["2026 Q3", "2026 Q2", "2026 Q1", "2025 Q4"])
prep = quarter_world()
q = review(prep, 20)
r = q["rows"][0]
check("Fridays planned 20,000 against 16 veterans at 100 an hour: short 4 on the busy shifts, 4 cross-trainees cover it",
      r["pool_planned"] == 4 and r["short_busy"] == 4 and r["short_days"] == 13, r)
check("on the work processed (18,000) it would be 2, and that is said beside it",
      r["pool_processed"] == 2 and "On the work processed alone it would be 2" in r["reason"], r["reason"])
check("a target of 20 is lowered to 4: more puts cross-trainees on veterans' work",
      r["verdict"] == "decrease" and r["recommended"] == 4 and "lower it to 4" in r["reason"], r["reason"])
check("the review covers the quarter only: October's 40,000 a day is not in it",
      q["start"] == "2026-07-01" and q["end"] == "2026-09-30" and r["days"] == 92 and q["days_with_volume"] == 92,
      (r["days"], q["days_with_volume"]))
check("a target of 3, within the band of 4, is kept", review(prep, 3)["rows"][0]["verdict"] == "keep")
low = review(prep, 1)["rows"][0]
check("a target of 1 is raised to 4, and says the busy shifts were short",
      low["verdict"] == "increase" and low["recommended"] == 4 and "raise it to 4" in low["reason"], low["reason"])
check("the veteran share comes with it", r["veteran_share"] == 1.0 and "veteran share 100%" in r["reason"])
mixed = review(quarter_world(xt_on_friday=2), 20)["rows"][0]
check("cross-trainees on Stow lower the veteran share it reports", mixed["veteran_share"] < 1.0, mixed["veteran_share"])
calm = review(quarter_world(friday_plan=16000, friday_done=16000), 6)["rows"][0]
check("a quarter the veterans covered every shift: no cross-trainees for volume, the target comes down to 0",
      calm["pool_planned"] == 0 and calm["verdict"] == "decrease" and "covered absence, not volume" in calm["reason"],
      calm)
capped = review(quarter_world(friday_plan=30000, capacity=X.parse_capacity("Stow Line / Stow Each = 1800")[0]), 20)["rows"][0]
check("a Friday the machines capped asks only for the work that shipped (18,000: 2, not 14)",
      capped["pool_planned"] == 2, capped)
deps = q["departments"]
check("the weekly plans in the quarter: IB planned beside what its LDIS processes processed",
      deps and deps[0]["department"] == "IB" and deps[0]["processes"] == ["Stow"] and deps[0]["processed"] > 0
      and deps[0]["planned"] > deps[0]["processed"], deps)
none = X.quarter_review(prep, [{"process": "Nothing", "shift": "early", "target": 5, "source_departments": ["Pack"]}],
                        Q_START, Q_END, SETTINGS)["rows"][0]
check("a standard with no volume in the quarter gets no recommendation, and says why",
      none["verdict"] == "no_data" and none["recommended"] is None and none["reason"], none)
check("the replay no longer forecasts: no plan forecast in xt_planning",
      not any(hasattr(X, n) for n in ("plan_forecast", "plan_outlook", "plan_for_cell")))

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
db.delete_ops_plan("2026-11-22")
check("removing a plan removes its figures", [x["plan_week"] for x in db.list_ops_plans()] == ["2026-11-29"])
check("the quarter review's planning data carries the plan",
      db.load_planning_data(with_plan=True)["plan"]["weeks"] == ["2026-11-29"])
check("the week-to-week page's does not: it never reads the plans", db.load_planning_data()["plan"] is None)
db.delete_ops_plan("2026-11-29")
check("and with none stored, nothing", db.load_planning_data(with_plan=True)["plan"] is None)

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
viewer = application.application.test_client()
with viewer.session_transaction() as s:
    s["login"], s["role"], s["auth_source"], s["site"] = "someone", "am", "manual", SITE
resp = viewer.post("/ld-management/cross-training/ops-plan/upload",
                   data={"file": [(_io.BytesIO(plan_pdf(W, busy)), "wk49.pdf")]}, content_type="multipart/form-data")
check("only the L&D tier uploads plans", resp.status_code in (302, 403) and len(db.list_ops_plans()) == 1, resp.status_code)

# The review built through the page, on the scratch site (no FCLM there).
db.set_app_setting("xt_quarter_reviews", "{}", "test")
label = X.last_quarters(date.today())[0][0]
resp = c.post("/ld-management/cross-training/model/quarter-review", data={"quarter": label}, follow_redirects=True)
stored = application._json_setting("xt_quarter_reviews")
check("a finished quarter's review is built and stored", resp.status_code == 200 and label in stored
      and stored[label]["built_by"] == "admin", list(stored))
check("and says how many of its days FCLM covers", f"{label} reviewed on 0 days of FCLM" in resp.get_data(as_text=True))
resp = c.post("/ld-management/cross-training/model/quarter-review", data={"quarter": "2099 Q1"}, follow_redirects=True)
check("a quarter not yet finished is refused", "Choose a quarter that has finished" in resp.get_data(as_text=True))
resp = viewer.post("/ld-management/cross-training/model/quarter-review", data={"quarter": label})
check("only managers of the standards build one", resp.status_code in (302, 403), resp.status_code)
stored[label]["rows"] = [{"process": "Stow", "label": "Pack to Stow", "shift": "early", "target": 20, "recommended": 4,
                          "verdict": "decrease", "pool_processed": 2, "short_days": 13, "days": 92,
                          "veteran_share": 1.0, "reason": "lower it to 4."},
                         {"process": "Nothing", "label": "Nowhere", "shift": "late", "target": 5, "verdict": "no_data",
                          "recommended": None, "days": 0, "reason": "No volume for this process on the quarter's shifts."}]
with application.application.test_request_context():
    out = application.render_template("_xt_quarter_review.html", q={"available": [label], "reviews": [
        dict(stored[label], label=label)]})
check("the panel shows each standard's target, the recommendation and why",
      "Quarter review" in out and "Pack to Stow" in out and "<strong>4</strong> · decrease" in out
      and "lower it to 4." in out, out[:400])
check("and a standard with nothing to judge in the quarter shows why, without breaking the panel",
      "No volume for this process on the quarter" in out)
check("LDOC is told targets rest on history and the site's own plan, never on volume LDIS invents, veterans first",
      "never on volume LDIS invents" in application.LABOUR_STRATEGY and "20 hours in 60 days" in application.LABOUR_STRATEGY
      and "veteran hours always go first" in application.LABOUR_STRATEGY)
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "application.py")).read()
check("and the predict payload carries no volume forecast",
      "units_a_day_next_4_weeks" not in src and "weekly_plan_ahead" not in src)
db.set_app_setting("xt_quarter_reviews", "{}", "test")

for p0 in db.list_ops_plans():
    db.delete_ops_plan(p0["plan_week"])
db.set_current_site(db.DEFAULT_SITE_CODE)

print()
if fails:
    print(f"FAIL: {len(fails)} check(s) failed")
    sys.exit(1)
print("PASS: weekly operations plan")
