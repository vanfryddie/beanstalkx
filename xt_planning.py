"""Cross-training standards: replay past shifts, measure coverage, and
say for every standard whether to keep it, raise it, lower it, train
from a different department, or hire veterans instead.

Pure arithmetic over plain rows — no Flask, no database — for two
reasons. The same code has to run over a site's real tables
(db.load_planning_data) and over the in-memory sample the page can show
before a site has sent its files; and every verdict on the page has to
be reproducible from its inputs in a test, because a recommendation to
change headcount is one a senior will argue with.

The method, in one paragraph, because the page prints it:

    For a standard (process P, shift s, source departments S, target T),
    take every past shift in the window that had P volume. Veterans who
    were in that day produce at the veteran rate for the day's shift
    length. Cross-trainees add what the standard would have given: T of
    them, times the share of their department that was in that day, but
    never more than their department could spare after its own volume.
    The shift meets plan if that covers P's planned units. Coverage is
    the share of replayed shifts that meet plan, and the recommended
    target is the smallest that reaches the bar (95% by default).

What is deliberately not modelled: which individuals were moved (the
replay asks whether enough could have been, not who), learning curves,
and anything that stopped a process for reasons headcount cannot fix.
A shift lost to a conveyor fault reads as a miss here; the bar sitting
at 95% rather than 100% is what absorbs those.
"""
import math
import random
import re
from collections import Counter, defaultdict
from datetime import date, timedelta

SHIFTS = ("early", "late", "night")
WEEKDAY_NAMES = ("Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays", "Sundays")
DEFAULTS = {
    "coverage_bar": 0.95,    # share of replayed shifts that must meet plan
    "band": 1,               # a target within this of the best is "keep"...
    "band_pct": 10.0,        # ...or within this share of the target, if larger
    "absence_pct": 8.0,      # used where absence cannot be measured
    "window_weeks": 8,
    "shift_hours": 9.5,      # where the calendar has no length for a day
    "similar_band": 0.15,    # "comparable" volume for the day plan's history
    # Fewer replayed shifts than this and the evidence is too thin to move
    # a target either way: the current one is kept and the page says why.
    # Eight is one shift a weekday plus one — a week and a bit.
    "min_shifts": 8,
}


def _median(values):
    values = sorted(v for v in values if v)
    if not values:
        return None
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2


def _key(text):
    return (text or "").strip().lower()


class Prepared:
    """The five inputs, indexed once for the replay. Built per request
    (or per sample), never mutated afterwards."""

    def __init__(self, data, today=None, window_weeks=8, shift_hours=9.5):
        self.today = today or date.today()
        self.window_start = (self.today - timedelta(weeks=window_weeks)).isoformat()
        self.window_end = self.today.isoformat()
        self.shift_hours = shift_hours

        # Who: the roster decides who is employed; Hours on Function
        # decides home department and what each person is trained on.
        roster_rows = data.get("roster") or []
        roster = {_key(r["employee_login"]): r for r in roster_rows if _key(r.get("status") or "Active") == "active"}
        self.has_roster = bool(roster_rows)
        self.home, self.code, self.person_shift = {}, {}, {}
        self.trained = defaultdict(set)          # process -> logins
        self.trained_by_shift = defaultdict(set)
        self.process_names = {}
        for row in data.get("hours") or []:
            login = _key(row["employee_login"])
            if self.has_roster and login not in roster:
                continue                         # left, or never on the roster
            if row.get("fclm_mapped") and login not in self.home:
                self.home[login] = row["fclm_mapped"]
            if row.get("shift_pattern") and login not in self.code:
                self.code[login] = row["shift_pattern"]
                self.person_shift[login] = row.get("shift")
            process = row.get("merged_function")
            if process:
                self.process_names.setdefault(_key(process), process)
                if row.get("trained_status") == "Trained":
                    key = _key(process)
                    self.trained[key].add(login)
                    self.trained_by_shift[key, row.get("shift")].add(login)
        for login, r in roster.items():
            if r.get("shift_pattern"):
                self.code[login] = r["shift_pattern"]
                self.person_shift[login] = r.get("shift") or self.person_shift.get(login)

        # Each person's home department, normalised once. The replay asked
        # for it per present person, per shift, per standard and per
        # candidate source — nine million calls on a sample site's first
        # load, ten of its twenty-five seconds.
        self.home_key = {login: _key(dept) for login, dept in self.home.items()}

        # People per (department, shift): the population a presence
        # share is measured against.
        self.people = defaultdict(set)
        for login, dept in self.home.items():
            shift = self.person_shift.get(login)
            if shift:
                self.people[(_key(dept), shift)].add(login)
        self.departments = {}
        for dept in self.home.values():
            self.departments.setdefault(_key(dept), dept)

        # When: the shift calendar. A code is scheduled on a day if any
        # side of it has a row; the sides agree on 98% of code-days and
        # a person is on their code whichever side the row is filed under.
        self.scheduled = set()
        self.calendar_codes = set()
        # SSPOT marks some day codes "Central" (a 10:45 start at SCN2).
        # The volume files only know early/late/night, so Central is a
        # re-cut of people, not of processes: a person on a Central code
        # that day is reported under Central in the labour mix.
        self.central = set()
        lengths = defaultdict(list)
        # The dates each code's schedule covers: a date past the end of the
        # loaded export is unknown, not a day off. Read as "off", every day
        # beyond the last SSPOT file showed nobody scheduled.
        self.calendar_span = {}
        for row in data.get("calendar") or []:
            self.scheduled.add((row["shift_code"], row["work_date"]))
            self.calendar_codes.add(row["shift_code"])
            lo, hi = self.calendar_span.get(row["shift_code"], (row["work_date"], row["work_date"]))
            self.calendar_span[row["shift_code"]] = (min(lo, row["work_date"]), max(hi, row["work_date"]))
            if (row.get("pattern") or "").strip().lower() == "central":
                self.central.add((row["shift_code"], row["work_date"]))
            if row.get("hours") and row.get("shift"):
                lengths[(row["work_date"], row["shift"])].append(row["hours"])
        self.length_by_day = {k: _median(v) for k, v in lengths.items()}

        # What happened: process totals and plan, and who worked where.
        self.pday = {}
        owner_votes = defaultdict(Counter)
        for row in data.get("process_day") or []:
            p = _key(row["process"])
            self.process_names.setdefault(p, row["process"])
            self.pday[(row["work_date"], row["shift"], p)] = row
            if row.get("department"):
                owner_votes[p][row["department"]] += 1
        self.present = defaultdict(set)
        self.work = defaultdict(list)
        self.missing_work_units = set()
        for row in data.get("associate_day") or []:
            if not row.get("hours"):
                continue
            login = _key(row["employee_login"])
            d, s, p = row["work_date"], row["shift"], _key(row["process"])
            self.present[(d, s)].add(login)
            self.work[(d, s, p)].append((login, row.get("units") or 0.0, row["hours"]))
            if row.get("units") is None:
                self.missing_work_units.add((d, s, p, login))
        # Who was in, by home department, and the work by process: what the
        # replay and the rates look up thousands of times, indexed once.
        self.present_by_dept = defaultdict(lambda: defaultdict(set))
        for (d, s), logins in self.present.items():
            for login in logins:
                self.present_by_dept[(d, s)][self.home_key.get(login, "")].add(login)
        self.work_by_process = defaultdict(list)
        for (d, s, p), rows in self.work.items():
            self.work_by_process[p].append((d, s, rows))

        # Which department owns a process: the file says so where it can;
        # otherwise whichever department most of its trained people
        # belong to — the same derivation the Retention tab uses.
        self.owner = {}
        # How each owner was decided, for a manager asking "why is this
        # department the home team here?": the volume data's department,
        # where most of its trained people sit, or a manager's answer.
        self.owner_how = {}
        for p in self.process_names:
            if owner_votes.get(p):
                self.owner[p] = _key(owner_votes[p].most_common(1)[0][0])
                self.owner_how[p] = "volume"
            else:
                homes = Counter(self.home_key[l] for l in self.trained.get(p, ()) if l in self.home)
                self.owner[p] = homes.most_common(1)[0][0] if homes else None
                self.owner_how[p] = "trained" if homes else None
                if self.owner[p]:
                    self.departments.setdefault(self.owner[p], self.owner[p])
        # A manager's answer to "which department owns this process?"
        # wins over both: without an owner every person on a process
        # counts as a cross-trainee and the replay has no veterans.
        for process, dept in (data.get("owner_overrides") or {}).items():
            if process and dept:
                self.owner[_key(process)] = _key(dept)
                self.owner_how[_key(process)] = "answer"
                self.departments.setdefault(_key(dept), dept)
        self.owned = defaultdict(list)
        for p, dept in self.owner.items():
            if dept:
                self.owned[dept].append(p)

        self.days = sorted({(d, s) for (d, s, _p) in self.pday
                            if self.window_start <= d < self.window_end})
        self._rates = {}
        # Lending rules a manager has set ("RSP cannot lend on Mondays"):
        # (department key, shift or "*", weekday). Set once, before any
        # figure is computed; the caches below assume they do not change.
        self.lend_blocks = set()
        for rule in data.get("lend_rules") or []:
            for wd in rule.get("weekdays") or range(7):
                self.lend_blocks.add((_key(rule.get("department")), rule.get("shift") or "*", int(wd)))
        # Shifts a machine capped (10 Dec): (day, shift, process) ->
        # what the line could ship and which lines ran full. Set once,
        # here, so every figure after reads the same capped plan.
        self.capped = {}
        self.capacity_known = set()
        # The lines each process runs on, for the weekly plan's forecast:
        # a day the plan asks more of a line than it can take is capped
        # there too.
        self.capacity_lines = []
        self.capacity_share = CAPACITY_SHARE
        self.lines_of = defaultdict(set)
        self._mark_capacity(data.get("capacity"))
        # The weekly operations plans uploaded (ops_plan.plan_inputs),
        # or None.
        self.plan = data.get("plan")

    def _mark_capacity(self, capacity):
        """Where a process ran on machines that were at capacity, the
        work there was to do is what shipped: more people would not have
        moved more through the line. SCN2 shipped peak at the pack lines'
        maximum with every target unmet, and the replay read each shift
        that fell short of plan as too few people (10 Dec).

        A line is full on a shift when the units through its FCLM
        streams reach `share` of its maximum an hour over the shift's
        hours (the lines stop for breaks, so never all of it). A process
        is capped when full lines carried most of its units
        (CAPPED_UNITS_SHARE): a process also worked off the machines
        could still have moved more there. Its plan becomes what
        shipped, so the shift is met, and the row says why."""
        lines = (capacity or {}).get("lines") or []
        rows = (capacity or {}).get("streams") or []
        if not lines or not rows:
            return
        share = (capacity.get("share") or CAPACITY_SHARE * 100) / 100.0
        self.capacity_lines, self.capacity_share = lines, share
        line_of = {stream: i for i, line in enumerate(lines) for stream in line["streams"]}
        through = defaultdict(float)
        by_process = defaultdict(lambda: defaultdict(float))
        for r in rows:
            i = line_of.get((_name_key(r.get("process_name")), _name_key(r.get("function_name"))))
            units = r.get("units") or 0.0
            if i is not None:
                through[(r["work_date"], r["shift"], i)] += units
                if r.get("process"):
                    self.capacity_known.add(_key(r["process"]))
                    self.lines_of[_key(r["process"])].add(i)
            if r.get("process"):
                by_process[(r["work_date"], r["shift"], _key(r["process"]))][i] += units
        for (d, s, p), split in by_process.items():
            row = self.pday.get((d, s, p))
            total = sum(split.values())
            if not row or not total:
                continue
            length = self.length(d, s)
            full = [i for i in split if i is not None
                    and through[(d, s, i)] >= share * lines[i]["tph"] * length - 1e-9]
            if sum(split[i] for i in full) < CAPPED_UNITS_SHARE * total:
                continue
            info = {"lines": [lines[i]["label"] for i in full],
                    "capacity_units": round(sum(lines[i]["tph"] for i in full) * length),
                    "plan_units": row.get("plan_units")}
            self.capped[(d, s, p)] = info
            # A copy: the rows may be shared with a cached sample or the
            # loaded data, which must stay as read.
            capped = dict(row, capped=info)
            if row.get("plan_units") and row.get("units") is not None:
                capped["plan_units"] = min(row["plan_units"], row["units"])
            self.pday[(d, s, p)] = capped

    # -- small lookups ----------------------------------------------------

    def length(self, day, shift):
        return self.length_by_day.get((day, shift)) or self.shift_hours

    def is_scheduled(self, login, day):
        """True, False, or None when the calendar cannot say: the person's
        code is not in it, or the date is outside the dates it covers for
        that code. Unknown is reported, never guessed."""
        code = self.code.get(login)
        if not code or code not in self.calendar_codes:
            return None
        day = day.isoformat() if isinstance(day, date) else day
        lo, hi = self.calendar_span[code]
        if not lo <= day <= hi:
            return None
        return (code, day) in self.scheduled

    def rate(self, process, group):
        """Units an hour on a process over the window, for a group:
        'vet' (home department owns it), 'xt' (everyone else), or one
        department's key. Returns (rate, hours it rests on)."""
        cache_key = (process, group)
        if cache_key in self._rates:
            return self._rates[cache_key]
        owner = self.owner.get(process)
        units = hours = 0.0
        for d, s, rows in self.work_by_process.get(process, ()):
            if not (self.window_start <= d < self.window_end):
                continue
            for login, u, h in rows:
                home = self.home_key.get(login, "")
                if group == "vet" and home != owner:
                    continue
                if group == "xt" and (home == owner or not home):
                    continue
                if group not in ("vet", "xt", "all") and home != group:
                    continue
                units += u
                hours += h
        result = (round(units / hours, 1) if hours else None, round(hours, 1))
        self._rates[cache_key] = result
        return result

    def plan_rate(self, process, row=None):
        """The rate a day's demand is converted to hours at: the day's own
        plan, else the plan the process usually carries, else what
        veterans actually do, else anyone."""
        if row and row.get("plan_rate"):
            return row["plan_rate"]
        cache = self.__dict__.setdefault("_usual_plan", {})
        if process not in cache:
            cache[process] = _median([r.get("plan_rate") for (d, s, p), r in self.pday.items()
                                      if p == process and r.get("plan_rate")])
        return cache[process] or self.rate(process, "vet")[0] or self.rate(process, "all")[0]

    @staticmethod
    def demand(row):
        return (row.get("plan_units") or row.get("units") or 0.0) if row else 0.0

    def blocked(self, dept, shift, day):
        """Whether a rule says this department does not lend on this
        shift and weekday."""
        if not self.lend_blocks:
            return False
        wd = (date.fromisoformat(day) if isinstance(day, str) else day).weekday()
        return (dept, shift, wd) in self.lend_blocks or (dept, "*", wd) in self.lend_blocks

    def dept_spare(self, dept, day, shift):
        """People a department had in, less the people its own processes
        needed that day. Negative means it was short itself; a rule that
        it does not lend that day caps it at nothing to spare."""
        key = ("spare", dept, day, shift)
        if key not in self._rates:
            spare = self._dept_spare(dept, day, shift)
            self._rates[key] = min(spare, 0.0) if self.blocked(dept, shift, day) else spare
        return self._rates[key]

    def _dept_spare(self, dept, day, shift):
        present = len(self.present_by_dept.get((day, shift), {}).get(dept, ()))
        need_hours = 0.0
        for p in self.owned.get(dept, ()):
            row = self.pday.get((day, shift, p))
            rate = self.plan_rate(p, row)
            if row and rate:
                need_hours += self.demand(row) / rate
        return present - need_hours / self.length(day, shift)

    def presence_share(self, dept, day, shift):
        key = ("share", dept, day, shift)
        if key not in self._rates:
            self._rates[key] = self._presence_share(dept, day, shift)
        return self._rates[key]

    def _presence_share(self, dept, day, shift):
        population = self.people.get((dept, shift)) or set()
        if not population:
            return 0.0
        return len(population & self.present.get((day, shift), set())) / len(population)


# -- the replay -------------------------------------------------------------

def _replay_days(prep, process, shift, sources, vet_rate, xt_rates, keep_day=None):
    """Everything about each past shift that does not depend on the
    target, computed once so the coverage curve is cheap."""
    owner = prep.owner.get(process)
    days = []
    for d, s in prep.days:
        if s != shift or (keep_day and not keep_day(d)):
            continue
        row = prep.pday.get((d, s, process))
        demand = prep.demand(row)
        if not demand:
            continue
        length = prep.length(d, s)
        # No owner, no veterans: people with no home department are not
        # the owner's, however blank both are.
        in_from_owner = prep.present_by_dept.get((d, s), {}).get(owner, set()) if owner else set()
        trained = prep.trained.get(process)
        vets = len(in_from_owner & trained) if trained else len(in_from_owner)
        # A department that owns several processes (RSP: Pick and Stow)
        # splits its people between them; counting every RSP veteran on
        # Pick and again on Stow would cover both twice over. The split
        # is by each process's share of the department's hours that day.
        own_hours = {}
        for q in prep.owned.get(owner, ()):
            q_row = prep.pday.get((d, s, q))
            q_rate = prep.plan_rate(q, q_row)
            if q_row and q_rate:
                own_hours[q] = prep.demand(q_row) / q_rate
        if own_hours.get(process) and sum(own_hours.values()):
            vets = vets * own_hours[process] / sum(own_hours.values())
        actual_rate = (row["units"] / row["hours"]) if row.get("units") and row.get("hours") else None
        # Missed means the planned volume was not done. A shift that did its
        # volume under the planned rate is not a miss: the plan is context,
        # and a stale one made every shift a miss (3 Dec).
        missed = bool(row.get("plan_units") and (row.get("units") or 0) < row["plan_units"] * 0.999)
        xt_working = Counter(prep.home_key.get(l, "") for l, _u, h in prep.work.get((d, s, process), ())
                             if h and prep.home_key.get(l, "") != owner)
        days.append({
            "day": d, "demand": demand, "length": length,
            "owner_share": prep.presence_share(owner, d, s),
            "vet_output": vets * length * (vet_rate or 0.0), "vets": vets,
            "share": {S: prep.presence_share(S, d, s) for S in sources},
            "spare": {S: prep.dept_spare(S, d, s) for S in sources},
            "rate": xt_rates, "missed": missed,
            "xt_working": sum(xt_working.values()), "xt_by_dept": xt_working,
        })
    return days


def _meets(day, target, weights, extra_vets=0, owner_share=0.0, vet_rate=0.0):
    output = day["vet_output"] + extra_vets * owner_share * day["length"] * vet_rate
    for S, w in weights.items():
        lend = min(target * w * day["share"][S], max(0.0, day["spare"][S]))
        output += lend * day["length"] * (day["rate"].get(S) or 0.0)
    return output >= day["demand"]


