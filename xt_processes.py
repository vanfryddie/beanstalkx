"""Process families used when reporting cross-training standards."""
from collections import defaultdict


PACK_SINGLES = "Pack Singles"
SM_JOBS = ("SM1", "SM2", "SM MIX")
SM_NAMES = {
    "pack singles": PACK_SINGLES, "sm": PACK_SINGLES,
    "sm1": "SM1", "sp - sm1": "SM1",
    "sm2": "SM2", "sp - sm2": "SM2",
    "sm mix": "SM MIX",
}


def is_sm(process):
    return (process or "").strip().lower() in SM_NAMES


def standard_process(process):
    return PACK_SINGLES if is_sm(process) else process


def _roll_up_rows(rows, dimensions, totals, process_totals=False):
    """Use a reported parent total or its detail, without adding both."""
    grouped = defaultdict(dict)
    other = []
    for row in rows:
        name = row["process"].strip().lower()
        member = SM_NAMES.get(name)
        if not member:
            other.append(row)
            continue
        key = tuple(str(row[field]).lower() for field in dimensions)
        parts = grouped[key]
        previous = parts.get(member)
        if previous is None or (row.get("uploaded_at") or "", name) > (
                previous.get("uploaded_at") or "", previous["process"].strip().lower()):
            parts[member] = row
    for parts in grouped.values():
        parent = parts.get(PACK_SINGLES)
        if parent:
            other.append(dict(parent, process=PACK_SINGLES))
            continue
        members = list(parts.values())
        merged = dict(members[0], process=PACK_SINGLES)
        for field in totals:
            values = [r.get(field) for r in members]
            merged[field] = sum(values) if all(v is not None for v in values) else None
        if process_totals:
            departments = {r["department"].strip().lower(): r["department"] for r in members if r.get("department")}
            merged["department"] = next(iter(departments.values())) if len(departments) == 1 else None
            merged["owner_conflict"] = len(departments) > 1
            planned_hours = [r["plan_units"] / r["plan_rate"] if r.get("plan_units") is not None and r.get("plan_rate") else None
                             for r in members]
            merged["plan_rate"] = (
                merged["plan_units"] / sum(planned_hours)
                if all(h is not None for h in planned_hours) and sum(planned_hours) > 0
                else members[0].get("plan_rate") if len(members) == 1 else None
            )
        other.append(merged)
    return other


def roll_up_sm_history(data):
    """Prepare combined SM evidence while keeping source reports intact."""
    owners = data.get("owner_overrides") or {}
    normalized_owners = {process: dept for process, dept in owners.items() if not is_sm(process)}
    owners_by_name = {process.strip().lower(): dept for process, dept in owners.items()}
    owner = owners_by_name.get("pack singles") or owners_by_name.get("sm")
    if not owner:
        previous = {dept.strip().lower(): dept for process, dept in owners_by_name.items() if is_sm(process) and dept}
        if len(previous) == 1:
            owner = next(iter(previous.values()))
    if owner:
        normalized_owners[PACK_SINGLES] = owner
    return dict(data,
                hours=[dict(row, merged_function=PACK_SINGLES) if is_sm(row.get("merged_function")) else row
                       for row in data.get("hours", ())],
                process_day=_roll_up_rows(data.get("process_day", ()), ("work_date", "shift"),
                                          ("units", "hours", "plan_units"), process_totals=True),
                associate_day=_roll_up_rows(data.get("associate_day", ()), ("work_date", "shift", "employee_login"),
                                            ("units", "hours")),
                owner_overrides=normalized_owners,
                # Capped shifts are found per stream, then per process:
                # the SM streams count toward Pack Singles like their hours.
                capacity=dict(data["capacity"], streams=[
                    dict(r, process=standard_process(r.get("process"))) for r in data["capacity"].get("streams") or ()])
                if data.get("capacity") else None,
                # The weekly plan's paths: the SM jobs' FCLM paths are Pack
                # Singles' too.
                plan=dict(data["plan"], paths=_roll_up_paths(data["plan"].get("paths") or {}))
                if data.get("plan") else None)


def _roll_up_paths(paths):
    out = {}
    for process, names in paths.items():
        out.setdefault(standard_process(process), set()).update(names)
    return {p: sorted(v) for p, v in out.items()}
