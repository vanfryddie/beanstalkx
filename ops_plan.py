"""The weekly operations plan (GalaxyBI "Online Print File EU"), read from
its PDF. Pure: bytes in, rows out — no Flask, no database.

The site plans each week in GalaxyBI and prints it: S&OP volumes, each
department's (IB, OB, DA, VRET, CRET) units a weekday — what the plan staffs
for (Week Capacity) and what it expects to arrive (Assignments) — and the
rate it plans every process path at, beside what each path actually did.
A manager can upload one a week and earlier weeks too (10 Dec, SCN2's wk49).

Every page is the same shape: a title, a header of week-start dates (with,
on the rate pages, a row saying which columns are actuals, averages or the
forecast), then rows of a label and one figure a column. Continuation
pages repeat neither title nor header. So the reader is one grid reader,
not one per section, and a section it has never seen is still stored.
"""

import io
import re
from datetime import date, timedelta

WEEKDAYS = ("SUNDAY", "MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY")
# Labels that are a row under the group named on the line where it first
# appears: "Week Capacity SUNDAY 54 67 …" and then "MONDAY …".
SUBKEYS = WEEKDAYS + ("Forecast Value", "Prior S&OP", "Delta vs. Prior S&OP", "% Delta")
# The departments whose weekday rows the forecast reads, as titled in the
# plan; "IB" and "OB" alone are the detailed pages behind the HQ ones.
DEPARTMENT_SECTIONS = {"IB HQ": "IB", "OB HQ": "OB", "DA HQ": "DA", "VRET HQ": "VRET", "CRET HQ": "CRET"}
RATE_SECTION = "Undiluted Rates by Path"
# Rows on the rate pages that close a department's paths, in page order:
# every path above "IB Total" is inbound, and so on.
SIDE_TOTALS = (("IB Total", "IB"), ("DA Bldg to Bldg Transfer TOTAL", "DA"), ("OB TOTAL", "OB"),
               ("Customer Returns - Total", "CRET"), ("Vendor Returns - Total", "VRET"))

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NUMBER = re.compile(r"^-?(\d[\d,]*)?(\.\d+)?%?$")


class PlanError(ValueError):
    """The file is not a weekly plan this reader understands."""


def _number(token):
    """A figure as printed: '-' is empty, '1,234' and '12.4%' and '-.2%'
    are numbers (a percentage kept as printed, 12.4)."""
    if token == "-":
        return None
    if not _NUMBER.match(token) or not any(c.isdigit() for c in token):
        raise ValueError(token)
    return float(token.replace(",", "").rstrip("%"))


def _is_figure(token):
    if token == "-":
        return True
    try:
        _number(token)
        return True
    except ValueError:
        return False


def pdf_text_pages(data):
    """The text of each page. pypdf reads the PDF's own text layer; the
    plan is printed from a report, so there is one and nothing is guessed
    from pixels."""
    try:
        from pypdf import PdfReader
    except ImportError as e:  # pragma: no cover - requirements.txt carries it
        raise PlanError("the PDF reader (pypdf) is not installed on this server") from e
    try:
        reader = PdfReader(io.BytesIO(data))
        return [page.extract_text() or "" for page in reader.pages]
    except Exception as e:
        raise PlanError(f"not a readable PDF ({type(e).__name__})") from e


def _kinds(dates, has_actuals, report_date):
    """What each column is. Without an Actual/Forecast row every column
    is the plan. With one, a date that does not move forward from the
    column before is an average (2Wk, 4Wk), and the rest are actual when
    their week had ended by the report's date, else the forecast."""
    out, previous = [], None
    for d in dates:
        if not has_actuals:
            out.append("plan")
        elif previous is not None and d <= previous:
            out.append("avg")
        elif report_date and date.fromisoformat(d) + timedelta(days=7) <= report_date:
            out.append("actual")
        else:
            out.append("plan")
        previous = d if previous is None or d > previous else previous
    return out