def _coverage(days, target, weights, **extra):
    if not days:
        return None
    return sum(1 for d in days if _meets(d, target, weights, **extra)) / len(days)


def _min_target(days, weights, cap, bar):
    """Smallest target reaching the bar, or None if even `cap` does not.
    Coverage never falls as the target rises, so the first hit is it."""
    top = _coverage(days, cap, weights)
    if top is None or top < bar:
        return None, top
    low, high = 0, cap
    while low < high:
        mid = (low + high) // 2
        if _coverage(days, mid, weights) >= bar:
            high = mid
        else:
            low = mid + 1
    return low, _coverage(days, low, weights)


def _days(prep, process, shift, sources, vet_rate, rates, scenario, keep_day=None):
    if scenario is None:
        return _replay_days(prep, process, shift, sources, vet_rate, rates, keep_day)
    return scenario_days(prep, process, shift, sources, vet_rate, rates, scenario)


# -- context the arithmetic must respect: seasons and staffing policies --------

# SCN2's own rules, as a manager wrote them: Smart Paper (SP - Auto SLAM)
# is staffed from Pack Singles alone, Rebin and Induct from AFE alone,
# and Ship Dock takes no cross-trainees. Process names are the labour
# tool's SQL job names, as the site asked (1 Dec); AFE is Chutings in
# FCLM's department names. Defaults a site edits, not facts.
DEFAULT_POLICIES = ("SP - Auto SLAM = Pack Singles\nAFE - Rebin = Chutings\nAFE - Induct = Chutings\n"
                    "dept:Ship Dock = home")
# Peak runs from 20 November into the new year. "protect" means no
# cross-training pool is cut while it is on or in the weeks before it.
DEFAULT_SEASONS = "Peak = 11-20 to 01-03 protect"
# The pack lines' maximum an hour, from SCN2's process-path sheet (10 Dec):
# FCLM process / function (the sheet's "PP ID" and "PP Name", which are
# the stream table's names) = units an hour. "+" joins streams that share
# one maximum: Slam At Pack and SmartPaper together run at 6,700.
DEFAULT_CAPACITY = ("Chuting / Scan Verify AFE = 8000\n"
                    "Pack Multis / Pack Merge = 4000\n"
                    "Pack Multis / Scan Verify Large = 4000\n"
                    "Pack Multis / Scan Verify Small = 4000\n"
                    "Pack Singles / Scan Verify Medium = 1900\n"
                    "Pack Singles / Scan Verify Large = 1900\n"
                    "Pack Singles / Scan Verify Small = 1700\n"
                    "Pack Singles / Slam At Pack + Pack - Lev/Autofold / SmartPaper = 6700")
# A line ran full on a shift at this share of its maximum over the shift's
# hours: lines stop for breaks and changeovers, so 100% is never seen.
CAPACITY_SHARE = 0.85
# A process counts as capped when full lines carried this share of its
# units; the rest was worked off the machines, where people still count.
CAPPED_UNITS_SHARE = 0.8


def _name_key(text):
    """FCLM's names for one stream differ in spacing and dashes between
    the sheet, the map and the reports ("Pack-Lev/Autofold", "Pack -
    Lev/Autofold"); compared on letters and digits only."""
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def parse_capacity(text):
    """'Pack Singles / Scan Verify Medium = 1900' into lines of
    {'label', 'tph', 'streams': [(process key, function key)]}. The
    function follows the last '/', so a process named with one
    ('Pack - Lev/Autofold') still reads. Returns the lines and the lines
    that could not be read."""
    lines, bad = [], []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        left, sep, right = line.rpartition("=")
        try:
            tph = float(right.strip().replace(",", "").split()[0])
        except (ValueError, IndexError):
            tph = 0
        streams = []
        for part in left.split("+"):
            process, slash, function = part.rpartition("/")
            if not slash or not _name_key(process) or not _name_key(function):
                streams = []
                break
            streams.append((_name_key(process), _name_key(function)))
        if not sep or not streams or tph <= 0:
            bad.append(line)
            continue
        lines.append({"label": left.strip(), "tph": tph, "streams": streams})
    return lines, bad


def parse_policies(text):
    """'SPP = Pack Singles' / 'Rebin = home' / 'dept:Ship Dock = home'
    into {'process:spp': ['pack singles'], ...}. 'home' (or nothing
    after the =) leaves an empty list, which means the home department
    only. Returns the policies and the lines that could not be read."""
    policies, bad = {}, []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, rest = line.partition("=")
        name = name.strip()
        if not sep or not name:
            bad.append(line)
            continue
        kind = "dept" if name.lower().startswith("dept:") else "process"
        name = name.split(":", 1)[1].strip() if kind == "dept" else name
        allowed = [_key(x) for x in rest.split(",") if _key(x) and _key(x) != "home"]
        policies[f"{kind}:{_key(name)}"] = allowed
    return policies, bad


def policy_rules(text):
    """The policy lines as written, for showing and editing: each with
    what it applies to (a process, or every process of a department) and
    the departments allowed, in the user's own spelling. Unreadable
    lines are kept as they are so an edit never loses them."""
    rules = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, rest = line.partition("=")
        name = name.strip()
        if not sep or not name:
            rules.append({"kind": None, "name": line, "allowed": [], "raw": line})
            continue
        kind = "dept" if name.lower().startswith("dept:") else "process"
        name = name.split(":", 1)[1].strip() if kind == "dept" else name
        allowed = [x.strip() for x in rest.split(",") if x.strip() and x.strip().lower() != "home"]
        rules.append({"kind": kind, "name": name, "allowed": allowed, "raw": line})
    return rules


def format_policy(kind, name, allowed):
    """One rule back into the line parse_policies reads."""
    head = f"dept:{name}" if kind == "dept" else name
    return f"{head} = {', '.join(allowed) if allowed else 'home'}"


def parse_seasons(text):
    """'Peak = 11-20 to 01-03 protect' into [{'name', 'start', 'end',
    'protect'}]. Returns the seasons and the lines that could not be read."""
    seasons, bad = [], []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, _, rest = line.partition("=")
        words = rest.replace(" to ", " ").split()
        try:
            start, end = words[0], words[1]
            for md in (start, end):
                date(2000, int(md[:2]), int(md[3:5]))      # 2000 is a leap year: 02-29 is allowed
            if len(start) != 5 or len(end) != 5:
                raise ValueError
        except (IndexError, ValueError):
            bad.append(line)
            continue
        seasons.append({"name": name.strip() or "Season", "start": start, "end": end,
                        "protect": "protect" in [w.lower() for w in words[2:]]})
    return seasons, bad


def unmatched_policies(prep, policies):
    """Policy names that match no process or department in the data, so
    the page can say a rule is doing nothing rather than let it pass."""
    out = []
    for key, allowed in (policies or {}).items():
        kind, name = key.split(":", 1)
        known = prep.owner if kind == "process" else prep.departments
        if name not in known:
            out.append(key)
        out += [f"dept:{d}" for d in allowed if d not in prep.departments]
    return sorted(set(out))


def season_on(day, seasons):
    """The season a date falls in, if any. Seasons are month-day ranges
    that may cross the new year (Peak: 11-20 to 01-03)."""
    d = date.fromisoformat(day) if isinstance(day, str) else day
    md = d.strftime("%m-%d")
    for season in seasons or []:
        start, end = season.get("start"), season.get("end")
        if not start or not end:
            continue
        inside = start <= md <= end if start <= end else (md >= start or md <= end)
        if inside:
            return season
    return None


def protected_season_near(day, seasons, weeks):
    """A protected season that is on at `day` or starts within `weeks`.
    Cutting a cross-training pool then is cutting it just before it is
    needed most, and rebuilding it costs every head its training hours."""
    d = date.fromisoformat(day) if isinstance(day, str) else day
    for offset in range(0, 7 * weeks + 1, 1):
        season = season_on(d + timedelta(days=offset), seasons)
        if season and season.get("protect"):
            return season
    return None


def rate_breakdown(prep, process):
    """Who works a process over the window, as the replay splits them:
    the owner and how it was decided, veterans, cross-trainees by home
    department, the people themselves, and anyone with no home department
    on record. For a manager asking a question back — "which cross-trainees,
    from where?" — rather than taking a rate gap on trust."""
    process = _key(process)
    owner = prep.owner.get(process)
    groups = defaultdict(lambda: {"units": 0.0, "hours": 0.0, "people": set()})
    people = defaultdict(lambda: {"units": 0.0, "hours": 0.0})
    for d, s, rows in prep.work_by_process.get(process, ()):
        if not (prep.window_start <= d < prep.window_end):
            continue
        for login, u, h in rows:
            home = prep.home_key.get(login, "")
            group = "vet" if home and home == owner else (home or "")
            g = groups[group]
            g["units"] += u
            g["hours"] += h
            g["people"].add(login)
            people[(login, home)]["units"] += u
            people[(login, home)]["hours"] += h
    vet = groups.get("vet")
    vet_rate = round(vet["units"] / vet["hours"], 1) if vet and vet["hours"] else None

    def row(dept, g):
        rate = round(g["units"] / g["hours"], 1) if g["hours"] else None
        return {"department": prep.departments.get(dept, dept) if dept else None, "people": len(g["people"]),
                "hours": round(g["hours"], 1), "rate": rate,
                "pct_of_vet": round(100 * rate / vet_rate) if rate and vet_rate else None}
    return {
        "process": prep.process_names.get(process, process),
        "owner": prep.departments.get(owner, owner) if owner else None,
        "owner_how": prep.owner_how.get(process),
        "vet": row("vet", vet) if vet else None,
        "by_dept": sorted((row(d, g) for d, g in groups.items() if d not in ("vet", "")),
                          key=lambda r: -r["hours"]),
        "no_home": row("", groups[""]) if "" in groups else None,
        # Everyone who worked it, veterans included: a manager asking "who
        # are the five from Ship Dock?" is asking about people, and the
        # replay has each one's hours and units.
        "people": sorted(({"login": login, "department": prep.departments.get(home, home) if home else None,
                           "group": "veteran" if home and home == owner else ("cross-trainee" if home else "no home"),
                           "hours": round(v["hours"], 1), "units": round(v["units"]),
                           "rate": round(v["units"] / v["hours"], 1) if v["hours"] else None,
                           "pct_of_vet": round(100 * v["units"] / v["hours"] / vet_rate)
                           if v["hours"] and vet_rate else None}
                          for (login, home), v in people.items()), key=lambda r: -r["hours"]),
        "window": [prep.window_start, prep.window_end],
    }


def department_xt_index(prep):
    """Each department's people as cross-trainees across every process
    they work outside their own, against that process's veterans: the
    units they made over the units veterans would have made in the same
    hours. Weighted by hours, so a department's few hours on a hard
    process do not outweigh its many on an easy one. Answers "are some
    departments' cross-trainees much better than others'?"."""
    totals = defaultdict(lambda: {"units": 0.0, "expected": 0.0, "hours": 0.0, "processes": set(),
                                  "people": set()})
    for process, entries in prep.work_by_process.items():
        owner = prep.owner.get(process)
        vet_rate = prep.rate(process, "vet")[0]
        if not owner or not vet_rate:
            continue
        for d, s, rows in entries:
            if not (prep.window_start <= d < prep.window_end):
                continue
            for login, u, h in rows:
                home = prep.home_key.get(login, "")
                if not home or home == owner or not h:
                    continue
                t = totals[home]
                t["units"] += u
                t["expected"] += h * vet_rate
                t["hours"] += h
                t["processes"].add(process)
                t["people"].add(login)
    out = [{"department": prep.departments.get(d, d), "hours": round(t["hours"], 1), "people": len(t["people"]),
            "processes": len(t["processes"]),
            "pct_of_vet": round(100 * t["units"] / t["expected"]) if t["expected"] else None}
           for d, t in totals.items() if t["hours"] >= 10]
    return sorted(out, key=lambda r: -(r["pct_of_vet"] or 0))


def day_filter(prep, settings, scenario):
    """Which past days a judgement may draw on. Judged during a season,
    only that season's days (a peak week is not a normal week); judged
    outside one, no season's days. With too few such days in the window
    the filter is dropped, and the evidence says the judgement mixes."""
    seasons = settings.get("seasons") or []
    if scenario is not None or not seasons:
        return None, None
    current = season_on(prep.today, seasons)
    if current:
        keep = lambda d: season_on(d, seasons) is current
        label = f"judged on {current['name']} days only"
    else:
        keep = lambda d: season_on(d, seasons) is None
        label = "season days left out"
    # A week of distinct dates at least: every weekday once.
    if len({d for d, _s in prep.days if keep(d)}) < 7:
        return None, "too few days to separate the season, so it mixes"
    return keep, label


def policy_for(prep, process, settings):
    """The departments allowed to staff a process, if a policy says so:
    by process name, else by its owning department. An empty list means
    its home department only. None means no policy."""
    policies = settings.get("policies") or {}
    owner = prep.owner.get(process)
    process = _key(process)
    allowed = policies.get("process:" + process)
    if allowed is None and owner:
        allowed = policies.get("dept:" + owner)
    if allowed is None:
        return None
    return set(allowed) or ({owner} if owner else set())


def evaluate_cell(prep, process, shift, current_target, sources, settings, scenario=None, explore=True):
    """One process on one shift: the verdict and the evidence for it.
    With a scenario, the days judged are its future days rather than the
    past ones; every rule after that is the same."""
    # The tolerance grows with the target: one person either way is noise
    # on a standard of 5 and on one of 50 alike, but 10% of 50 is not.
    # Learned from outcomes: where recommendations for this process have
    # covered less than the replay predicted, the bar is raised by the
    # shortfall, so the next recommendation leaves that much more room.
    margin = (settings.get("calibration") or {}).get(process, 0.0)
    bar = min(0.995, settings["coverage_bar"] + margin)
    band = max(settings["band"], round(current_target * settings.get("band_pct", 10.0) / 100.0))
    owner = prep.owner.get(process)
    vet_rate = prep.rate(process, "vet")[0] or prep.rate(process, "all")[0]
    xt_all = prep.rate(process, "xt")[0]
    assumed = []

    def xt_rate(S):
        r = prep.rate(process, S)[0]
        if r is None:
            assumed.append(prep.departments.get(S, S))
        return r or xt_all or vet_rate

    allowed = policy_for(prep, process, settings)
    named_all = [_key(S) for S in sources if _key(S)]
    named = [S for S in named_all if S != owner]
    # A standard can name the process's own department: "how many of
    # Chutings' people are trained in AFE - Induct". Those people are its
    # veterans, already in the replay as such, so they lend nothing — but
    # they are who the standard counts. Dropped as a source, a standard
    # whose only allowed source is the home team showed nobody trained and
    # was told to remove itself (1 Dec).
    home_named = bool(owner) and owner in named_all
    if home_named and allowed is not None:
        allowed = set(allowed) | {owner}
    # A source the policy does not allow contributes nobody: the standard
    # can say what it likes, the floor will not staff it that way.
    source_keys = [S for S in named if allowed is None or S in allowed]
    disallowed = [S for S in named if S not in source_keys]
    raw = {S: w for S, w in _weights(sources).items() if S in source_keys}
    weights = {S: w / sum(raw.values()) for S, w in raw.items()} if raw and sum(raw.values()) else raw
    rates = {S: xt_rate(S) for S in source_keys}
    keep_day, season_note = day_filter(prep, settings, scenario)
    days = _days(prep, process, shift, source_keys, vet_rate, rates, scenario, keep_day)
    capped_days = [d["day"] for d in days if (d["day"], shift, process) in prep.capped] if scenario is None else []
    train_hours = (settings.get("train_hours") or {}).get(process) or settings.get("default_train_hours") or 40.0
    hourly = settings.get("hourly_cost") or 0.0
    trained_pool = prep.trained.get(process, set())

    def trained_now(depts):
        return sum(len(trained_pool & prep.people.get((S, shift), set())) for S in depts)

    def new_trainees(target, depts, split=None):
        # Per source, on its share of the target: people trained in a
        # department that gets none of the target train nobody else.
        split = split or {S: 1 / len(depts) for S in depts}
        return sum(max(0, math.ceil(target * split.get(S, 0) - 1e-9) - trained_now([S])) for S in depts)
    cell = {
        "process": prep.process_names.get(process, process), "shift": shift,
        "owner": prep.departments.get(owner, owner), "target": current_target,
        "sources": [prep.departments.get(S, S) for S in source_keys],
        "days": len(days), "vet_rate": vet_rate, "xt_rate": xt_all,
        "basis": "scenario" if scenario is not None else "history",
        "calibration": margin, "bar": bar,
        "policy": sorted(prep.departments.get(d, d) for d in allowed) if allowed is not None else None,
        "home_only": allowed is not None and not (allowed - {owner}) and not home_named,
        "home_standard": home_named and not source_keys,
        "disallowed": [prep.departments.get(S, S) for S in disallowed],
        "season_note": season_note, "train_hours": train_hours, "hourly_cost": hourly,
        "capped_shifts": len(capped_days),
        "capped_lines": sorted({x for d in capped_days for x in prep.capped[(d, shift, process)]["lines"]}),
        "capacity_known": process in prep.capacity_known,
        "trained_now": trained_now(source_keys + ([owner] if home_named else [])),
        "trained_by_source": {prep.departments.get(S, S): trained_now([S])
                              for S in ([owner] if home_named else []) + source_keys},
        "weights": dict(weights),
        "rules": sorted({(prep.departments.get(d, d), wd) for (d, sh, wd) in prep.lend_blocks
                         if d in [_key(x) for x in sources] and sh in (shift, "*")}),
    }
    if not days or not vet_rate:
        cell.update(verdict="no_data", coverage=None,
                    why_missing=("no volume for this process and shift" +
                                 (" in the scenario" if scenario is not None else " in the window"))
                    if not days else "no hours worked on it, so no rate")
        return cell

    cap = sum(len(prep.people.get((S, shift), ())) for S in source_keys)
    coverage = _coverage(days, current_target, weights) if source_keys else _coverage(days, 0, {})
    best, best_cov = _min_target(days, weights, cap, bar) if source_keys else (
        (0, coverage) if coverage >= bar else (None, coverage))
    lend_days = {prep.departments.get(S, S): sum(1 for d in days if d["spare"][S] >= 1)
                 for S in source_keys}
    cell.update(
        coverage=coverage, best=best, best_coverage=best_cov, cap=cap,
        missed=sum(1 for d in days if d["missed"]) if scenario is None else None,
        # In a scenario the floor is the historical peak, not the
        # scenario's own (it has no people yet), and only on decreases.
        peak_xt=max(d["xt_working"] for d in days) if scenario is None else _historical_peak(prep, process, shift),
        lend_days=lend_days, assumed_rates=sorted(set(assumed)),
        curve=[(t, round(_coverage(days, t, weights) or 0, 3))
               for t in range(0, min(cap, max(current_target, best or 0) + 12) + 1)] if source_keys else [],
    )

    # Could another department do it with fewer people trained? Only a
    # department with people on this shift, that is not the owner and
    # not already a source.
    cell["new_at_target"] = new_trainees(current_target, source_keys, weights)
    # The replayed shifts themselves, for the per-shift evidence and the
    # shared-spare check across standards. Never sent to the model.
    cell["_days"] = days
    if cell["home_standard"]:
        # The home team's own depth on its process. Nobody lends, so there is
        # no cross-training target to move; what can be short is the number
        # of its people trained against the standard, and, past that,
        # headcount in the department itself.
        home_trained = trained_now([owner])
        gap = max(0, current_target - home_trained)
        if coverage < bar:
            owner_share = sum(d["owner_share"] for d in days) / len(days)
            for extra in range(1, 400):
                if _coverage(days, 0, {}, extra_vets=extra, owner_share=owner_share, vet_rate=vet_rate) >= bar:
                    cell["hire"] = extra
                    break
        cell.update(verdict="hire" if cell.get("hire") else "keep", alternative=None, new_target=None,
                    home_trained=home_trained, new_trainees=gap, training_hours=gap * train_hours, options=[])
        return cell
    if not explore:
        # A re-check of one proposed target and source: coverage and
        # training are all it needs, not the search for alternatives.
        return cell
    alternative, options = None, []
    for S, population in prep.people.items():
        dept, s = S
        # A current source alone is an alternative too when there are
        # several: "train only from Receive" is a switch worth proposing
        # when RSP, the other source, can never spare anyone.
        if s != shift or dept == owner or not population or (dept in source_keys and len(source_keys) == 1):
            continue
        if allowed is not None and dept not in allowed:
            continue
        alt_rates = {dept: xt_rate(dept)}
        alt_days = _days(prep, process, shift, [dept], vet_rate, alt_rates, scenario, keep_day)
        t, cov = _min_target(alt_days, {dept: 1.0}, len(population), bar)
        lends = sum(1 for d in alt_days if d["spare"][dept] >= 1)
        option = {"department": prep.departments.get(dept, dept), "target": t, "coverage": cov,
                  "lend_days": lends, "trained_now": trained_now([dept]), "people": len(population),
                  "new_trainees": new_trainees(t, [dept]) if t is not None else None,
                  "curve": [(x, round(_coverage(alt_days, x, {dept: 1.0}) or 0, 3))
                            for x in range(max(0, (t or current_target) - 6),
                                           min(len(population), (t or current_target) + 8) + 1)]}
        options.append(option)
        if t is None:
            continue
        # Fewest people to train first: a department that needs more
        # target but already has the people trained is the cheaper switch.
        if alternative is None or (option["new_trainees"], t, -lends) < (
                alternative["new_trainees"], alternative["target"], -alternative["lend_days"]):
            alternative = option
    cell["options"] = sorted(options, key=lambda o: (o["new_trainees"] is None, o["new_trainees"] or 0))

    cur_new = new_trainees(best, source_keys, weights) if best is not None else None
    if cell["home_only"]:
        # By policy only the home team staffs this process: a
        # cross-training standard here should not exist, and a shortfall
        # is a headcount question.
        if coverage < bar:
            owner_share = sum(d["owner_share"] for d in days) / len(days)
            for extra in range(1, 400):
                if _coverage(days, 0, {}, extra_vets=extra, owner_share=owner_share, vet_rate=vet_rate) >= bar:
                    cell["hire"] = extra
                    break
        verdict = "home_only" if (current_target or cell.get("hire")) else "keep"
        cell.update(verdict=verdict, alternative=None, new_target=0 if verdict == "home_only" else None,
                    new_trainees=0, training_hours=0)
        return cell
    if best is None:
        if alternative:
            verdict = "switch"
        else:
            verdict = "hire"
            owner_share = sum(d["owner_share"] for d in days) / len(days)
            for extra in range(1, 400):
                if _coverage(days, cap, weights, extra_vets=extra, owner_share=owner_share,
                             vet_rate=vet_rate) >= bar:
                    cell["hire"] = extra
                    break
    elif coverage < bar:
        # Switch when it means training fewer people, or as many people
        # for a clearly smaller target: each head costs its training hours.
        verdict = ("switch" if alternative and (
            alternative["new_trainees"] < (cur_new or 0)
            or (alternative["new_trainees"] == cur_new and alternative["target"] < best - band))
            else "increase")
    elif max(best, cell["peak_xt"]) < current_target - band:
        # Never below the most cross-trainees the floor actually used on
        # one shift: the replay says fewer would have done, but a target
        # under what was really deployed is one the next peak breaks.
        verdict = "decrease"
        best = max(best, cell["peak_xt"])
        cell["best"], cell["best_coverage"] = best, _coverage(days, best, weights)
    else:
        verdict = "keep"
    season = protected_season_near(scenario["start"] if scenario else prep.today, settings.get("seasons"),
                                   settings.get("protect_weeks", 8)) if settings.get("seasons") else None
    # Judged inside the protected season on its own shifts, the season is
    # the proof rather than the risk: peak shipped with this many trained
    # (10 Dec: SCN2 shipped peak at full capacity 14 short of 30 on SNS,
    # and every target stayed, held). Lowering a target to the people
    # trained now drops nobody's training; it stops training for a gap
    # that cost nothing. Only a cut below them waits for the season.
    proven = (season is not None and scenario is None and keep_day is not None
              and season_on(prep.today, settings.get("seasons")) is season)
    if proven and days:
        cell["season_shifts"] = len(days)
        cell["season_met"] = sum(1 for d in days if not d["missed"])
        # Shifts that missed plan inside the season read as too few people,
        # but at peak the limit is as often the building: capacity, CPT,
        # volume that never arrived. Nothing LDIS holds tells those apart,
        # so the evidence says what would (10 Dec).
        if cell["season_met"] * 2 < len(days) and process not in prep.capacity_known:
            cell["data_needed"] = (
                f"{season['name']} shifts met plan on {cell['season_met']} of {len(days)}. The replay reads the "
                f"misses as too few people; if the building, CPT or volume that did not arrive set the limit "
                f"instead, the plan overstates the work and so does the target. To tell them apart LDIS needs "
                f"the most {cell['process']} could ship on {'an' if shift[:1] in 'aeiou' else 'a'} {shift} shift in {season['name']} (capacity, units "
                f"a shift), or which days were capped.")
    if verdict == "decrease" and proven:
        floor = max(best, cell["trained_now"])
        if floor < current_target - band:
            if floor > best:
                cell["held_from"] = best
            cell["season"], cell["season_proven"] = season["name"], True
            best = floor
            cell["best"], cell["best_coverage"] = best, _coverage(days, best, weights)
        else:
            verdict = "keep"
    elif verdict == "decrease" and season:
        # The replay would cut the pool; the season says it is about to be
        # needed, and rebuilding it after costs every head its training.
        cell["held_from"] = best
        cell["season"] = season["name"]
        verdict = "hold"
    if len(days) < settings.get("min_shifts", DEFAULTS["min_shifts"]) and verdict != "keep":
        # Too few shifts to move a target on: a week of evidence can be one
        # bad Monday. The current target stands, and the page says what
        # the replay would have done with more to go on.
        cell["thin_from"] = verdict
        cell["thin_to"] = best if verdict in ("increase", "decrease") else (
            alternative["target"] if verdict == "switch" and alternative else None)
        verdict = "keep"
    cell["verdict"] = verdict
    cell["alternative"] = alternative if verdict == "switch" else None
    cell["new_target"] = {"increase": best, "decrease": best,
                          "switch": alternative["target"] if alternative else None}.get(verdict)
    if verdict == "switch" and alternative:
        cell["new_trainees"] = alternative["new_trainees"]
    elif verdict == "increase":
        cell["new_trainees"] = cur_new
    else:
        cell["new_trainees"] = 0
    cell["training_hours"] = (cell["new_trainees"] or 0) * train_hours
    return cell


def _weights(sources):
    """How a combined standard's target is split across its sources:
    in proportion to what each was given, equally where unstated."""
    if isinstance(sources, dict):
        total = sum(sources.values()) or len(sources)
        return {_key(k): (v / total if total else 1 / len(sources)) for k, v in sources.items()}
    keys = [_key(s) for s in sources if _key(s)]
    return {k: 1 / len(keys) for k in keys} if keys else {}


# -- why each shift met plan or did not ---------------------------------------

# The site's standard for cross-trainees (3 Dec): 90% of the veterans' rate
# on the same work is good, 80% the least that counts as covering it. The
# workspace (xt_targets) applies the same two numbers.
XT_RATE_GOOD = 0.90
XT_RATE_MIN = 0.80


def shift_diagnosis(prep, cell):
    """Every replayed shift of one standard, and why it met plan or did
    not. A shift misses plan for one of two reasons, and they need
    different answers: too few hours worked (people — what a standard can
    fix), or the hours worked at too low a rate (what more people only
    paper over). Where the rate was low, the driver is the group whose
    hours lost the most units against plan, and whether that group was
    below its own usual rate or simply runs under plan.

    History only: a scenario's shifts have not happened, so there is no
    "why" to give — only whether the replay covers them."""
    process = cell["id"].split("|", 1)[0]
    shift = cell["shift"]
    owner = prep.owner.get(process)
    days = cell.get("_days") or []
    weights = cell.get("weights") or {}
    target = cell["target"]
    recommended = cell.get("new_target") if cell["verdict"] in ("increase", "decrease") else None
    vet_norm, xt_norm = cell.get("vet_rate"), cell.get("xt_rate")
    rows, causes, drivers = [], Counter(), Counter()
    for d in days:
        day = d["day"]
        row = prep.pday.get((day, shift, process)) or {}
        plan_rate = prep.plan_rate(process, row)
        plan_units = row.get("plan_units")
        units, hours = row.get("units") or 0.0, row.get("hours") or 0.0
        groups = {"vet": [0.0, 0.0], "xt": [0.0, 0.0]}
        for login, u, h in prep.work.get((day, shift, process), ()):
            home = prep.home_key.get(login, "")
            g = groups["vet"] if home and home == owner else groups["xt"]
            g[0] += u
            g[1] += h
        rate = units / hours if hours else None
        vet_rate = groups["vet"][0] / groups["vet"][1] if groups["vet"][1] else None
        xt_rate = groups["xt"][0] / groups["xt"][1] if groups["xt"][1] else None
        # The pace the shift is judged at is the veterans' usual one on this
        # process; the plan only where they have none. Cross-trainees are
        # expected at XT_RATE_MIN of it: below that, their hours lose units
        # to rate; at or above it, they do not (the site's standard, 3 Dec).
        ref = vet_norm or plan_rate
        expected = (groups["vet"][1] * ref + groups["xt"][1] * ref * XT_RATE_MIN) if ref else 0.0
        # The units a shift fell short by split exactly in two: lost to rate
        # (hours worked under those paces) and lost to hours (the people it
        # did not have). Three quarters or more of one is the cause;
        # otherwise it was both.
        shortfall = max(0.0, (plan_units or 0.0) - units)
        rate_part = min(shortfall, max(0.0, expected - units)) if ref else 0.0
        hours_part = shortfall - rate_part
        # The hours short, at the pace the shift's own mix of people ran.
        pace = rate or ref
        needed = (hours + hours_part / pace) if plan_units and pace else None
        short_hours = hours_part > 0
        rate_low = rate_part > 0
        cause = driver = driver_detail = None
        if d["missed"]:
            gap = hours_part + rate_part
            if not gap:
                cause = "unclear"
            elif hours_part >= 0.75 * gap:
                cause = "people"
            elif rate_part >= 0.75 * gap:
                cause = "rate"
            else:
                cause = "both"
            causes[cause] += 1
        if cause in ("rate", "both"):
            lost = {"vet": max(0.0, groups["vet"][1] * ref - groups["vet"][0]),
                    "xt": max(0.0, groups["xt"][1] * ref * XT_RATE_MIN - groups["xt"][0])}
            driver = "veterans" if lost["vet"] >= lost["xt"] else "cross-trainees"
            g_rate, g_norm = (vet_rate, vet_norm) if driver == "veterans" else (xt_rate, xt_norm)
            # Below their own usual rate is a bad day. Cross-trainees at their
            # usual rate but under the minimum share of the veterans' is a
            # standing gap, which more of them makes worse, not better.
            driver_detail = ("below their usual rate" if g_rate and g_norm and g_rate < g_norm * 0.95
                             else f"at their usual rate, under {XT_RATE_MIN:.0%} of the veterans'")
            drivers[(driver, driver_detail)] += 1
        lend = {prep.departments.get(S, S): round(min(target * w * d["share"][S], max(0.0, d["spare"][S])), 1)
                for S, w in weights.items()}
        rows.append({
            "day": day, "weekday": date.fromisoformat(day).strftime("%a"),
            "plan_units": plan_units, "units": units, "hours": round(hours, 1), "needed_hours":
            round(needed, 1) if needed else None, "people_short": round((needed - hours) / d["length"], 1)
            if short_hours and needed else 0, "units_short_people": round(hours_part), "units_short_rate": round(rate_part),
            "plan_rate": round(plan_rate, 1) if plan_rate else None, "ref_rate": round(ref, 1) if ref else None,
            "rate": round(rate, 1) if rate else None,
            "vet_hours": round(groups["vet"][1], 1), "vet_rate": round(vet_rate, 1) if vet_rate else None,
            "xt_hours": round(groups["xt"][1], 1), "xt_rate": round(xt_rate, 1) if xt_rate else None,
            "vets_in": round(d["vets"], 1), "xt_working": d["xt_working"],
            "met": not d["missed"], "cause": cause, "driver": driver, "driver_detail": driver_detail,
            "lend": lend, "spare": {prep.departments.get(S, S): round(d["spare"][S], 1) for S in weights},
            "covered_now": _meets(d, target, weights),
            "covered_recommended": _meets(d, recommended, weights) if recommended is not None else None,
        })
    missed = [r for r in rows if not r["met"]]
    fixable = sum(1 for r in missed if r["cause"] in ("people", "both") and r["covered_recommended"])
    return {"rows": rows, "n": len(rows), "met": len(rows) - len(missed), "missed": len(missed),
            "causes": dict(causes), "drivers": [{"driver": k[0], "detail": k[1], "n": n}
                                                 for k, n in drivers.most_common()],
            "fixable_by_recommendation": fixable if recommended is not None else None,
            "vet_norm": vet_norm, "xt_norm": xt_norm}


# Half or more of the missed shifts lost to rate (a shift short of both
# counts half) and an increase is not the answer.
RATE_SHARE_LIMIT = 0.5


def _donor_check(cell):
    """A standard that covers its shifts only while it has its source
    departments' spare people to itself is not covered: shared with the
    other standards that draw on the same people that day, it falls below
    the bar. The verdict says so instead of "keep" — with the target kept,
    because which standard should give way is a manager's call (the
    lending-priority question), and the cheapest other source to turn to."""
    shared = cell.get("shared_coverage")
    if shared is None or cell["verdict"] not in ("keep", "hold", "decrease") \
            or shared >= cell["bar"] - 1e-9 or (cell.get("coverage") or 0) < cell["bar"] - 1e-9:
        return
    options = [o for o in cell.get("options") or [] if o.get("target") is not None]
    way_out = min(options, key=lambda o: (o["new_trainees"], o["target"]), default=None)
    cell.update(donor_from=cell["verdict"], way_out=way_out, verdict="conflict", new_target=None,
                new_trainees=0, training_hours=0)


def _rate_check(cell):
    """An increase proposed for shifts that were lost to rate, not to
    people, buys headcount to make up for a rate gap: at the cross-trainee
    rate it takes many more people than the hours missing, every one of
    them trained, and the gap is still there. Where half or more of the
    misses were rate, the target is kept and the verdict says to fix the
    rate first; the evidence keeps what the increase would have cost."""
    diag = cell.get("diagnosis")
    if cell["verdict"] != "increase" or not diag or not diag["missed"]:
        return
    c = diag["causes"]
    share = (c.get("rate", 0) + 0.5 * c.get("both", 0)) / diag["missed"]
    if share < RATE_SHARE_LIMIT:
        return
    cell.update(rate_from=cell["new_target"], rate_share=share,
                rate_training_hours=cell.get("training_hours") or 0,
                verdict="fix_rate", new_target=None, new_trainees=0, training_hours=0)


def diagnosis_lines(diag):
    """The per-shift findings in sentences, for the evidence and the model."""
    if not diag or not diag["n"]:
        return []
    lines = [f"Of {diag['n']} {'past shifts in the window' if diag.get('past') else 'replayed shifts'}, "
             f"{diag['met']} met plan and {diag['missed']} did not."]
    c = diag["causes"]
    if diag["missed"]:
        parts = []
        if c.get("people"):
            parts.append(f"{c['people']} for want of hours (too few people)")
        if c.get("rate"):
            parts.append(f"{c['rate']} with enough hours but too low a rate")
        if c.get("both"):
            parts.append(f"{c['both']} short of both")
        if c.get("unclear"):
            parts.append(f"{c['unclear']} with no planned units or rate to measure against")
        lines.append("Missed: " + "; ".join(parts) + ".")
    for d in diag["drivers"]:
        lines.append(f"On {d['n']} of the low-rate shifts the units were lost mostly by {d['driver']}, "
                     f"{d['detail']}.")
    if c.get("rate") and not c.get("people"):
        lines.append("More cross-trainees would not have fixed these shifts by themselves: the hours were there.")
    if diag.get("fixable_by_recommendation") is not None and (c.get("people") or c.get("both")):
        lines.append(f"The recommended target covers {diag['fixable_by_recommendation']} of the "
                     f"{c.get('people', 0) + c.get('both', 0)} shifts that were short of people.")
    return lines


# -- rates, per process -------------------------------------------------------