def parse_plan_text(pages):
    """Rows from the text of a plan's pages: {'report_name', 'report_date',
    'site', 'plan_week', 'rows': [{section, item, week_start, kind, value}],
    'sections': [...]}. `plan_week` is the Sunday the plan is for: the first
    week its own (not actual) columns cover."""
    meta = {"report_name": None, "report_date": None, "site": None}
    rows, sections = [], []
    section = dates = kinds = None
    group = None
    plan_week = None
    for text in pages:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        i = 0
        # A titled page: the title, then "Value …" and the header rows.
        if len(lines) > 1 and lines[1].startswith("Value"):
            section, group = lines[0], None
            sections.append(section)
            has_actuals = False
            i = 2
            dates = None
            while i < len(lines):
                tokens = lines[i].split()
                if tokens and all(_DATE.match(t) for t in tokens):
                    dates = tokens
                    i += 1
                    # The week-number row under the dates.
                    if i < len(lines) and all(t.isdigit() for t in lines[i].split()):
                        i += 1
                    break
                if "Actual" in tokens or "Forecast" in tokens:
                    has_actuals = "Actual" in tokens
                i += 1
            if not dates:
                section = None
                continue
            kinds = _kinds(dates, has_actuals, meta["report_date"])
            if plan_week is None and not has_actuals:
                plan_week = dates[0]
        for line in lines[i:]:
            if line.startswith("Report Name"):
                meta["report_name"] = line.split(":", 1)[1].strip()
                continue
            if line.startswith("Report Date"):
                try:
                    meta["report_date"] = date.fromisoformat(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
                continue
            if line.startswith("Site") and ":" in line:
                meta["site"] = line.split(":", 1)[1].strip()
                continue
            if not section or not dates:
                continue
            tokens = line.split()
            n = len(dates)
            if len(tokens) <= n or not all(_is_figure(t) for t in tokens[-n:]):
                continue
            label = " ".join(tokens[:-n])
            # The rate pages print a "Pack Type" column, always "Units".
            if label.endswith(" Units"):
                label = label[: -len(" Units")]
            item = label
            # Longest first: "Delta vs. Prior S&OP" also ends in "Prior S&OP",
            # and matched on that would start a group called "Delta vs.".
            for key in sorted(SUBKEYS, key=len, reverse=True):
                if label == key or label.endswith(" " + key):
                    head = label[: -len(key)].strip()
                    if head:
                        group = head
                    item = f"{group} / {key}" if group else key
                    break
            else:
                if label != "Total Capacity":
                    group = None
                elif group:
                    item = f"{group} / Total Capacity"
            for d, kind, token in zip(dates, kinds, tokens[-n:]):
                value = _number(token)
                if value is not None:
                    rows.append({"section": section, "item": item, "week_start": d, "kind": kind,
                                 "value": value})
    if not rows:
        raise PlanError("no plan tables found: is this a GalaxyBI weekly plan print?")
    if plan_week is None:
        raise PlanError("could not tell which week the plan is for")
    # Two rows for one cell (a label printed twice in a section) keep the
    # first, so the stored plan has one figure a cell.
    seen, unique = set(), []
    for r in rows:
        key = (r["section"], r["item"], r["week_start"], r["kind"])
        if key not in seen:
            seen.add(key)
            unique.append(r)
    return dict(meta, report_date=meta["report_date"].isoformat() if meta["report_date"] else None,
                plan_week=plan_week, rows=unique, sections=sections)


def parse_plan_pdf(data):
    return parse_plan_text(pdf_text_pages(data))


# -- reading stored plans ----------------------------------------------------

# FCLM's process names where the plan prints the same path another way.
PATH_ALIASES = {"chuting": "packchuting", "sortflow": "flowsort", "fluidload": "transferoutfluidload"}


def path_key(name):
    """A path's name as a key on which the plan's and FCLM's names meet:
    letters and digits, a trailing " - Total" dropped, each word without
    a plural s ("Chutings", "V-Returns Pack" and FCLM's "Chuting",
    "V-Return Pack" are one path), and the few printed differently
    aliased."""
    name = re.sub(r"\s*-\s*total$", "", (name or "").strip(), flags=re.I)
    words = re.findall(r"[a-z0-9]+", name.lower())
    key = "".join(w[:-1] if w.endswith("s") and len(w) > 3 and not w.endswith("ss") else w for w in words)
    return PATH_ALIASES.get(key, key)


def path_sides(rows):
    """Which department each rate path belongs to, from its place on the
    rate pages (paths are printed department by department, each closed
    by its total row)."""
    out, start = {}, []
    for r in rows:
        if r["section"] != RATE_SECTION:
            continue
        if not start or start[-1] != r["item"]:
            start.append(r["item"])
    seen, pending = set(), []
    for item in start:
        if item in seen:
            continue
        seen.add(item)
        pending.append(item)
        for total, side in SIDE_TOTALS:
            if item == total:
                for p in pending:
                    out.setdefault(path_key(p), side)
                pending = []
    return out


def choose(plans):
    """For every (section, item, week, kind) the figure from the plan that
    knew most about that week: the plan made for it, else the latest made
    before it. A plan's own week is never taken from a later plan, which
    had seen how it went."""
    best = {}
    # Oldest first, so the latest plan made on or before a week is the
    # one left standing for it.
    for plan in sorted(plans, key=lambda p: p["plan_week"]):
        for r in plan["rows"]:
            if r["kind"] == "plan" and r["week_start"] >= plan["plan_week"]:
                best[(r["section"], r["item"], r["week_start"])] = r["value"]
    return best


def plan_inputs(plans):
    """What the replay reads from the stored plans: each department's
    planned units a day (Assignments, and the Week Capacity the plan
    staffed for), the rate it planned each path at a week, each path's
    department, and which weeks plans were uploaded for."""
    if not plans:
        return None
    chosen = choose(plans)
    days = {}
    rates = {}
    for (section, item, week), value in chosen.items():
        side = DEPARTMENT_SECTIONS.get(section)
        if side and " / " in item:
            group, key = item.split(" / ", 1)
            if key in WEEKDAYS and group in ("Assignments", "Week Capacity"):
                d = (date.fromisoformat(week) + timedelta(days=WEEKDAYS.index(key))).isoformat()
                days.setdefault(side, {}).setdefault(d, {})["assign" if group == "Assignments" else "capacity"] = value
        elif section == RATE_SECTION:
            rates.setdefault(path_key(item), {})[week] = value
    sides = {}
    for plan in sorted(plans, key=lambda p: p["plan_week"]):
        sides.update(path_sides(plan["rows"]))
    actual_rates = {}
    for plan in plans:
        for r in plan["rows"]:
            if r["section"] == RATE_SECTION and r["kind"] == "actual":
                actual_rates.setdefault(path_key(r["item"]), {})[r["week_start"]] = r["value"]
    return {"days": days, "rates": rates, "actual_rates": actual_rates, "sides": sides,
            "weeks": sorted(p["plan_week"] for p in plans)}