def rate_table(prep, min_hours=8.0):
    """Units an hour on each process over the window: veterans (its owning
    department) against cross-trainees (everyone else with a home
    department), with the hours each rests on, by shift, and the
    cross-trainees by their home department. A rate on fewer than
    `min_hours` hours is shown as too thin rather than as a number."""
    acc = defaultdict(lambda: [0.0, 0.0])
    for (d, s, p), rows in prep.work.items():
        if not (prep.window_start <= d < prep.window_end):
            continue
        owner = prep.owner.get(p)
        for login, u, h in rows:
            home = prep.home_key.get(login, "")
            if not home:
                continue
            group = "vet" if home == owner else "xt"
            for key in ((p, group, None), (p, group, s), (p, "dept:" + home, None)):
                acc[key][0] += u
                acc[key][1] += h

    def rate(key):
        units, hours = acc.get(key, (0.0, 0.0))
        return {"rate": round(units / hours, 1) if hours >= min_hours else None, "hours": round(hours, 1)}
    rows = []
    for p in sorted({k[0] for k in acc}, key=lambda x: prep.process_names.get(x, x).lower()):
        vet, xt = rate((p, "vet", None)), rate((p, "xt", None))
        if not vet["hours"] and not xt["hours"]:
            continue
        plan = prep.plan_rate(p)
        rows.append({
            "process": prep.process_names.get(p, p), "key": p,
            "owner": prep.departments.get(prep.owner.get(p), prep.owner.get(p)),
            "vet": vet, "xt": xt, "plan_rate": round(plan, 1) if plan else None,
            "xt_vs_vet": round((xt["rate"] / vet["rate"] - 1) * 100) if vet["rate"] and xt["rate"] else None,
            "shifts": [{"shift": s, "vet": rate((p, "vet", s)), "xt": rate((p, "xt", s))} for s in SHIFTS
                       if acc.get((p, "vet", s)) or acc.get((p, "xt", s))],
            "by_department": sorted(({"department": prep.departments.get(k[1][5:], k[1][5:]), **rate(k)}
                                     for k in acc if k[0] == p and k[1].startswith("dept:")
                                     and k[1][5:] != prep.owner.get(p)), key=lambda r: -r["hours"]),
        })
    top = max([r["vet"]["rate"] or 0 for r in rows] + [r["xt"]["rate"] or 0 for r in rows] + [1])
    return {"rows": rows, "top": top, "window": (prep.window_start, prep.window_end), "min_hours": min_hours}


# -- standards that draw on the same people ------------------------------------

def _shared_contention(prep, results, settings):
    """Each standard is replayed as if its source departments' spare
    people were all its own. Where two standards draw on the same
    department on the same shift and day, together they can ask for more
    than it had spare — the replay then counts the same people twice.

    This shares the spare out on those days and replays each standard
    again: pro rata to what each asked for, or, where a manager has said
    which comes first (an answered question), in that order. It does not
    change verdicts — which standard should give way is a decision, not
    arithmetic — but it reports, per standard, on how many shifts it was
    contended and what its coverage is when the people are shared."""
    priority = settings.get("lend_priority") or {}
    # A replayed shift is its date and the past day it was played against.
    # A scenario plays each future day against several past same weekdays,
    # all carrying the same date; keyed by the date alone, a standard
    # contended with its own replays and every one of them took the last
    # one's share, so shared coverage on a scenario fell to a few percent.
    claims = defaultdict(lambda: defaultdict(list))      # (dept, shift) -> shift key -> [(cell, d, ask)]
    for cell in results:
        weights = cell.get("weights") or {}
        if cell["verdict"] == "no_data" or not weights:
            continue
        for d in cell.get("_days") or []:
            for S, w in weights.items():
                ask = cell["target"] * w * d["share"][S]
                if ask > 0:
                    claims[(S, cell["shift"])][(d["day"], d.get("as_on"))].append((cell, d, ask))
    lend_override = defaultdict(dict)                    # id(cell) -> (day, dept) -> lend
    contended = defaultdict(lambda: defaultdict(set))    # id(cell) -> dept -> days
    rivals = defaultdict(lambda: defaultdict(set))
    for (S, shift), by_day in claims.items():
        order = [_key(x) for x in priority.get(f"{S}|{shift}", [])]
        for day, asks in by_day.items():
            if len(asks) < 2:
                continue
            spare = max(0.0, asks[0][1]["spare"][S])
            if sum(min(a, spare) for _c, _d, a in asks) <= spare + 1e-9:
                continue
            ranked = sorted(asks, key=lambda x: order.index(x[0]["id"].split("|")[0])
                            if x[0]["id"].split("|")[0] in order else len(order))
            first = [x for x in ranked if x[0]["id"].split("|")[0] in order]
            rest = [x for x in ranked if x[0]["id"].split("|")[0] not in order]
            left = spare
            for c, _d, a in first:
                give = min(a, left)
                lend_override[id(c)][(day, S)] = give
                left -= give
            total = sum(a for _c, _d, a in rest)
            for c, _d, a in rest:
                lend_override[id(c)][(day, S)] = min(a, left * a / total) if total else 0.0
            for c, _d, _a in asks:
                contended[id(c)][S].add(day)
                rivals[id(c)][S].update(o["process"] for o, _d2, _a2 in asks if o is not c)
    for cell in results:
        if id(cell) not in contended:
            continue
        weights = cell["weights"]
        met = 0
        for d in cell["_days"]:
            output = d["vet_output"]
            for S, w in weights.items():
                lend = lend_override[id(cell)].get(((d["day"], d.get("as_on")), S),
                                                   min(cell["target"] * w * d["share"][S], max(0.0, d["spare"][S])))
                output += lend * d["length"] * (d["rate"].get(S) or 0.0)
            met += output >= d["demand"]
        cell["shared_coverage"] = met / len(cell["_days"]) if cell["_days"] else None
        cell["contention"] = [{"department": prep.departments.get(S, S), "key": S, "days": len(days),
                               "with": sorted(rivals[id(cell)][S])}
                              for S, days in contended[id(cell)].items()]


def evidence(cell):
    """The sentences behind a change, as computed facts. These are what
    the page shows without a language model, and the only figures one is
    allowed to quote."""
    lines = []
    n = cell["days"]
    shifts_word = "scenario shifts" if cell.get("basis") == "scenario" else "replayed shifts"
    if cell.get("missed") is not None:
        lines.append(f"{cell['missed']} of {n} replayed shifts missed plan.")
    if cell.get("basis") == "scenario" and cell.get("coverage") is not None:
        met = round(cell["coverage"] * n)
        lines.append(f"At the current target of {cell['target']}, {met} of {n} scenario shifts meet plan, "
                     f"each future day played out against recent same weekdays.")
    for dept, k in (cell.get("lend_days") or {}).items():
        lines.append(f"After covering its own volume, {dept} could lend on {k} of {n} shifts.")
    alt = cell.get("alternative")
    if alt:
        lines.append(f"{alt['department']} could lend on {alt['lend_days']} of {n} shifts, and a target "
                     f"of {alt['target']} from there covers {round(alt['coverage'] * 100)}% of them.")
    if cell["verdict"] in ("increase", "decrease") and cell.get("best") is not None:
        lines.append(f"A target of {cell['best']} covers {round(cell['best_coverage'] * 100)}% of "
                     f"{shifts_word}; {cell['target']} covers {round(cell['coverage'] * 100)}%.")
    if cell["verdict"] == "decrease":
        lines.append(f"Peak use was {cell['peak_xt']} cross-trainees on one shift"
                     f"{' in the history' if cell.get('basis') == 'scenario' else ''}.")
    if cell["verdict"] == "hire" and not cell.get("home_standard"):
        lines.append(f"Even with all {cell['cap']} people in the source departments trained, coverage "
                     f"reaches {round((cell.get('best_coverage') or 0) * 100)}%. About "
                     f"{cell.get('hire', '?')} more veterans in {cell['owner']} would reach the bar.")
    if cell.get("home_standard"):
        lines.append(f"{cell['owner']} staffs {cell['process']} with its own people: {cell['home_trained']} of them on "
                     f"{cell['shift']}s are trained in it, against a target of {cell['target']}."
                     + (f" To reach it, train {cell['new_trainees']} more." if cell.get("new_trainees") else ""))
        if cell.get("hire"):
            lines.append(f"Even so, coverage is {round((cell.get('coverage') or 0) * 100)}%: about {cell['hire']} "
                         f"more {'person' if cell['hire'] == 1 else 'people'} in {cell['owner']} would reach the bar.")
    elif cell.get("home_only"):
        who = " or ".join(cell["policy"]) or cell["owner"]
        lines.append(f"By policy only {who} staffs {cell['process']}: no cross-trainees here"
                     + (f"; about {cell['hire']} more people would be needed in {who}." if cell.get("hire") else "."))
    elif cell.get("disallowed"):
        lines.append(f"{', '.join(cell['disallowed'])} may not staff {cell['process']} by policy, "
                     f"so the standard's people from there count for nothing.")
    if cell.get("season_proven"):
        lines.append(f"{cell['season']} itself is the test: {cell.get('season_met')} of {cell.get('season_shifts')} "
                     f"{cell['season']} shifts met plan with {cell['trained_now']} trained against a target of "
                     f"{cell['target']}, and the replay needs {cell['new_target']}. Lowering it to "
                     f"{cell['new_target']} untrains nobody and stops training for a gap that cost nothing"
                     + (f"; after {cell['season']} the replay would go to {cell['held_from']}."
                        if cell.get("held_from") is not None else "."))
    if cell.get("capped_shifts"):
        lines.append(f"{cell['capped_shifts']} of {cell['days']} replayed shifts ran at the machines' capacity "
                     f"({'; '.join(cell['capped_lines'])}): what shipped was all the line could take, so they "
                     f"count as met. More people would not have moved more through it.")
    if cell.get("data_needed"):
        lines.append(cell["data_needed"])
    if cell["verdict"] == "hold":
        lines.append(f"The replay alone would cut this to {cell['held_from']}, but {cell['season']} is on or "
                     f"close: the pool is held, because rebuilding it costs {cell['train_hours']:g} hours a head.")
    if cell.get("pct") is not None:
        lines.append(f"The standard is {cell['pct'] * 100:g}% of the {cell['headcount']} people in its sources "
                     f"on {cell['shift']}s, which is {cell['target']}."
                     + (f" {cell['new_target']} is {cell['new_pct'] * 100:g}% of them; as a share, the target "
                        f"moves with headcount." if cell.get("new_pct") is not None else ""))
    if cell.get("new_trainees"):
        lines.append(f"{cell['new_trainees']} people to train, {cell['training_hours']:g} training hours "
                     f"at {cell['train_hours']:g} a head.")
    if cell.get("season_note"):
        lines.append(f"Past shifts {cell['season_note']}.")
    if cell["verdict"] == "conflict":
        rivals = sorted({r for c in cell.get("contention") or [] for r in c["with"]})
        lines.append(f"On its own this standard covers {round(cell['coverage'] * 100)}% of shifts, but its source "
                     f"departments' spare people are also drawn on by {', '.join(rivals)}. Shared out, the current "
                     f"target covers {round(cell['shared_coverage'] * 100)}% — under the "
                     f"{round(cell['bar'] * 100)}% bar. Set which standard gets the people first, or source this one "
                     f"elsewhere"
                     + (f": {cell['way_out']['department']} at {cell['way_out']['target']} covers "
                        f"{round(cell['way_out']['coverage'] * 100)}% on its own, {cell['way_out']['new_trainees']} "
                        f"to train." if cell.get("way_out") else "."))
    if cell["verdict"] == "fix_rate":
        lines.append(f"{round(cell['rate_share'] * 100)}% of the missed shifts were lost to rate, not to people. "
                     f"The replay alone would raise the target to {cell['rate_from']}, "
                     f"{cell['rate_training_hours']:g} training hours to make up a rate gap with headcount; "
                     f"{cell['target']} is kept until the rate is looked at.")
    if cell.get("thin_from"):
        lines.append(f"Only {n} shifts to judge on, under the {cell.get('min_shifts', DEFAULTS['min_shifts'])} "
                     f"needed to move a target: the current {cell['target']} is kept"
                     + (f" (the replay alone would say {cell['thin_from']}"
                        + (f" to {cell['thin_to']}" if cell.get("thin_to") is not None else "") + ")."
                        if cell["thin_from"] else "."))
    for c in cell.get("contention") or []:
        lines.append(f"On {c['days']} of {n} shifts, {c['department']} was asked for more people than it had "
                     f"spare by this standard and {', '.join(c['with'])} together"
                     + ((f"; shared out, the current target covers {round(cell['shared_coverage'] * 100)}% "
                         f"instead of {round(cell['coverage'] * 100)}%."
                         if round(cell["shared_coverage"] * 100) != round(cell["coverage"] * 100)
                         else "; shared out, its coverage does not change.")
                        if cell.get("shared_coverage") is not None and cell.get("coverage") is not None else "."))
    if cell.get("rules"):
        days_by = defaultdict(list)
        for dept, wd in cell["rules"]:
            days_by[dept].append(WEEKDAY_NAMES[wd])
        for dept, names in days_by.items():
            lines.append(f"{dept} is set not to lend on {', '.join(names)} (a rule from feedback), "
                         f"so it counts no spare people those days.")
    if cell.get("calibration"):
        lines.append(f"The bar for this process is {round(cell['bar'] * 100)}%, not "
                     f"{round((cell['bar'] - cell['calibration']) * 100)}%: past recommendations here covered "
                     f"less than predicted, so it asks for that much more.")
    if cell.get("assumed_rates"):
        lines.append("No history of " + ", ".join(cell["assumed_rates"]) +
                     " on this process, so their rate is taken as the cross-trainee average.")
    return lines


def _pct_terms(cell):
    """A recommended count, as the whole percentage of headcount that
    reaches it. Rounded up: a share that rounds the target down would not
    deliver the people the replay asked for."""
    if cell.get("pct") is None or not cell.get("headcount"):
        return
    target = cell.get("new_target")
    if target is None or cell["verdict"] in ("keep", "no_data"):
        return
    cell["new_pct"] = pct_for(target, cell["headcount"])
    cell["new_pct_target"] = round(cell["headcount"] * cell["new_pct"])


def pct_for(target, headcount):
    """The smallest whole percentage of headcount whose rounded target is
    at least `target`."""
    if not headcount or target is None:
        return None
    pct = math.ceil(target * 100 / headcount - 1e-9) / 100
    while round(headcount * pct) < target and pct < 1:
        pct = round(pct + 0.01, 2)
    return pct


def evaluate(prep, standards, settings, department=None, shift=None, scenario=None):
    """Every cell. `standards` is the tool's defined paths: dicts with
    process, shift, target, source_departments."""
    settings = dict(DEFAULTS, **(settings or {}))
    # A standard names its process in the standards' own words; FCLM may
    # call it something else ("Pack Multis" against "Pack Multi"). Without
    # the link nothing matches its volume, and every shift reads "no
    # data". A manager's answer supplies it.
    aliases = {_key(k): v for k, v in (settings.get("process_aliases") or {}).items() if v}
    cells = {}
    for path in standards:
        p = _key(aliases.get(_key(path.get("process")), path.get("process")))
        if not p or path.get("shift") not in SHIFTS:
            continue
        prep.process_names.setdefault(p, path["process"])
        cell = cells.setdefault((p, path["shift"]), {"target": 0, "sources": defaultdict(float),
                                                     "labels": [], "pct_paths": []})
        cell["target"] += path.get("target") or 0
        if path.get("pct") is not None:
            cell["pct_paths"].append({"label": path.get("label"), "pct": path["pct"],
                                      "headcount": path.get("headcount") or 0, "target": path.get("target") or 0})
        cell["labels"].append(path.get("label"))
        srcs = [s for s in (path.get("source_departments") or []) if s]
        for s in srcs:
            cell["sources"][s] += (path.get("target") or 0) / len(srcs) or 1
    results = []
    for (p, s), info in cells.items():
        owner = prep.owner.get(p)
        if department and _key(department) != owner:
            continue
        if shift and shift != s:
            continue
        result = evaluate_cell(prep, p, s, int(round(info["target"])), dict(info["sources"]), settings, scenario)
        result["labels"] = info["labels"]
        # A standard set as a share of its sources' headcount: the share is
        # what a manager edits, so the recommendation is stated as one too.
        # With one such path the cell's target is that share; several are
        # listed, and left as counts.
        result["pct_paths"] = info["pct_paths"]
        if len(info["pct_paths"]) == 1 and len(info["labels"]) == 1 and info["pct_paths"][0]["headcount"]:
            result["pct"] = info["pct_paths"][0]["pct"]
            result["headcount"] = info["pct_paths"][0]["headcount"]
        result["id"] = f"{p}|{s}"
        result["min_shifts"] = settings["min_shifts"]
        results.append(result)
    _shared_contention(prep, results, settings)
    balance = labour_balance(prep, settings) if scenario is None else {}
    for result in results:
        _donor_check(result)
    for result in results:
        if result["verdict"] == "no_data":
            continue
        if scenario is None:
            result["diagnosis"] = shift_diagnosis(prep, result)
        else:
            # A scenario's days have not happened; why past shifts missed is
            # still the evidence that a rate gap, not headcount, is the
            # problem — a property of the process, not of the volume.
            past = evaluate_cell(prep, result["id"].split("|")[0], result["shift"], result["target"],
                                 result.get("weights") or {}, settings, None, explore=False)
            if past.get("_days"):
                past.update(id=result["id"], verdict="keep")
                result["diagnosis"] = shift_diagnosis(prep, past)
                result["diagnosis"]["past"] = True
        _rate_check(result)
        _pct_terms(result)
        band = max(settings["band"], round(result["target"] * settings.get("band_pct", 10.0) / 100.0))
        result["balance"] = balance_for_cell(prep, balance, result["id"].split("|")[0], result["shift"],
                                             list((result.get("weights") or {}).keys()), result["target"], band)
        result["evidence"] = (evidence(result) + diagnosis_lines(result.get("diagnosis"))
                              + balance_lines(result.get("balance"), result))
    processes = sorted({r["process"] for r in results}, key=lambda x: (prep.departments.get(prep.owner.get(_key(x)), "") or "", x))
    changes = [r for r in results if r["verdict"] in ("increase", "decrease", "switch", "hire", "home_only", "hold",
                                                      "fix_rate", "conflict")]
    order = {"home_only": 0, "hire": 1, "conflict": 2, "increase": 3, "fix_rate": 4, "switch": 5, "decrease": 6,
             "hold": 7}
    changes.sort(key=lambda r: (order[r["verdict"]], r["process"], SHIFTS.index(r["shift"])))
    return {
        "cells": {(r["process"], r["shift"]): r for r in results},
        "processes": processes,
        "shifts": [x for x in SHIFTS if not shift or x == shift],
        "standards": len(results),
        "changes": changes,
        "kept": sum(1 for r in results if r["verdict"] == "keep"),
        "no_data": sum(1 for r in results if r["verdict"] == "no_data"),
        "settings": settings,
        "window": (prep.window_start, prep.window_end) if scenario is None else scenario_window(scenario),
        "replayed_days": len(prep.days) if scenario is None else len(scenario_dates(scenario)) * len(SHIFTS),
        "basis": "history" if scenario is None else "scenario",
        "scenario": scenario,
    }


# -- the model's prediction, checked --------------------------------------------

AI_ACTIONS = ("keep", "increase", "decrease", "switch", "hire", "hold", "remove")


def check_prediction(prep, cell, pred, settings, scenario=None):
    """What the language model proposed for one standard, held to the
    same arithmetic as everything else. The model may weigh what the
    replay cannot (a peak coming, the cost of retraining, a feedback
    reason), so it is allowed to disagree; it is not allowed to break a
    staffing policy, to name a department that does not exist, or to
    have its pick's coverage taken on its word. The coverage and the
    training hours shown beside a prediction are always recomputed here.
    Returns None for an answer that cannot be read at all."""
    if not isinstance(pred, dict) or pred.get("action") not in AI_ACTIONS:
        return None
    settings = dict(DEFAULTS, **(settings or {}))
    process, shift = cell["id"].split("|", 1)
    action = pred["action"]
    flags, refused = [], None
    try:
        target = int(round(float(pred.get("target")))) if pred.get("target") is not None else None
    except (TypeError, ValueError):
        target = None
    try:
        hire = max(0, int(round(float(pred.get("hire") or 0))))
    except (TypeError, ValueError):
        hire = 0
    try:
        confidence = min(1.0, max(0.0, float(pred.get("confidence"))))
    except (TypeError, ValueError):
        confidence = None
    if action in ("keep", "hold", "hire"):
        target = cell["target"] if target is None else target
    if action == "remove":
        target = 0
    names = {_key(n): n for n in (cell.get("sources") or [])}
    names.update({_key(o["department"]): o["department"] for o in cell.get("options") or []})
    source = pred.get("source")
    if isinstance(source, list):
        source = source[0] if len(source) == 1 else None
    source_key = _key(source) if source else None
    if source_key and source_key not in names:
        refused = (f"{source} may not staff {cell['process']}" if cell.get("policy") is not None
                   and source_key in prep.departments else f"{source} is not a department that can lend here")
    if cell.get("home_only") and (target or 0) > 0:
        refused = f"by policy only {' or '.join(cell['policy'] or [cell['owner']])} staffs {cell['process']}"
    if target is not None and target < 0:
        target = 0
    # Every key, every time: the page renders these without guessing.
    out = {"action": action, "target": target, "source": None, "hire": hire or None, "confidence": confidence,
           "flags": flags, "refused": refused, "coverage": None, "new_trainees": None, "training_hours": None,
           "agrees": False}
    if refused:
        return out
    current = [_key(n) for n in cell.get("sources") or []]
    use = [source_key] if source_key and (action == "switch" or source_key not in current) else current
    out["source"] = " + ".join(names.get(k, k) for k in use) or None
    if target is not None and use:
        cap = sum(len(prep.people.get((k, shift), ())) for k in use)
        if target > cap:
            flags.append(f"{target} is more than the {cap} people on this shift in {out['source']}; judged at {cap}")
            target = out["target"] = cap
        split = {k: v for k, v in (cell.get("weights") or {}).items() if k in use} if use == current else None
        recheck = evaluate_cell(prep, process, shift, target, split or use, settings, scenario, explore=False)
        out["coverage"] = recheck.get("coverage")
        out["new_trainees"] = recheck.get("new_at_target") or 0
        out["training_hours"] = out["new_trainees"] * (cell.get("train_hours") or 0)
        if out["coverage"] is not None and out["coverage"] < cell["bar"] - 1e-9 and not hire:
            flags.append(f"below the {round(cell['bar'] * 100)}% bar on the replay")
        # Overcapacity, by the site's strategy: a pool bigger than the busy
        # days call for lowers the veteran share for no cover. Flagged, not
        # refused: the model may have a reason (absence, peak) to say so.
        b = cell.get("balance") or {}
        pool = b.get("pool_for_busy_days")
        if pool is not None and target is not None and use == current \
                and target > pool + max(1, round(pool * 0.1)) and target > cell["target"]:
            flags.append(f"{target} is more than the {pool} its busy days call for: overcapacity lowers "
                         f"{b.get('receiving_team')}'s veteran share")
    computed = cell.get("new_target") if cell.get("new_target") is not None else cell["target"]
    same = {"keep": ("keep", "hold", "fix_rate", "conflict"), "hold": ("hold", "keep"), "increase": ("increase",), "decrease": ("decrease",),
            "switch": ("switch",), "hire": ("hire",), "remove": ("home_only",)}[action]
    out["agrees"] = cell["verdict"] in same and (target is None or abs(target - computed) <= max(1, round(computed * .1)))
    return out


def season_volume(prep, process, shift, seasons):
    """Average demand a day for a process and shift inside and outside
    the seasons, from the days the data holds: the model is told how
    different peak has been here, not asked to imagine it."""
    inside, outside = [], []
    for d, s in prep.days:
        if s != shift:
            continue
        row = prep.pday.get((d, s, process))
        if not row:
            continue
        (inside if season_on(d, seasons) else outside).append(prep.demand(row))
    mean = lambda xs: round(sum(xs) / len(xs)) if xs else None
    return {"in_season_units_a_day": mean(inside), "in_season_days": len(inside),
            "out_of_season_units_a_day": mean(outside), "out_of_season_days": len(outside)}


# -- labour balance: what each department's own volume leaves spare ------------
#
# The site's strategy (a senior, 3 Dec): keep every department's veteran
# share as high as it can be — the rate follows from that, it is not the
# requirement — and move people only where the volume says so. A team
# whose volume runs 1M units on Monday and 500k on Friday can lend up to
# half its rostered people on Friday; one at its peak can lend nobody.
# So the swing in each department's own volume, against who SSPOT has
# rostered, is what sizes cross-training: enough to cover the receiving
# team's busy days from the givers' quiet ones, and no more — a bigger
# pool puts cross-trainees on work its own veterans could have done.

def _quantile(values, q):
    values = sorted(values)
    if not values:
        return None
    return values[min(len(values) - 1, max(0, int(round(q * (len(values) - 1)))))]


def labour_balance(prep, settings=None, keep_day=None, measure="demand"):
    """Per department and shift, over the window: the day-to-day volume of
    its own processes (highest, lowest, the swing between, by weekday),
    the people that volume needed at its veterans' own pace, the people
    rostered and there, and so the people spare — or short — on its
    quiet, usual and busy days. With its veteran share, and the
    cross-trainee hours booked on days it had people to spare
    (overcapacity: veterans could have done that work)."""
    settings = dict(DEFAULTS, **(settings or {}))
    cache = prep.__dict__.setdefault("_balance", {})
    key = (settings["absence_pct"], keep_day is None, measure)
    if keep_day is None and key in cache:
        return cache[key]
    out = {}
    for (dept, shift), people in prep.people.items():
        processes = prep.owned.get(dept) or []
        if not dept or not processes or not people:
            continue
        measured, _n = measured_absence(prep, dept, shift)
        absence = (measured if measured is not None else settings["absence_pct"]) / 100.0
        days = []
        for d, s in prep.days:
            if s != shift or (keep_day and not keep_day(d)):
                continue
            units = hours_needed = 0.0
            for p in processes:
                row = prep.pday.get((d, s, p))
                # The work there was to do (the plan, or what shipped where
                # nothing was planned), or with measure="units" the work
                # actually processed.
                volume = (row.get("units") or 0.0 if row else 0.0) if measure == "units" else prep.demand(row)
                if not volume:
                    continue
                pace = prep.rate(p, "vet")[0] or prep.plan_rate(p, row)
                units += volume
                hours_needed += volume / pace if pace else 0.0
            if not units:
                continue
            # Rostered by SSPOT where it can say; where it cannot, the people
            # who actually worked that day stand in (they were there).
            rostered = unknown_present = 0
            here = prep.present_by_dept.get((d, s), {}).get(dept, set())
            for login in people:
                on = prep.is_scheduled(login, d)
                if on is None:
                    unknown_present += login in here
                else:
                    rostered += on
            available = rostered * (1 - absence) + unknown_present
            length = prep.length(d, s)
            needed = hours_needed / length if length else 0.0
            days.append({"day": d, "units": units, "available": available, "needed": needed,
                         "spare": available - needed})
        if len(days) < 3:
            continue
        units = [x["units"] for x in days]
        by_weekday = defaultdict(list)
        for x in days:
            by_weekday[date.fromisoformat(x["day"]).weekday()].append(x["units"])
        weekday_means = {WEEKDAY_NAMES[w]: round(sum(v) / len(v)) for w, v in sorted(by_weekday.items())}
        vet_hours = xt_hours = xt_on_spare = 0.0
        spare_days = {x["day"] for x in days if x["spare"] >= 1}
        for p in processes:
            for d, s, rows in prep.work_by_process.get(p, ()):
                if s != shift or not (prep.window_start <= d < prep.window_end):
                    continue
                for login, _u, h in rows:
                    if prep.home_key.get(login, "") == dept:
                        vet_hours += h
                    else:
                        xt_hours += h
                        if d in spare_days:
                            xt_on_spare += h
        hi, lo = max(units), min(units)
        out[(dept, shift)] = {
            "department": prep.departments.get(dept, dept), "shift": shift, "days": len(days),
            "people": len(people), "absence_pct": round(absence * 100, 1),
            "units_max": round(hi), "units_min": round(lo), "units_median": round(_quantile(units, 0.5)),
            "swing": round(1 - lo / hi, 3) if hi else None,
            "weekday_units": weekday_means,
            "busiest_weekday": max(weekday_means, key=weekday_means.get) if weekday_means else None,
            "quietest_weekday": min(weekday_means, key=weekday_means.get) if weekday_means else None,
            "available_median": round(_quantile([x["available"] for x in days], 0.5), 1),
            "needed_low": round(_quantile([x["needed"] for x in days], 0.1), 1),
            "needed_median": round(_quantile([x["needed"] for x in days], 0.5), 1),
            "needed_high": round(_quantile([x["needed"] for x in days], 0.9), 1),
            "spare_quiet": round(_quantile([x["spare"] for x in days], 0.9), 1),
            "spare_median": round(_quantile([x["spare"] for x in days], 0.5), 1),
            "spare_busy": round(_quantile([x["spare"] for x in days], 0.1), 1),
            "short_days": sum(1 for x in days if x["spare"] < -0.5),
            "veteran_share": round(vet_hours / (vet_hours + xt_hours), 3) if vet_hours + xt_hours else None,
            "xt_hours_on_spare_days": round(xt_on_spare, 1),
            "_days": {x["day"]: x for x in days},
        }
    if keep_day is None:
        cache[key] = out
    return out


def balance_lines(b, cell):
    """The labour balance in the evidence's words."""
    if not b:
        return []
    lines = []
    if b["receiving_short_days"]:
        lines.append(f"{b['receiving_team']} was short of people on {b['receiving_short_days']} shifts at its veterans' "
                     f"own pace, by up to {b['receiving_short_busy']:g} on its busy days; its volume swings "
                     f"{round((b['receiving_swing'] or 0) * 100)}% between its busiest and quietest shifts.")
    else:
        lines.append(f"{b['receiving_team']} had the people for its own volume on every shift at its veterans' pace: "
                     f"cross-trainees there are cover for absence, not for volume.")
    if b["pool_for_busy_days"] is not None and b["receiving_short_days"]:
        lines.append(f"Its sources had a median of {b['sources_spare_on_short_days'] or 0:g} people spare on those shifts; "
                     f"a pool of {b['pool_for_busy_days']} covers its busy-day shortfall.")
    if b["overcapacity"]:
        lines.append(f"The target of {cell['target']} is above that: more cross-trainees than the volume calls for "
                     f"put them on work {b['receiving_team']}'s veterans could do"
                     + (f" (veteran share now {round(b['receiving_veteran_share'] * 100)}%)."
                        if b["receiving_veteran_share"] is not None else "."))
    if b["xt_hours_on_spare_days"] >= 8:
        lines.append(f"Cross-trainees worked {b['xt_hours_on_spare_days']:g} hours on {b['receiving_team']}'s processes "
                     f"on shifts when its own team had people spare.")
    return lines


def balance_for_cell(prep, balance, process, shift, sources, target, band):
    """What the labour balance says about one standard: how short the
    receiving team is on its busy days, what its sources have spare on
    those same days, and the pool that covers the shortfall given how
    often a source person is rostered and there. A target well above that
    pool is overcapacity: it lowers the veteran share for no cover."""
    owner = prep.owner.get(process)
    dest = balance.get((owner, shift)) if owner else None
    if not dest:
        return None
    srcs = [balance.get((S, shift)) for S in sources]
    srcs = [b for b in srcs if b]
    short = [max(0.0, -x["spare"]) for x in dest["_days"].values()]
    short_high = _quantile(short, 0.9) or 0.0
    need_days = [d for d, x in dest["_days"].items() if x["spare"] < -0.5]
    give = []
    for d in need_days:
        give.append(sum(max(0.0, b["_days"][d]["spare"]) for b in srcs if d in b["_days"]))
    availability = None
    if srcs:
        avail = sum(b["available_median"] for b in srcs)
        people = sum(b["people"] for b in srcs)
        availability = avail / people if people else None
    pool = math.ceil(short_high / availability - 1e-9) if availability and short_high else 0
    return {
        "receiving_team": dest["department"], "receiving_veteran_share": dest["veteran_share"],
        "receiving_swing": dest["swing"], "receiving_short_days": dest["short_days"],
        "receiving_short_busy": round(short_high, 1), "receiving_spare_median": dest["spare_median"],
        "sources_spare_on_short_days": round(_quantile(give, 0.5), 1) if give else None,
        "source_availability": round(availability, 3) if availability else None,
        "pool_for_busy_days": pool if srcs else None,
        "overcapacity": bool(srcs) and target > pool + band and target > 0,
        "xt_hours_on_spare_days": dest["xt_hours_on_spare_days"],
    }


# -- hours first: veterans, then cross-trainees, then hires -------------------
#
# The fundamental logic (11 Dec, the site's call), and no rate in it. The
# work a team's processes needed is the hours booked on them, grossed up
# where the planned volume was not done. Its own veterans' hours go first:
# the hours its people were rostered and there. Only what is left after
# them, the gap, is cross-training's to cover, and only up to
# CT_MAX_SHARE of the process's hours; past that it is a hire. Cross-
# trainees come from the sources' spare: hours their people were there
# beyond their own processes' need, on average. A target sized this way is
# lean on purpose: every cross-trainee over it puts someone on work a
# veteran could have done, and lowers the veteran share.

CT_MAX_SHARE = 0.25
PLAN_AHEAD_WEEKS = 10


def _booked(prep, d, s):
    """Hours each person booked on a day and shift, on any process."""
    cache = prep.__dict__.setdefault("_booked", {})
    if (d, s) not in cache:
        out = defaultdict(float)
        for p in prep.process_names:
            for login, _u, h in prep.work.get((d, s, p), ()):
                out[login] += h
        cache[d, s] = out
    return cache[d, s]


def dept_hours(prep, dept, shift, absence_pct=None):
    """Per window day: the hours each of a department's processes needed
    (booked, scaled up where the plan was missed), the hours its own
    people (veterans) and others (cross-trainees) worked on them, and the
    hours its people were available — rostered by SSPOT less absence, or,
    where SSPOT cannot say, the hours they booked."""
    cache = prep.__dict__.setdefault("_dept_hours", {})
    key = (dept, shift, absence_pct)
    if key in cache:
        return cache[key]
    people = prep.people.get((dept, shift), set())
    processes = prep.owned.get(dept) or []
    measured, _n = measured_absence(prep, dept, shift) if people else (None, 0)
    absence = (measured if measured is not None else (absence_pct if absence_pct is not None else DEFAULTS["absence_pct"])) / 100.0
    out = {}
    for d, s in prep.days:
        if s != shift:
            continue
        length = prep.length(d, s)
        need, vet, xt = {}, {}, {}
        for p in processes:
            rows = prep.work.get((d, s, p), ())
            hours = sum(h for _l, _u, h in rows)
            if not hours:
                continue
            units = sum(u for _l, u, _h in rows)
            planned = prep.demand(prep.pday.get((d, s, p)))
            scale = planned / units if units and planned > units else 1.0
            need[p] = hours * scale
            vet[p] = sum(h for l, _u, h in rows if prep.home_key.get(l, "") == dept)
            xt[p] = hours - vet[p]
        booked = _booked(prep, d, s)
        rostered = 0
        unknown = 0.0
        for login in people:
            on = prep.is_scheduled(login, d)
            if on is None:
                unknown += booked.get(login, 0.0)
            else:
                rostered += on
        available = rostered * length * (1 - absence) + unknown
        out[d] = {"need": need, "vet": vet, "xt": xt, "length": length,
                  "available": available, "need_total": sum(need.values()),
                  "vet_booked": sum(booked.get(l, 0.0) for l in people),
                  "vet_own": sum(vet.values()), "people_available": available / length if length else 0.0,
                  "blocked": prep.blocked(dept, shift, d)}
    cache[key] = (out, len(people), round(absence * 100, 1))
    return cache[key]


def _spare_hours(day, factor=1.0):
    """A source's hours spare on a day: there beyond its own work (scaled
    by the plan's volume for a day ahead). A lending rule blocking the
    day leaves it nothing to lend."""
    if not day or day["blocked"]:
        return 0.0
    return max(0.0, day["available"] - day["need_total"] * factor)


def _cover_day(need_p, need_d, avail_d, vet_own_d, xt_p, share_max, spare):
    """One shift by the fundamental logic. The department's gap (its need
    beyond its veterans' available hours) is split over its processes by
    their share of the need; cross-trainees cover it up to share_max of
    the process's hours and the sources' spare, and the rest is a hire.
    Cross-trainee hours booked while the team's veterans had hours unused
    are avoidable."""
    share = need_p / need_d if need_d else 0.0
    gap = max(0.0, need_d - avail_d) * share
    ct = min(gap, share_max * need_p, spare)
    slack = max(0.0, avail_d - vet_own_d) * share
    return {"need": need_p, "gap": gap, "ct": ct, "hire": gap - ct,
            "avoidable": min(xt_p, slack), "spare": spare}


def _plan_factors(prep, dept, start, end):
    """The weekly plan's own volume for a department's side, a day, as a
    multiple of what the window carried: each future day's planned
    Assignments over the same weekday's mean on window days the plans
    cover, or, where no uploaded plan covers the window, over the current
    week's plan (the volume running now). LDIS forecasts nothing: the
    multiple is the site's plan, applied to its own history."""
    if not prep.plan:
        return {}, None
    sides = Counter(_plan_side(prep, p) for p in prep.owned.get(dept) or [])
    sides.pop(None, None)
    if not sides:
        return {}, None
    side = sides.most_common(1)[0][0]
    days = {d: v.get("assign") for d, v in (prep.plan.get("days", {}).get(side) or {}).items() if v.get("assign")}
    base = defaultdict(list)
    for d, v in days.items():
        if prep.window_start <= d < prep.window_end:
            base[date.fromisoformat(d).weekday()].append(v)
    basis = "window"
    if sum(len(v) for v in base.values()) < 7:
        week = (prep.today - timedelta(days=prep.today.weekday() + 1)).isoformat()   # Sunday-start plan week
        last = (date.fromisoformat(week) + timedelta(days=7)).isoformat()
        base = defaultdict(list)
        for d, v in days.items():
            if week <= d < last:
                base[date.fromisoformat(d).weekday()].append(v)
        basis = "this week"
    if not base:
        return {}, None
    overall = sum(sum(v) for v in base.values()) / sum(len(v) for v in base.values())
    out = {}
    for d, v in days.items():
        if start <= d < end:
            w = date.fromisoformat(d).weekday()
            ref = (sum(base[w]) / len(base[w])) if base.get(w) else overall
            if ref:
                out[d] = v / ref
    return out, {"side": side, "basis": basis}


def hours_cover(prep, process, shift, sources, target, settings=None):
    """The target one path needs by the fundamental logic, on the window's
    shifts and, where the weekly plans run ahead, on the plan's next ten
    weeks. Returns None where the process has no owner or no hours."""
    settings = dict(DEFAULTS, **(settings or {}))
    share_max = settings.get("ct_max_share", CT_MAX_SHARE)
    p = _key(process)
    owner = prep.owner.get(p)
    if not owner:
        return None
    absence = settings.get("absence_pct")
    dest, dest_people, dest_absence = dept_hours(prep, owner, shift, absence)
    days = {d: x for d, x in dest.items() if x["need"].get(p)}
    if not days:
        return None
    sources = [_key(S) for S in sources if _key(S) and _key(S) != owner]
    tables = [dept_hours(prep, S, shift, absence) for S in sources]
    # The sources' spare, on average over the shifts they have: what they
    # can lend on a usual day, not on their quietest.
    spare_by_day = defaultdict(float)
    src_people = src_available = 0.0
    for table, people, _abs in tables:
        src_people += people
        for d, x in table.items():
            spare_by_day[d] += _spare_hours(x)
        if table:
            src_available += sum(x["people_available"] for x in table.values()) / len(table)
    spare_mean = (sum(spare_by_day.values()) / len({d for t, _n, _a in tables for d in t})) if any(t for t, _n, _a in tables) else 0.0
    availability = (src_available / src_people) if src_people else None

    def judge(day_rows, spare_mean=spare_mean):
        rows = [_cover_day(r["need_p"], r["need_d"], r["avail_d"], r["vet_own_d"], r["xt_p"], share_max, spare_mean)
                for r in day_rows]
        if not rows:
            return None
        length = _median([r["length"] for r in day_rows]) or prep.shift_hours
        ct_busy = _quantile([r["ct"] for r in rows], 0.9) or 0.0
        hire_busy = _quantile([r["hire"] for r in rows], 0.9) or 0.0
        uncapped = [min(r["gap"], share_max * r["need"]) for r in rows]
        gap_days = [r for r in rows if r["gap"] > 0.5]
        people = (ct_busy / length / availability) if availability else (ct_busy / length if not sources else 0.0)
        dest_avail = _median([r["avail_d"] / r["length"] for r in day_rows if r["length"]]) or 0.0
        dest_share = dest_avail / dest_people if dest_people else 1.0
        return {
            "days": len(rows), "gap_days": len(gap_days),
            "need_hours": round(sum(r["need"] for r in rows), 1),
            "gap_hours": round(sum(r["gap"] for r in rows), 1),
            "ct_hours": round(sum(r["ct"] for r in rows), 1),
            "hire_hours": round(sum(r["hire"] for r in rows), 1),
            "ct_busy_hours": round(ct_busy, 1), "hire_busy_hours": round(hire_busy, 1),
            "ct_people": math.ceil(people - 1e-9) if people > 0 else 0,
            "hire_people": math.ceil(hire_busy / length / (dest_share or 1.0) - 1e-9) if hire_busy > 0.5 else 0,
            "capacity_short": bool(sources) and any(u > spare_mean + 0.5 for u in uncapped),
            "length": round(length, 2),
        }

    past = judge([{"need_p": x["need"][p], "need_d": x["need_total"], "avail_d": x["available"],
                   "vet_own_d": x["vet_own"], "xt_p": x["xt"].get(p, 0.0), "length": x["length"]}
                  for _d, x in sorted(days.items())])
    vet_h = sum(x["vet"][p] for x in days.values())
    xt_h = sum(x["xt"][p] for x in days.values())
    avail_h = sum(x["available"] * x["need"][p] / x["need_total"] for x in days.values() if x["need_total"])
    vet_own_share = sum(x["vet_own"] * x["need"][p] / x["need_total"] for x in days.values() if x["need_total"])
    avoidable = sum(_cover_day(x["need"][p], x["need_total"], x["available"], x["vet_own"], x["xt"].get(p, 0.0),
                               share_max, spare_mean)["avoidable"] for x in days.values())

    # The plan's next weeks: each future day is the same weekday's mean
    # shift from the window, scaled by the plan's volume for it. Veterans'
    # available hours are the weekday's as they were: the roster beyond
    # SSPOT's export is not known.
    ahead = None
    start = prep.window_end
    end = (prep.today + timedelta(weeks=PLAN_AHEAD_WEEKS)).isoformat()
    factors, plan_basis = _plan_factors(prep, owner, start, end)
    if factors:
        by_weekday = defaultdict(list)
        for d, x in days.items():
            by_weekday[date.fromisoformat(d).weekday()].append(x)
        future = []
        for d, f in sorted(factors.items()):
            same = by_weekday.get(date.fromisoformat(d).weekday())
            if not same:
                continue
            n = len(same)
            mean = {"need_p": sum(x["need"][p] for x in same) / n * f,
                    "need_d": sum(x["need_total"] for x in same) / n * f,
                    "avail_d": sum(x["available"] for x in same) / n,
                    "vet_own_d": sum(x["vet_own"] for x in same) / n * f,
                    "xt_p": sum(x["xt"].get(p, 0.0) for x in same) / n * f,
                    "length": sum(x["length"] for x in same) / n}
            future.append(mean)
        if future:
            # The sources' own work moves with their side's plan too: what
            # they can spare ahead is their availability less that.
            spare_ahead = 0.0
            for S, (table, _n, _a) in zip(sources, tables):
                if not table:
                    continue
                f_s, _b = _plan_factors(prep, S, start, end)
                f_s = sum(f_s.values()) / len(f_s) if f_s else 1.0
                spare_ahead += sum(_spare_hours(x, f_s) for x in table.values()) / len(table)
            ahead = judge(future, spare_ahead if sources else 0.0)
            ahead.update(plan_basis, first=min(factors), last=max(factors),
                         factor=round(sum(factors.values()) / len(factors), 3))

    use = ahead if ahead and ahead["days"] >= 7 else past
    recommended = use["ct_people"]
    key, band = _cover_key(recommended, target, settings)
    return {
        "process": prep.process_names.get(p, process), "team": prep.departments.get(owner, owner),
        "shift": shift, "target": target, "recommended": recommended, "key": key, "band": band,
        "basis": "plan" if use is ahead else "history", "past": past, "ahead": ahead,
        "ct_max_share": share_max, "vet_hours": round(vet_h, 1), "xt_hours": round(xt_h, 1),
        "vet_hour_share": round(vet_h / (vet_h + xt_h), 3) if vet_h + xt_h else None,
        "vet_available_hours": round(avail_h, 1), "vet_used_hours": round(vet_own_share, 1),
        "avoidable_xt_hours": round(avoidable, 1),
        "source_spare_mean": round(spare_mean, 1) if sources else None,
        "source_availability": round(availability, 3) if availability else None,
        "team_absence_pct": dest_absence, "hire": use["hire_people"],
    }


def _cover_key(recommended, target, settings):
    """Keep inside the band (10% of the target, at least one), else move."""
    band = max(settings.get("band", 1), int(target * settings.get("band_pct", 10.0) / 100.0))
    if abs(recommended - target) <= band:
        return "keep", band
    return ("increase" if recommended > target else "decrease"), band


def shared_cover(prep, process, shift, parts, settings=None):
    """Several standards feeding one process on one shift share one gap:
    sized each alone, each would be given all of it. The cover is sized
    once on all their sources together, then split by what each one's
    sources can spare. parts: [(id, sources, target)]. Returns id -> cover."""
    settings = dict(DEFAULTS, **(settings or {}))
    owner = prep.owner.get(_key(process))
    parts = [(i, [S for S in sources if _key(S) != owner], t) for i, sources, t in parts]
    parts = [x for x in parts if x[1]]
    if not parts:
        return {}
    every = sorted({_key(S) for _i, sources, _t in parts for S in sources})
    whole = hours_cover(prep, process, shift, every, sum(t for _i, _s, t in parts), settings)
    if not whole:
        return {}
    if len(parts) == 1:
        i, _sources, t = parts[0]
        return {i: whole}
    alone = {i: hours_cover(prep, process, shift, sources, t, settings) for i, sources, t in parts}
    weights = {i: (h["source_spare_mean"] or 0.0) if h else 0.0 for i, h in alone.items()}
    total = sum(weights.values()) or float(len(weights))
    if not sum(weights.values()):
        weights = {i: 1.0 for i in weights}
    # Largest remainder, so the parts add up to the whole.
    raw = {i: whole["recommended"] * w / total for i, w in weights.items()}
    give = {i: int(v) for i, v in raw.items()}
    for i in sorted(raw, key=lambda i: raw[i] - give[i], reverse=True)[:whole["recommended"] - sum(give.values())]:
        give[i] += 1
    out = {}
    for i, _sources, t in parts:
        key, band = _cover_key(give[i], t, settings)
        out[i] = dict(whole, target=t, recommended=give[i], key=key, band=band, shared_by=len(parts),
                      whole_recommended=whole["recommended"], whole_target=whole["target"],
                      source_spare_mean=alone[i]["source_spare_mean"] if alone.get(i) else None)
    return out


def hours_lines(h):
    """The fundamental logic, in the evidence's words."""
    if not h:
        return []
    past, ahead = h["past"], h["ahead"]
    lines = []
    if h["vet_hour_share"] is not None:
        lines.append(f"Veterans worked {round(h['vet_hour_share'] * 100)}% of the {h['vet_hours'] + h['xt_hours']:g} hours "
                     f"on {h['process']} ({h['vet_hours']:g} veteran, {h['xt_hours']:g} cross-trainee).")
    lines.append(f"{h['team']} had {h['vet_available_hours']:g} veteran hours available for this work and used "
                 f"{h['vet_used_hours']:g} on its own processes.")
    if h["avoidable_xt_hours"] >= 1:
        lines.append(f"{h['avoidable_xt_hours']:g} cross-trainee hours were booked while veterans had hours unused: "
                     f"veterans should have had that work.")
    if past["gap_days"]:
        lines.append(f"On {past['gap_days']} of {past['days']} shifts the work needed more than the veterans available, "
                     f"{past['gap_hours']:g} hours in all; cross-trainees cover up to "
                     f"{round(h['ct_max_share'] * 100)}% of the process's hours ({past['ct_hours']:g}), "
                     f"the rest ({past['hire_hours']:g}) is for hires.")
    else:
        lines.append(f"Veterans had the hours for the work on every one of {past['days']} shifts: "
                     f"no cross-training is needed for volume.")
    if h["source_spare_mean"] is not None:
        lines.append(f"The sources had {h['source_spare_mean']:g} hours spare on an average shift"
                     + (", less than the cover asked of them on some shifts; the rest is counted as hires."
                        if past["capacity_short"] or (ahead and ahead["capacity_short"]) else "."))
    if ahead:
        lines.append(f"The weekly plan's next {ahead['days']} days ({ahead['first']} to {ahead['last']}) carry "
                     f"{round(ahead['factor'] * 100)}% of the volume against {'the window' if ahead['basis'] == 'window' else 'this week'}: "
                     f"{ahead['ct_people']} cross-trainees for its busy shifts"
                     + (f", {ahead['hire_people']} to hire." if ahead["hire_people"] else "."))
    if h.get("shared_by"):
        lines.append(f"{h['shared_by']} standards feed {h['process']} on this shift: together they need "
                     f"{h['whole_recommended']} (against {h['whole_target']}), split by what each one's sources can spare.")
    lines.append(f"Lean target: {h['recommended']} cross-trainee{'' if h['recommended'] == 1 else 's'} "
                 f"({'from the plan' if h['basis'] == 'plan' else 'from the last ' + str(past['days']) + ' shifts'}), "
                 f"against {h['target']} now"
                 + (f"; {h['hire']} to hire in {h['team']} beyond it." if h["hire"] else "."))
    return lines


# -- the quarter, looked back on ---------------------------------------------
#
# Targets are set from what happened, not from forecast volume: the site
# has teams that forecast (11 Dec). Week to week the replay judges the last
# eight weeks, the window a person's proficiency rests on (20 hours in 60
# days). When a quarter is done, quarter_review judges it whole: on each
# standard's shifts, the people its receiving team was short at its
# veterans' own pace on its busy days, once on the work planned (what was
# there to do) and once on the work processed, and the cross-trainees
# that covers from its sources' spare. That and no more keeps the veteran
# share high. The weekly operations plans uploaded give the department's
# planned units beside what its processes processed.

def _plan_paths(prep, p):
    """The plan's path keys for an LDIS process: the FCLM paths its stream
    map gives it, else its own name."""
    import ops_plan
    names = (prep.plan.get("paths") or {})
    found = None
    for process, fclm in names.items():
        if _key(process) == p:
            found = fclm
            break
    return [ops_plan.path_key(n) for n in (found or [prep.process_names.get(p, p)])]


def _plan_side(prep, p):
    sides = Counter(prep.plan.get("sides", {}).get(k) for k in _plan_paths(prep, p))
    sides.pop(None, None)
    return sides.most_common(1)[0][0] if sides else None


def quarter_of(day):
    """(label, first day, last day) of the calendar quarter holding `day`."""
    q = (day.month - 1) // 3
    start = date(day.year, 3 * q + 1, 1)
    end = (date(day.year + (q == 3), (3 * q + 3) % 12 + 1, 1)) - timedelta(days=1)
    return f"{day.year} Q{q + 1}", start, end


def last_quarters(today, n=4):
    """The last `n` quarters ended before `today`, most recent first."""
    out, day = [], quarter_of(today)[1] - timedelta(days=1)
    for _ in range(n):
        q = quarter_of(day)
        out.append(q)
        day = q[1] - timedelta(days=1)
    return out


def quarter_review(prep, paths, start, end, settings=None):
    """A recommended target for each standard over one finished quarter.

    `paths` are the standards as the workspace shows them: process,
    shift, source departments and current target. For each, the receiving
    team's busy-shift shortfall at its veterans' own pace, against who
    SSPOT rostered (labour_balance on the quarter's days), on the planned
    work and on the processed work, and the cross-trainees that covers
    from its sources (balance_for_cell's pool). The recommendation is the
    planned-work pool: a plan missed for want of people understates the
    need on processed work alone. A shift a machine capped was planned at
    what shipped, so it asks for nobody. Within the band of the current
    target it is kept: a target that moves a head a quarter is noise."""
    settings = dict(DEFAULTS, **(settings or {}))
    first, last = start.isoformat(), end.isoformat()

    def keep(d):
        return first <= d <= last
    planned = labour_balance(prep, settings, keep, "demand")
    processed = labour_balance(prep, settings, keep, "units")
    rows = []
    for path in paths:
        p = _key(path["process"])
        owner = prep.owner.get(p)
        sources = [_key(d) for d in path.get("source_departments") or () if _key(d) != owner]
        target = int(path.get("target") or 0)
        band = max(settings["band"], round(target * settings.get("band_pct", 10.0) / 100.0))
        bp = balance_for_cell(prep, planned, p, path["shift"], sources, target, band)
        bd = balance_for_cell(prep, processed, p, path["shift"], sources, target, band)
        dest = planned.get((owner, path["shift"])) if owner else None
        row = {"process": path["process"], "shift": path["shift"], "label": path.get("label"),
               "path_id": path.get("path_id"), "target": target, "band": band,
               "days": dest["days"] if dest else 0}
        if not bp or bp["pool_for_busy_days"] is None:
            row.update(verdict="no_data", recommended=None,
                       reason=("No volume for this process on the quarter's shifts." if not bp else
                               "None of its sources has people on this shift to measure."))
            rows.append(row)
            continue
        rec = bp["pool_for_busy_days"]
        verdict = "keep" if abs(rec - target) <= band else ("increase" if rec > target else "decrease")
        row.update(verdict=verdict, recommended=target if verdict == "keep" else rec,
                   pool_planned=rec, pool_processed=bd["pool_for_busy_days"] if bd else None,
                   short_days=bp["receiving_short_days"], short_busy=bp["receiving_short_busy"],
                   sources_spare=bp["sources_spare_on_short_days"],
                   veteran_share=bp["receiving_veteran_share"], team=bp["receiving_team"],
                   xt_hours_on_spare_days=bp["xt_hours_on_spare_days"])
        row["reason"] = quarter_reason(row)
        rows.append(row)
    covered = len({d for (d, s, p) in prep.pday if first <= d <= last})
    return {"rows": rows, "start": first, "end": last, "days_with_volume": covered,
            "days": (end - start).days + 1,
            "departments": _plan_vs_processed(prep, first, last) if prep.plan else []}


def quarter_reason(r):
    """The quarter's verdict in a sentence a senior can argue with."""
    vs = f" (veteran share {round(r['veteran_share'] * 100)}%)" if r.get("veteran_share") is not None else ""
    if not r["short_days"]:
        need = (f"{r['team']} had the people for its own planned work on every shift at its veterans' pace{vs}: "
                f"cross-trainees there covered absence, not volume.")
    else:
        need = (f"{r['team']} was short on {r['short_days']} of {r['days']} shifts at its veterans' pace, by up to "
                f"{r['short_busy']:g} on its busy ones{vs}; {r['pool_planned']} cross-trainees from its sources "
                f"cover that.")
    if r["pool_processed"] is not None and r["pool_processed"] != r["pool_planned"]:
        need += f" On the work processed alone it would be {r['pool_processed']}."
    if r["verdict"] == "keep":
        return need + f" The target of {r['target']} is within {r['band']} of that: keep it."
    if r["verdict"] == "decrease":
        return need + (f" A target of {r['target']} puts cross-trainees on work its veterans could do: "
                       f"lower it to {r['recommended']}.")
    return need + f" A target of {r['target']} leaves those shifts short: raise it to {r['recommended']}."


def _plan_vs_processed(prep, first, last):
    """Each department in the uploaded weekly plans over the quarter: the
    units planned (Assignments) beside the units its LDIS processes
    processed in FCLM, and how many of the quarter's days a plan covers.
    Processed counts only processes LDIS maps to that department, so it
    is that work's share of the plan, not the building's total."""
    out = []
    side_of = {}
    for (d, s, p) in prep.pday:
        if first <= d <= last and p not in side_of:
            side_of[p] = _plan_side(prep, p)
    for side, days in sorted((prep.plan.get("days") or {}).items()):
        planned_days = {d: v["assign"] for d, v in days.items() if first <= d <= last and v.get("assign")}
        if not planned_days:
            continue
        processed = sum((row.get("units") or 0.0) for (d, s, p), row in prep.pday.items()
                        if d in planned_days and side_of.get(p) == side)
        out.append({"department": side, "days": len(planned_days), "planned": round(sum(planned_days.values())),
                    "processed": round(processed),
                    "processes": sorted({prep.process_names.get(p, p) for p, sd in side_of.items() if sd == side})})
    return out


# -- one day, planned ahead ---------------------------------------------------

def measured_absence(prep, dept, shift):
    """Unplanned absence for a department on a shift, measured: of the
    person-days its people were scheduled in the window, the share with
    no hours booked. None when the calendar or the hours cannot say."""
    scheduled = absent = 0
    for login in prep.people.get((dept, shift), ()):
        code = prep.code.get(login)
        if code not in prep.calendar_codes:
            continue
        for d, s in prep.days:
            if s != shift or (code, d) not in prep.scheduled:
                continue
            scheduled += 1
            if login not in prep.present.get((d, s), ()):
                absent += 1
    return (100.0 * absent / scheduled, scheduled) if scheduled >= 20 else (None, scheduled)


def day_plan(prep, process, shift, day, volume, rate=None, absence_pct=None,
             other_volumes=None, settings=None):
    """How many veterans and cross-trainees there will be on one day, at
    what rates, what the lenders can spare after their own volume, what
    past days like it looked like, and the cheapest mix that covers it."""
    settings = dict(DEFAULTS, **(settings or {}))
    p = _key(process)
    owner = prep.owner.get(p)
    day_s = day.isoformat() if isinstance(day, date) else day
    length = prep.length(day_s, shift)
    weekday = date.fromisoformat(day_s).weekday()
    other_volumes = {(_key(k)): v for k, v in (other_volumes or {}).items()}

    def absence(dept):
        if absence_pct is not None:
            return absence_pct, "entered"
        measured, basis = measured_absence(prep, dept, shift)
        return (measured, "measured") if measured is not None else (settings["absence_pct"], "default")

    def headcount(logins, dept):
        sched = unknown = 0
        for l in logins:
            state = prep.is_scheduled(l, day_s)
            if state is None:
                unknown += 1
            elif state:
                sched += 1
        pct, how = absence(dept)
        return {"trained": len(logins), "scheduled": sched, "unknown": unknown,
                "absence_pct": round(pct, 1), "absence_basis": how,
                "available": round(sched * (1 - pct / 100.0), 1)}

    on_shift = lambda dept: {l for l in prep.people.get((dept, shift), ())}
    trained = prep.trained.get(p, set())
    vets = headcount(sorted(trained & on_shift(owner)), owner) if owner else None
    vet_rate = rate or prep.rate(p, "vet")[0] or prep.rate(p, "all")[0]
    xt_all = prep.rate(p, "xt")[0]

    lenders = []
    allowed = policy_for(prep, p, settings)
    for dept in sorted({prep.home_key[l] for l in trained if l in prep.home} - {owner}):
        people = trained & on_shift(dept)
        # A department the staffing policy keeps off this process is not
        # a lender, however many of its people are trained on it.
        if not people or (allowed is not None and dept not in allowed):
            continue
        hc = headcount(sorted(people), dept)
        dept_rate, basis = prep.rate(p, dept)
        # Its own work that day: the volume entered, else what its
        # processes averaged on the same weekday in the window.
        own = []
        need_hours = 0.0
        for q in prep.owned.get(dept, ()):
            if dept in other_volumes and len(prep.owned[dept]) == 1:
                vol, how = other_volumes[dept], "entered"
            elif (dept + "|" + q) in other_volumes:
                vol, how = other_volumes[dept + "|" + q], "entered"
            elif _model(prep, q, shift):
                vol, how = round(forecast_value(_model(prep, q, shift), day_s)), "forecast"
            else:
                samples = [prep.demand(prep.pday.get((d, shift, q))) for d, s in prep.days
                           if s == shift and date.fromisoformat(d).weekday() == weekday
                           and prep.pday.get((d, shift, q))]
                vol, how = (round(sum(samples) / len(samples)) if samples else 0), "same-weekday average"
            q_rate = prep.plan_rate(q)
            own.append({"process": prep.process_names.get(q, q), "volume": vol, "basis": how,
                        "rate": q_rate})
            if q_rate:
                need_hours += vol / q_rate
        everyone = headcount(sorted(on_shift(dept)), dept)
        need_heads = need_hours / length
        spare = everyone["available"] - need_heads
        lenders.append({
            "department": prep.departments.get(dept, dept), "key": dept, **hc,
            "rate": dept_rate or xt_all or vet_rate, "rate_hours": basis,
            "rate_assumed": dept_rate is None,
            "own_work": own, "own_need_heads": round(need_heads, 1),
            "people_available": everyone["available"], "spare": round(spare, 1),
            "deployable": 0 if prep.blocked(dept, shift, day_s) else max(0, math.floor(min(hc["available"], max(0.0, spare)))),
            "blocked": prep.blocked(dept, shift, day_s),
        })

    # The cheapest mix: veterans first (no move, no training), then the
    # lenders with the most to spare at the best rate.
    covered = (vets["available"] if vets else 0) * length * (vet_rate or 0)
    remaining = max(0.0, volume - covered)
    plan = []
    for lender in sorted(lenders, key=lambda x: (-(x["rate"] or 0) * (x["deployable"] > 0), -x["deployable"])):
        if remaining <= 0 or not lender["deployable"] or not lender["rate"]:
            continue
        heads = min(lender["deployable"], math.ceil(remaining / (length * lender["rate"])))
        plan.append({"department": lender["department"], "heads": heads})
        remaining -= heads * length * lender["rate"]
    shortfall_units = max(0.0, remaining)
    hire = math.ceil(shortfall_units / (length * vet_rate * (1 - absence(owner)[0] / 100.0))) \
        if shortfall_units and vet_rate and owner else 0

    # Past days like this one: same shift, volume within the band.
    history = []
    for d, s in prep.days:
        row = prep.pday.get((d, s, p))
        if s != shift or not row:
            continue
        demand = prep.demand(row)
        if not demand or abs(demand - volume) > volume * settings["similar_band"]:
            continue
        rows = prep.work.get((d, s, p), ())
        by_dept = Counter(prep.home_key.get(l, "") for l, _u, h in rows if h)
        met = not ((row.get("plan_units") and (row.get("units") or 0) < row["plan_units"] * 0.999)
                   or (row.get("plan_rate") and row.get("hours") and
                       (row.get("units") or 0) / row["hours"] < row["plan_rate"]))
        history.append({"day": d, "volume": round(demand), "met": met,
                        "vets": by_dept.get(owner, 0),
                        "xt": {prep.departments.get(k, k): v for k, v in by_dept.items() if k != owner}})
    met_days = [h for h in history if h["met"]]
    typical = None
    if met_days:
        xt_mean = Counter()
        for h in met_days:
            xt_mean.update(h["xt"])
        typical = {"vets": round(sum(h["vets"] for h in met_days) / len(met_days), 1),
                   "xt": {k: round(v / len(met_days), 1) for k, v in xt_mean.most_common()}}
    return {
        "process": prep.process_names.get(p, process), "owner": prep.departments.get(owner, owner),
        "shift": shift, "day": day_s, "weekday": date.fromisoformat(day_s).strftime("%A"),
        "volume": round(volume), "length": round(length, 2),
        "length_from_calendar": (day_s, shift) in prep.length_by_day,
        "vets": vets, "vet_rate": vet_rate, "xt_rate": xt_all,
        "hours_needed": round(volume / vet_rate, 1) if vet_rate else None,
        "vet_units": round(covered), "lenders": lenders, "plan": plan,
        "xt_heads": sum(x["heads"] for x in plan),
        "shortfall_units": round(shortfall_units), "hire": hire,
        "history": history, "history_met": len(met_days), "typical": typical,
    }


# -- the sample ----------------------------------------------------------------

DEFAULT_SITE = {
    # process: owning department. SCN2's own vocabulary, used only when a
    # site has not loaded Hours on Function yet.
    "processes": {"Pack Singles": "Pack Singles", "Pack Multis": "Pack Multis", "Pick": "RSP",
                  "Stow Each Nike": "RSP", "Each Receive": "Receive", "Chutings": "Chutings",
                  "SLAM KO": "Ship Dock"},
    "departments": ["Pack Singles", "Pack Multis", "RSP", "Receive", "Chutings", "Ship Dock", "OBPS"],
}


def sample_data(standards, owners=None, today=None, weeks=12, seed=7):
    """A complete, made-up site — roster, Hours on Function, shift
    calendar, process day and associate day — shaped exactly like the
    real files, so the page can be seen working before a site has sent
    its own. People are invented (logins 'smp00001'…): a performance
    figure must never be attached to a real person's login, even as a
    demonstration. Department and process names, and the standards, are
    the site's own where it has them, so the grid reads like home."""
    rnd = random.Random(seed)
    today = today or date.today()
    owners = dict(owners or {})
    for path in standards:
        if path.get("process") and path["process"] not in owners:
            owners[path["process"]] = DEFAULT_SITE["processes"].get(path["process"])
    if not owners:
        owners = dict(DEFAULT_SITE["processes"])
    for process, dept in list(owners.items()):
        if not dept:
            owners[process] = process        # a process nobody owns becomes its own department
    departments = sorted(set(owners.values()) | {s for p in standards for s in (p.get("source_departments") or [])}
                         | set(DEFAULT_SITE["departments"]))
    # Every department has work of its own. One that owned nothing would
    # look idle every day and be the answer to every "who can lend?",
    # which says something about the sample, not about cross-training.
    by_owner = {d: p for p, d in DEFAULT_SITE["processes"].items()}
    for dept in departments:
        if dept not in owners.values():
            name = by_owner.get(dept)
            owners[name if name and name not in owners else f"{dept} work"] = dept

    plan_rate = {p: rnd.choice([95, 110, 125, 140]) for p in owners}
    weekday_factor = [1.1, 1.05, 1.0, 1.0, 1.05, 0.92, 0.88]
    hours_per_shift = {"early": 8.75, "late": 8.75, "night": 8.5}
    presence = 5 / 7 * 0.93                    # five days in seven, 7% absent

    # Codes: three per shift, each working five days and resting on two
    # consecutive ones, staggered so the site runs seven days.
    codes = {s: [f"{s[0].upper()}SMP{k}" for k in range(3)] for s in SHIFTS}
    codes["early"].append("DSMPC")            # a Central code, as SSPOT has
    pattern = {"early": "Day", "late": "Mid", "night": "Night"}
    rest = {code: {(k * 2 + i) % 7 for i in range(2)} for s in SHIFTS for k, code in enumerate(codes[s])}

    # People: every department staffs each process it owns on every shift,
    # plus enough over that to lend what its standards ask of it — a
    # department named as the source of 50 cross-trainees is, on a real
    # site, one big enough to have them.
    lends = defaultdict(float)
    for path in standards:
        sources = [x for x in path.get("source_departments") or [] if x and x != owners.get(path.get("process"))]
        for src in sources:
            lends[(src, path.get("shift"))] += (path.get("target") or 0) / len(sources)
    roster, hours_rows, people = [], [], defaultdict(list)
    per_process = {}
    counter = 0
    for dept in departments:
        processes = [p for p, d in owners.items() if d == dept]
        for s in SHIFTS:
            for p in processes:
                per_process[(p, s)] = rnd.randint(22, 40)
            size = sum(per_process[(p, s)] for p in processes) + int(lends[(dept, s)] * rnd.uniform(0.9, 1.5))
            for _ in range(size):
                counter += 1
                login = f"smp{counter:05d}"
                code = rnd.choice(codes[s])
                people[(dept, s)].append(login)
                roster.append({"employee_login": login, "shift_pattern": code, "shift": s})
                for p in processes:
                    hours_rows.append({"employee_login": login, "fclm_mapped": dept, "merged_function": p,
                                       "trained_status": "Trained", "shift_pattern": code, "shift": s})
    code_of = {r["employee_login"]: r["shift_pattern"] for r in roster}

    # Cross-training, as the standards describe it, and each standard's
    # target per process and shift.
    targets = defaultdict(float)
    for path in standards:
        p, s = path.get("process"), path.get("shift")
        if not p or s not in SHIFTS:
            continue
        targets[(p, s)] += path.get("target") or 0
        sources = [x for x in path.get("source_departments") or [] if x and x != owners.get(p)]
        for src in sources:
            pool = people.get((src, s), [])
            n = min(len(pool), max(2, int((path.get("target") or 6) / max(1, len(sources)) * rnd.uniform(0.7, 1.1))))
            for login in rnd.sample(pool, n):
                hours_rows.append({"employee_login": login, "fclm_mapped": src, "merged_function": p,
                                   "trained_status": "Trained", "shift_pattern": code_of[login], "shift": s})
    trained = defaultdict(set)
    home = {}
    for r in hours_rows:
        home[r["employee_login"]] = r["fclm_mapped"]
        if r.get("merged_function"):
            trained[r["merged_function"]].add(r["employee_login"])

    # Demand. A process with a standard needs its veterans plus roughly
    # its target's worth of cross-trainees — times a factor that leaves
    # most standards about right and some clearly too high or too low,
    # because that mix is what a real site shows. A process nobody
    # cross-trains into keeps its own people at 55–90% busy, which is
    # what decides whether its department can lend.
    demand_mean = {}
    for (p, s), n in per_process.items():
        rate, length = plan_rate[p], hours_per_shift[s]
        own = n * presence * length * rate
        if targets.get((p, s)):
            factor = rnd.choice([0.4, 1.0, 1.0, 1.0, 1.0, 1.7])
            xt = targets[(p, s)] * presence * 0.82 * length * rate * factor * 0.92
            demand_mean[(p, s)] = own * 0.85 + xt
        else:
            demand_mean[(p, s)] = own * rnd.uniform(0.55, 0.9)

    start = today - timedelta(weeks=weeks)
    calendar, process_day, associate_day = [], [], []
    personal = {l: rnd.uniform(0.92, 1.1) for l in home}
    for offset in range((today - start).days + 28):
        d = start + timedelta(days=offset)
        ds = d.isoformat()
        for s in SHIFTS:
            for code in codes[s]:
                if d.weekday() not in rest[code]:
                    calendar.append({"shift_code": code, "side": "OB", "shift": s, "work_date": ds,
                                     "pattern": "Central" if code == "DSMPC" else pattern[s],
                                     "hours": hours_per_shift[s]})
        if d >= today:
            continue                          # the calendar runs ahead; history does not
        for s in SHIFTS:
            length = hours_per_shift[s]
            # A set, for membership; iterated sorted below, because the
            # order a set comes out in follows the hash seed, and the
            # sample's crews were drawn from it: two web workers showed
            # the same "sample" with different verdicts.
            present = {l for (dept, sh), logins in people.items() if sh == s for l in logins
                       if d.weekday() not in rest[code_of[l]] and rnd.random() > 0.07}
            busy = set()
            demand = {p: round(demand_mean[(p, s)] * weekday_factor[d.weekday()] * rnd.uniform(0.88, 1.12))
                      for p in owners if (p, s) in demand_mean}
            done = defaultdict(float)
            worked = defaultdict(float)

            def book(login, p, factor):
                u = length * plan_rate[p] * personal[login] * factor
                associate_day.append({"work_date": ds, "shift": s, "employee_login": login, "process": p,
                                      "units": round(u), "hours": length})
                busy.add(login)
                done[p] += u
                worked[p] += length
            # Sorted once for the day and shift: the draw must not follow the
            # hash seed, and sorting per process cost 15,000 sorts a load.
            in_order = sorted(present)
            # First every department covers its own work with its own people...
            for p in demand:
                crew = [l for l in in_order if home[l] == owners[p] and l in trained[p] and l not in busy]
                rnd.shuffle(crew)
                for l in crew:
                    if done[p] >= demand[p]:
                        break
                    book(l, p, 1.0)
            # ...then what is left is covered by cross-trainees whose own
            # department did not need them, as far as there are any.
            for p in demand:
                movers = [l for l in in_order if home[l] != owners[p] and l in trained[p] and l not in busy]
                rnd.shuffle(movers)
                for l in movers:
                    if done[p] >= demand[p]:
                        break
                    book(l, p, 0.82)
                process_day.append({"work_date": ds, "shift": s, "process": p, "department": owners[p],
                                    "units": round(done[p]), "hours": round(worked[p], 1),
                                    "plan_units": demand[p], "plan_rate": plan_rate[p]})
            # Everyone else who came in booked indirect time. A real
            # associate-day file should carry these hours too: without
            # them a person who came in and was not needed on a process
            # looks absent, and their department looks shorter than it was.
            for l in sorted(present - busy):
                associate_day.append({"work_date": ds, "shift": s, "employee_login": l,
                                      "process": "Indirect", "units": 0, "hours": length})
    return {"roster": roster, "hours": hours_rows, "calendar": calendar,
            "process_day": process_day, "associate_day": associate_day}


# -- labour mix: who worked each process, and how fast, against plan ---------

PERIOD_KINDS = ("day", "week", "month", "quarter")
SHIFT_GROUPS = ("early", "late", "night", "central")


def period_key(day, kind):
    d = date.fromisoformat(day) if isinstance(day, str) else day
    if kind == "day":
        return d.isoformat()
    if kind == "week":
        return (d - timedelta(days=d.weekday())).isoformat()
    if kind == "month":
        return f"{d.year}-{d.month:02d}"
    return f"{d.year}-Q{(d.month - 1) // 3 + 1}"


def period_bounds(key, kind):
    """First and last day of a period, inclusive, as ISO dates."""
    if kind == "day":
        return key, key
    if kind == "week":
        start = date.fromisoformat(key)
        return start.isoformat(), (start + timedelta(days=6)).isoformat()
    if kind == "month":
        year, month = int(key[:4]), int(key[5:7])
        nxt = date(year + (month == 12), month % 12 + 1, 1)
        return date(year, month, 1).isoformat(), (nxt - timedelta(days=1)).isoformat()
    year, quarter = int(key[:4]), int(key[-1])
    first = date(year, 3 * quarter - 2, 1)
    nxt = date(year + (quarter == 4), (3 * quarter) % 12 + 1, 1)
    return first.isoformat(), (nxt - timedelta(days=1)).isoformat()


def period_label(key, kind):
    start, end = (date.fromisoformat(x) for x in period_bounds(key, kind))
    if kind == "day":
        return start.strftime("%a %-d %b %Y")
    if kind == "week":
        if start.month == end.month:
            return f"{start.day}–{end.day} {end.strftime('%b %Y')}"
        return f"{start.strftime('%-d %b')}–{end.strftime('%-d %b %Y')}"
    if kind == "month":
        return start.strftime("%B %Y")
    return f"Q{key[-1]} {key[:4]}"


def available_periods(prep, kind, limit=12):
    """The periods the associate-day data covers, newest first, and the
    one to show by default: the newest that has finished, so a week read
    on its Tuesday does not compare two days against a whole plan."""
    days = sorted({d for (d, _s, _p) in prep.work})
    keys = sorted({period_key(d, kind) for d in days}, reverse=True)[:limit]
    today = prep.today.isoformat()
    finished = [k for k in keys if period_bounds(k, kind)[1] < today]
    return keys, (finished[0] if finished else (keys[0] if keys else None))


def _mix_bucket():
    """hours, units, planned units (hours × plan), people, units and hours
    on work that had a plan."""
    return [0.0, 0.0, 0.0, set(), 0.0, 0.0]


def labour_mix(prep, start, end, department=None, shift=None):
    """Hours and rate against plan, veterans against cross-trainees, per
    process and shift, and summed per shift.

    Veterans are the process's home department; cross-trainees are
    everyone else with a known home department. Rate against plan is
    units over (hours times each process's own planned rate), so a shift
    total weighs every process by its own plan rather than averaging
    rates that mean different things. Indirect time and processes with no
    owner are left out; hours from people with no home department are
    counted and reported, not guessed into either group."""
    plan_any = defaultdict(list)
    for (_d, _s, p), row in prep.pday.items():
        if row.get("plan_rate"):
            plan_any[p].append(row["plan_rate"])
    plan_any = {p: _median(v) for p, v in plan_any.items()}
    dept_key = _key(department) if department else None

    cells = {}
    unknown_hours = 0.0
    for (d, s, p), rows in prep.work.items():
        if not (start <= d <= end):
            continue
        owner = prep.owner.get(p)
        if not owner or p not in plan_any and not prep.pday.get((d, s, p)):
            continue
        if dept_key and owner != dept_key:
            continue
        day_row = prep.pday.get((d, s, p))
        plan = (day_row or {}).get("plan_rate") or plan_any.get(p)
        for login, units, hours in rows:
            if not hours:
                continue
            group = "central" if (prep.code.get(login), d) in prep.central else s
            if shift and group != shift:
                continue
            home = prep.home_key.get(login, "")
            if not home:
                unknown_hours += hours
                continue
            side = "vet" if home == owner else "xt"
            c = cells.setdefault((p, group), {
                "vet": _mix_bucket(), "xt": _mix_bucket(),
                "plan_hours": 0.0, "plan_weighted": 0.0, "by_dept": defaultdict(_mix_bucket)})
            for bucket in (c[side],) + ((c["by_dept"][home],) if side == "xt" else ()):
                bucket[0] += hours
                bucket[1] += units
                bucket[3].add(login)
                # Against plan only where there is one: units from hours
                # with no plan once went into the top of "% of plan" and
                # nothing into the bottom, so a shift at 100% on its one
                # planned process read 200% overall.
                if plan:
                    bucket[2] += hours * plan
                    bucket[4] += units
                    bucket[5] += hours
            if plan:
                c["plan_hours"] += hours
                c["plan_weighted"] += hours * plan

    def figures(bucket):
        hours, units, planned, people, planned_units, planned_hours = bucket
        return {"hours": round(hours, 1), "people": len(people),
                "rate": round(units / hours, 1) if hours else None,
                "pct": round(100 * planned_units / planned, 1) if planned else None,
                # The share of these hours "% of plan" rests on: under 1, the
                # percentage covers only part of the work.
                "plan_cover": round(planned_hours / hours, 3) if hours else None}

    detail = []
    totals = {}
    for (p, group), c in cells.items():
        vet, xt = figures(c["vet"]), figures(c["xt"])
        total = vet["hours"] + xt["hours"]
        detail.append({
            "process": prep.process_names.get(p, p), "department": prep.departments.get(prep.owner[p], prep.owner[p]),
            "shift": group, "vet": vet, "xt": xt,
            "vet_share": round(vet["hours"] / total, 3) if total else None,
            "xt_share": round(xt["hours"] / total, 3) if total else None,
            "plan": round(c["plan_weighted"] / c["plan_hours"], 1) if c["plan_hours"] else None,
            "by_dept": sorted(({"department": prep.departments.get(k, k), **figures(v)}
                               for k, v in c["by_dept"].items()), key=lambda x: -x["hours"]),
        })
        t = totals.setdefault(group, {"vet": _mix_bucket(), "xt": _mix_bucket()})
        for side in ("vet", "xt"):
            for i in (0, 1, 2, 4, 5):
                t[side][i] += c[side][i]
            t[side][3] |= c[side][3]
    overview = []
    for group in SHIFT_GROUPS:
        if group not in totals:
            continue
        vet, xt = figures(totals[group]["vet"]), figures(totals[group]["xt"])
        total = vet["hours"] + xt["hours"]
        overview.append({"shift": group, "vet": vet, "xt": xt,
                         "vet_share": round(vet["hours"] / total, 3) if total else None,
                         "xt_share": round(xt["hours"] / total, 3) if total else None})
    # Processes that lean on cross-trainees first, most cross-trained
    # hours at the top, so the rows shown before "View all" are the ones
    # this page is about; a process's shifts stay together.
    xt_by_process = defaultdict(float)
    for r in detail:
        xt_by_process[r["process"]] += r["xt"]["hours"]
    detail.sort(key=lambda r: (-xt_by_process[r["process"]], r["process"].lower(), SHIFT_GROUPS.index(r["shift"])))
    return {"overview": overview, "detail": detail, "unknown_hours": round(unknown_hours, 1),
            "start": start, "end": end}


# -- learning from the past: forecasts, and the future days they make ---------
#
# "Learn from the past" here means a model fitted to the site's own
# history and graded on weeks it did not see, so every forecast comes
# with how wrong it has been. It is deliberately small enough to explain
# in one sentence on the page:
#
#     the average of the last two weeks, with each weekday's usual share
#     of the week, and the trend of the last eight weeks at half
#     strength (capped at ±5% a week).
#
# A language model is not asked for volumes: it cannot be graded on held-
# out weeks the way this can, and a number nobody can check is the thing
# this page exists to avoid. It explains the result instead.

FORECAST = {"level_days": 14, "trend_weeks": 8, "trend_damping": 0.5, "trend_cap": 0.05,
            "profile_shrink": 3, "backtest_weeks": 4, "min_days": 14}


def history_series(prep, process, shift, before=None):
    """(date, units) for every past day the process ran on that shift.

    Planned units where the data has them, actual units otherwise. On a
    day the floor was short, units done is less than the work there was,
    so a forecast learned from it reads every shortfall as the normal
    volume and recommends fewer cross-trainees than the work needs. With
    FCLM alone there is no planned volume, so that bias remains; the
    page says which a forecast was learned from."""
    before = before or prep.today.isoformat()
    out = []
    for (d, s, p), row in prep.pday.items():
        if p == process and s == shift and d < before:
            value = row.get("plan_units") or row.get("units") or 0
            if value > 0:
                out.append((d, float(value)))
    return sorted(out)


def fit_forecast(series):
    """The model above, from (date, units) pairs. None with too little
    history to say anything."""
    if len(series) < FORECAST["min_days"]:
        return None
    by_wd = defaultdict(list)
    for d, v in series:
        by_wd[date.fromisoformat(d).weekday()].append(v)
    overall = sum(v for _d, v in series) / len(series)
    k = FORECAST["profile_shrink"]
    profile = [((sum(by_wd[w]) / len(by_wd[w]) / overall) * len(by_wd[w]) + k) / (len(by_wd[w]) + k)
               if by_wd[w] else 1.0 for w in range(7)]
    deseason = [(d, v / profile[date.fromisoformat(d).weekday()]) for d, v in series]
    last = date.fromisoformat(series[-1][0])
    recent = [x for d, x in deseason if (last - date.fromisoformat(d)).days < FORECAST["level_days"]]
    level = sum(recent) / len(recent)
    weekly = defaultdict(list)
    for d, x in deseason:
        weeks_back = (last - date.fromisoformat(d)).days // 7
        if weeks_back < FORECAST["trend_weeks"]:
            weekly[weeks_back].append(x)
    points = [(-wb, sum(xs) / len(xs)) for wb, xs in weekly.items() if len(xs) >= 3]
    trend = 0.0
    if len(points) >= 3:
        mx = sum(p[0] for p in points) / len(points)
        my = sum(p[1] for p in points) / len(points)
        den = sum((p[0] - mx) ** 2 for p in points)
        if den and my:
            trend = (sum((p[0] - mx) * (p[1] - my) for p in points) / den) / my * FORECAST["trend_damping"]
            trend = max(-FORECAST["trend_cap"], min(FORECAST["trend_cap"], trend))
    return {"profile": profile, "level": level, "trend": trend, "last": last.isoformat(), "days": len(series)}


def forecast_value(model, day):
    d = date.fromisoformat(day) if isinstance(day, str) else day
    weeks = (d - date.fromisoformat(model["last"])).days / 7.0
    return model["level"] * (1 + model["trend"]) ** weeks * model["profile"][d.weekday()]


def backtest(prep, process, shift):
    """How wrong the forecast has been: refit as of each of the last few
    weeks and predict the week after, on days it did not see. Returns
    accuracy (1 - weighted absolute error), and the 10th/90th percentile
    of the relative error, which is the band the page prints."""
    series = history_series(prep, process, shift)
    if len(series) < FORECAST["min_days"] + 7:
        return None
    last = date.fromisoformat(series[-1][0])
    abs_err = total = 0.0
    rel = []
    for k in range(1, FORECAST["backtest_weeks"] + 1):
        cutoff = (last - timedelta(days=7 * k)).isoformat()
        model = fit_forecast([x for x in series if x[0] <= cutoff])
        if not model:
            continue
        horizon_end = (date.fromisoformat(cutoff) + timedelta(days=7)).isoformat()
        for d, v in series:
            if cutoff < d <= horizon_end:
                pred = forecast_value(model, d)
                abs_err += abs(v - pred)
                total += v
                if pred:
                    rel.append((v - pred) / pred)
    if not total or len(rel) < 5:
        return None
    rel.sort()
    q = lambda f: rel[min(len(rel) - 1, max(0, int(round(f * (len(rel) - 1)))))]
    return {"accuracy": round(1 - abs_err / total, 3), "low": round(q(0.1), 3), "high": round(q(0.9), 3),
            "days": len(rel)}


def _model(prep, process, shift):
    cache = prep.__dict__.setdefault("_models", {})
    if (process, shift) not in cache:
        cache[(process, shift)] = fit_forecast(history_series(prep, process, shift))
    return cache[(process, shift)]


def forecast_table(prep, processes=None, start=None, weeks=4):
    """Per process and shift: the forecast average units a day over the
    horizon, and how accurate the model has been. What the scenario
    editor shows beside each input."""
    start = start or prep.today
    dates = [start + timedelta(days=i) for i in range(7 * weeks)]
    rows = []
    for p in sorted(processes or prep.process_names, key=lambda x: prep.process_names.get(x, x).lower()):
        for s in SHIFTS:
            model = _model(prep, p, s)
            if not model:
                continue
            avg = sum(forecast_value(model, d) for d in dates) / len(dates)
            planned = sum(1 for (d, sh, q), r in prep.pday.items() if q == p and sh == s and r.get("plan_units"))
            rows.append({"process": prep.process_names.get(p, p), "key": p, "shift": s,
                         "learned_from": "planned units" if planned >= model["days"] / 2 else "units done",
                         "forecast": round(avg), "trend_pct": round(model["trend"] * 100, 1),
                         "history_days": model["days"], "quality": backtest(prep, p, s),
                         "plan_rate": prep.plan_rate(p)})
    return rows


def scenario_dates(scenario):
    start = date.fromisoformat(scenario["start"])
    return [start + timedelta(days=i) for i in range(7 * int(scenario.get("weeks") or 4))]


def scenario_window(scenario):
    dates = scenario_dates(scenario)
    return (dates[0].isoformat(), dates[-1].isoformat())


def scenario_demand(prep, scenario, process, shift, day):
    """Units a process is expected to need on a future day: the planned
    average a day entered for the scenario, spread over the week by the
    process's own weekday pattern, else the forecast; times the
    scenario's multiplier."""
    line = (scenario.get("lines") or {}).get((process, shift)) or {}
    model = _model(prep, process, shift)
    mult = float(scenario.get("multiplier") or 1.0)
    if line.get("planned_units"):
        profile = model["profile"][day.weekday()] if model else 1.0
        return float(line["planned_units"]) * profile * mult
    return forecast_value(model, day) * mult if model else 0.0


def scenario_plan_rate(prep, scenario, process, shift):
    line = (scenario.get("lines") or {}).get((process, shift)) or {}
    return line.get("plan_rate") or prep.plan_rate(process)


def _profile(prep, kind, key, weekday):
    """Presence share and shift length by weekday, learned from the
    history window; the future has no attendance yet, so a Tuesday is
    expected to look like the Tuesdays before it."""
    cache = prep.__dict__.setdefault("_profiles", {})
    ck = (kind, key, weekday)
    if ck not in cache:
        values = []
        for d, s in prep.days:
            if date.fromisoformat(d).weekday() != weekday:
                continue
            if kind == "presence" and s == key[1]:
                values.append(prep.presence_share(key[0], d, s))
            elif kind == "length" and s == key:
                values.append(prep.length(d, s))
        if kind == "presence":
            cache[ck] = sum(values) / len(values) if values else None
        else:
            cache[ck] = _median(values) or prep.shift_hours
    return cache[ck]


def presence_profile(prep, dept, shift, weekday):
    value = _profile(prep, "presence", (dept, shift), weekday)
    if value is None:
        overall = [v for v in (_profile(prep, "presence", (dept, shift), w) for w in range(7) if w != weekday)
                   if v is not None]
        return sum(overall) / len(overall) if overall else 0.0
    return value


def _historical_peak(prep, process, shift):
    owner = prep.owner.get(process)
    peak = 0
    for (d, s, p), rows in prep.work.items():
        if p == process and s == shift:
            peak = max(peak, sum(1 for l, _u, h in rows if h and prep.home_key.get(l, "") != owner))
    return peak


SCENARIO_VARIANTS = 8


def _weekday_mean(prep, process, shift, weekday):
    cache = prep.__dict__.setdefault("_wd_means", {})
    key = (process, shift, weekday)
    if key not in cache:
        values = [v for d, v in history_series(prep, process, shift) if date.fromisoformat(d).weekday() == weekday]
        cache[key] = sum(values) / len(values) if values else None
    return cache[key]


def _swing(prep, process, shift, past_day):
    """How far a past day's volume sat from its weekday's usual: 1.12 for
    a day 12% busier than the average Tuesday."""
    row = prep.pday.get((past_day, shift, process))
    mean = _weekday_mean(prep, process, shift, date.fromisoformat(past_day).weekday())
    # The same measure the weekday mean is taken of (history_series):
    # planned units where there are any. Dividing units done by a mean of
    # planned units read every short day as a quiet one and took a fifth
    # off every scenario's volume (found 27 Nov, comparing a forecast
    # scenario cell by cell with the replay of the same weeks).
    value = (row or {}).get("plan_units") or (row or {}).get("units")
    return value / mean if value and mean else 1.0


def scenario_days(prep, process, shift, sources, vet_rate, xt_rates, scenario):
    """The scenario's future shifts, in the shape the replay uses, so the
    same verdict rules judge them.

    Each future day is played out once for each of the last eight past
    days on the same weekday: with that day's swing in volume (for this
    process and for every lender's own work) and that day's attendance
    in every department. An average Tuesday never happens, and a plan
    judged against one is judged against the only day cross-trainees are
    not needed for; this way a scenario inherits the variability the
    site has actually shown, and a target that covers 95% of these
    covers the bad Tuesdays too."""
    owner = prep.owner.get(process)
    trained = prep.trained.get(process, set())
    owner_people = prep.people.get((owner, shift), set())
    vets_on_record = len(owner_people & trained) if trained else len(owner_people)
    past_by_wd = defaultdict(list)
    for d, s in sorted(prep.days, reverse=True):
        if s == shift:
            past_by_wd[date.fromisoformat(d).weekday()].append(d)
    days = []
    for day in scenario_dates(scenario):
        base = scenario_demand(prep, scenario, process, shift, day)
        if base <= 0:
            continue
        wd = day.weekday()
        length = prep.length_by_day.get((day.isoformat(), shift)) or _profile(prep, "length", shift, wd)
        pasts = past_by_wd.get(wd, [])[:SCENARIO_VARIANTS] or [None]
        for past in pasts:
            def demand_of(q):
                value = scenario_demand(prep, scenario, q, shift, day)
                return value * (_swing(prep, q, shift, past) if past else 1.0)

            def share(dept):
                return prep.presence_share(dept, past, shift) if past else presence_profile(prep, dept, shift, wd)
            own_hours = {}
            for q in prep.owned.get(owner, ()):
                rate = scenario_plan_rate(prep, scenario, q, shift)
                if rate:
                    own_hours[q] = demand_of(q) / rate
            split = own_hours.get(process, 0) / sum(own_hours.values()) if sum(own_hours.values()) else 1.0
            vets = vets_on_record * share(owner) * split
            spare = {}
            for S in sources:
                need = 0.0
                for q in prep.owned.get(S, ()):
                    rate = scenario_plan_rate(prep, scenario, q, shift)
                    if rate:
                        need += demand_of(q) / rate
                spare[S] = len(prep.people.get((S, shift), ())) * share(S) - need / length
                if prep.blocked(S, shift, day):
                    spare[S] = min(spare[S], 0.0)
            days.append({
                "day": day.isoformat(), "as_on": past, "demand": demand_of(process), "length": length,
                "owner_share": share(owner), "vet_output": vets * length * (vet_rate or 0.0), "vets": vets,
                "share": {S: share(S) for S in sources}, "spare": spare, "rate": xt_rates,
                "missed": False, "xt_working": 0, "xt_by_dept": {},
            })
    return days


def forecast_scenario(prep, weeks=4, start=None):
    """The scenario nobody has to write: the forecast itself, from
    tomorrow, for the next few weeks."""
    start = start or (prep.today + timedelta(days=1))
    return {"id": "forecast", "name": f"Forecast, next {weeks} weeks", "start": start.isoformat(),
            "weeks": weeks, "multiplier": 1.0, "lines": {}}



# -- outcomes: did a recommendation that was applied do what it said? --------

def coverage_since(prep, process, shift, sources, target, since, settings=None):
    """The coverage a standard actually achieved on the past shifts since
    `since`, at `target`: the replay, run only over the days after the
    change. Returns (coverage, shifts) or (None, 0) with too few days."""
    process = _key(process)
    source_keys = [_key(S) for S in sources if _key(S) and _key(S) != prep.owner.get(process)]
    vet_rate = prep.rate(process, "vet")[0] or prep.rate(process, "all")[0]
    xt_all = prep.rate(process, "xt")[0]
    rates = {S: prep.rate(process, S)[0] or xt_all or vet_rate for S in source_keys}
    days = [d for d in _replay_days(prep, process, shift, source_keys, vet_rate, rates) if d["day"] >= since]
    if len(days) < 5 or not vet_rate:
        return None, len(days)
    weights = {S: 1 / len(source_keys) for S in source_keys} if source_keys else {}
    return _coverage(days, target, weights), len(days)
