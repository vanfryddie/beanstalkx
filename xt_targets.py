"""Path-level replay for configured cross-training standards."""
from collections import Counter, defaultdict
from datetime import date
from math import ceil

import xt_labour
import xt_planning as planning
import xt_processes


class TargetReview(xt_labour.Review):
    def __init__(self, prep, settings, plans):
        super().__init__(prep, settings, plans)
        self.booked = defaultdict(Counter)
        self.booked_process = defaultdict(Counter)
        for (day, shift, process), rows in prep.work.items():
            if prep.window_start <= day < prep.window_end:
                for person, _, hours in rows:
                    self.booked[day, shift][person] += hours
                    self.booked_process[day, shift, process][person] += hours
        self.spare_cache = {}

    @staticmethod
    def _rate(sums):
        if sums["hours"] < xt_labour.MIN_RATE_HOURS:
            return None
        return sums["units"] / sums["hours"]

    def _available_hours(self, day, shift, process, person, length):
        elsewhere = self.booked[day, shift][person] - self.booked_process[day, shift, process][person]
        return max(0, length - elsewhere)

    def evaluate_path(self, path, sibling_sources):
        prep = self.prep
        p, q, shift = path["process_key"], path["qualification_key"], path["shift"]
        target, trained = path["target"], path["trained"]
        owner = prep.owner.get(p)
        sources = set(path["source_keys"])
        allowed = planning.policy_for(prep, p, self.settings)
        if path.get("qualification_jobs"):
            for name in xt_processes.SM_NAMES:
                rule = self.settings.get("policies", {}).get(f"process:{name}")
                if rule is not None:
                    permitted = set(rule) or ({owner} if owner else set())
                    allowed = permitted if allowed is None else allowed & permitted
        pool = {d: prep.people.get((d, shift), set()) for d in sources | sibling_sources | {owner}}
        # The approved definition controls which qualification is counted.
        # An operational alias links volume and hours, never the trained count.
        path_qualified = prep.trained_by_shift.get((q, shift), set())
        operational_qualified = path_qualified | prep.trained_by_shift.get((p, shift), set())
        qual = {d: people & (path_qualified if d in sources else operational_qualified)
                for d, people in pool.items()}
        pool_size = sum(len(pool[d]) for d in sources)
        qualified = sum(len(qual[d]) for d in sources)
        peers = sibling_sources - sources - {owner}
        home_path = owner is not None and owner in sources
        minimum, bar = self.settings["min_shifts"], self.settings["coverage_bar"]
        peer_permitted = {d for d in peers if allowed is None or d in allowed}
        rates = {d: self._rate(self.rates[p, shift][d]) for d in sources | peer_permitted | {owner}}
        route_rate_sums = Counter()
        for d in sources:
            route_rate_sums.update(self.rates[p, shift][d])
        route_uph = self._rate(route_rate_sums)

        days, actual_units, actual_worked, planned_rates = [], [], [], []
        planned_count = measured_count = hit_count = rate_misses = peak = usable_days = 0
        home_attended = 0.0
        hour_short_days = 0
        hours_sum = home_hours = external_hours = unmapped_hours = 0
        last_shift = None
        reported_owners = set()
        mixed_owner = False
        for day, row in sorted(self.series[p, shift]):
            if self.candidate_dates and not self.candidate_dates(day):
                continue
            planned, actual, used = row.get("plan_units"), row.get("units"), row.get("hours")
            demand = actual if planned is None else planned
            attendance = prep.present.get((day, shift))
            if demand is None or demand <= 0 or not attendance:
                continue
            last_shift = day
            mixed_owner = mixed_owner or bool(row.get("owner_conflict"))
            if row.get("department"):
                reported_owners.add(row["department"].strip().lower())
            plan_rate = self._plan_rate(p, shift, row)
            planned_count += planned is not None
            if plan_rate:
                planned_rates.append(plan_rate)
            if actual is not None:
                actual_units.append(actual)
                if used and used > 0:
                    actual_worked.append((actual, used))
                    if plan_rate:
                        measured_count += 1
                        rate_ok = actual / used >= plan_rate - xt_labour.EPS
                        rate_misses += not rate_ok
                        hit_count += rate_ok and (planned is None or actual >= planned)
                        if planned is not None:
                            hour_short_days += rate_ok and actual < planned and used < planned / plan_rate
            length = prep.length(day, shift)
            present = {d: pool[d] & attendance for d in pool}
            if pool[owner]:
                home_attended += len(present[owner]) / len(pool[owner])
            capacity = {d: (sum(self._available_hours(day, shift, p, a, length) for a in people & qual[d]),
                            sum(self._available_hours(day, shift, p, a, length) for a in people - qual[d]))
                        for d, people in present.items()}
            fixed = []
            if not home_path and owner and (allowed is None or owner in allowed):
                fixed.append((rates[owner] or 0, capacity[owner][0]))
            for peer in sorted(peer_permitted):
                key = (peer, shift, day, p, length)
                if key not in self.spare_cache:
                    self.spare_cache[key] = self._spare(*key)
                fixed.append((rates[peer] or 0, min(capacity[peer][0], self.spare_cache[key])))
            limits = {}
            for d in sorted(sources):
                if d == owner:
                    limits[d] = sum(capacity[d])
                else:
                    key = (d, shift, day, p, length)
                    if key not in self.spare_cache:
                        self.spare_cache[key] = self._spare(*key)
                    limits[d] = self.spare_cache[key]
            usable_days += any(limit > 0 for limit in limits.values())
            work = prep.work.get((day, shift, p), ())
            deployed = {a for a, _, hours in work if hours > 0 and prep.home_key.get(a) in sources}
            peak = max(peak, len(deployed))
            recorded_hours = self.work_hours[day, shift, p]
            hours_sum += sum(recorded_hours[d] for d in sources)
            home_hours += recorded_hours[owner] if owner else 0
            external_hours += sum(hours for department, hours in recorded_hours.items() if owner and department and department != owner)
            unmapped_hours += sum(hours for login, _, hours in work if not prep.home_key.get(login))
            days.append((demand, plan_rate, length, fixed, capacity, limits))

        # Proportional integer slots ensure that increasing the route target
        # never reduces one source's allocation. Clamp at each real source pool.
        allocations = [dict.fromkeys(sorted(sources), 0)]
        def counts_at(count):
            while count >= len(allocations):
                allocation = dict(allocations[-1])
                eligible = [d for d, count in allocation.items() if count < len(pool[d])]
                chosen = max(eligible, key=lambda d: len(pool[d]) / (allocation[d] + 1))
                allocation[chosen] += 1
                allocations.append(allocation)
            return allocations[count]

        home_attendance = home_attended / len(days) if days else 0

        def coverage(count=None, factor=1, home_hires=0):
            if not days:
                return None
            proposed = counts_at(count) if count is not None else None
            hits = 0
            for demand, plan_rate, length, fixed, capacity, limits in days:
                groups = list(fixed)
                for d in sorted(sources):
                    now, unqualified_hours = capacity[d]
                    if proposed is not None:
                        depth, known = proposed[d], len(qual[d])
                        if depth <= known:
                            now = now * depth / known if known else 0
                        else:
                            now += unqualified_hours * (depth - known) / (len(pool[d]) - known)
                    groups.append((rates[d] or 0, min(now, limits[d])))
                if home_hires:
                    groups.append((rates[owner] or 0, home_hires * home_attendance * length))
                need = demand * factor
                budget = need / plan_rate if plan_rate else float("inf")
                output = 0
                for rate, hours in sorted(groups, reverse=True):
                    spend = min(budget, hours)
                    output += rate * spend
                    budget -= spend
                hits += output + xt_labour.EPS >= need
            return hits / len(days)

        season = planning.season_on(prep.today, self.settings.get("seasons") or [])
        protected = planning.protected_season_near(prep.today, self.settings.get("seasons") or [],
                                                   self.settings.get("protect_weeks", 8))
        _, season_basis = planning.day_filter(prep, self.settings, None)
        training_hours = self.settings["train_hours"]
        hours_per_person = training_hours.get(p)
        if hours_per_person is None and path.get("qualification_jobs"):
            hours_per_person = max((training_hours[n] for n in xt_processes.SM_NAMES if n in training_hours),
                                   default=None)
        hours_per_person = hours_per_person or self.settings["default_train_hours"]
        ownership_conflict = prep.owner_how.get(p) != "answer" and (mixed_owner or bool(reported_owners - {owner}))
        owner_confirmed = prep.owner_how.get(p) in ("volume", "answer") and not ownership_conflict
        total_worked = home_hours + external_hours + unmapped_hours
        record = {"history_shifts": len(days), "planned_shifts": planned_count, "measured_shifts": measured_count,
                  "last_shift": last_shift,
                  "hit_count": hit_count, "rate_misses": rate_misses, "hour_short_shifts": hour_short_days, "peak": peak,
                  "source_hours": round(hours_sum, 1), "source_available_shifts": usable_days,
                  "home_qualified": len(qual[owner]) if owner_confirmed and prep.has_roster else None,
                  "home_share": home_hours / total_worked if total_worked and owner_confirmed else None,
                  "external_share": external_hours / total_worked if total_worked and owner_confirmed else None,
                  "unmapped_share": unmapped_hours / total_worked if total_worked and owner_confirmed else None,
                  "home_uph": round(rates[owner], 1) if owner_confirmed and rates[owner] is not None else None,
                  "average_volume": round(sum(actual_units) / len(actual_units)) if actual_units else None,
                  "actual_uph": round(sum(u for u, h in actual_worked) / sum(h for u, h in actual_worked), 1)
                  if actual_worked else None,
                  "plan_uph": round(sum(planned_rates) / len(planned_rates), 1) if planned_rates else None,
                  "source_uph": round(route_uph, 1) if route_uph is not None else None, "coverage": None,
                  "owner_how": prep.owner_how.get(p), "owner": prep.departments.get(owner, owner),
                  "peer_sources": [prep.departments.get(d, d) for d in sorted(peers)], "pool_match": None,
                  "roster_headcount": pool_size if prep.has_roster else None,
                  "roster_qualified": qualified if prep.has_roster else None,
                  "season": season.get("name") if season else None, "season_basis": season_basis}

        def option(key, target, reason, cov=None, factor=1, hire=None):
            new = 0
            if key in ("increase", "fill", "decrease"):
                new = sum(max(0, n - len(qual[d])) for d, n in counts_at(target).items())
            return {"key": key, "target": target, "reason": reason, "coverage": cov,
                    "volume_factor": factor, "new_trainees": new, "hire": hire,
                    "training_hours": round(new * hours_per_person, 1) if new else None}

        warnings = []
        if not sources:
            warnings.append("Set a source department in Definitions.")
        if not p or not owner:
            warnings.append("Match the destination to a process and confirm its owning department.")
        elif ownership_conflict:
            warnings.append("The volume import conflicts on destination ownership. Confirm the owner in Configuration.")
        elif not owner_confirmed:
            warnings.append("Confirm the inferred destination owner in Configuration before changing this target.")
        if not prep.has_roster:
            warnings.append("Import the current employee roster before sizing this path.")
        elif not path["sample"] and (pool_size != path["headcount"] or qualified != trained):
            record["pool_match"] = False
            warnings.append(f"The active roster shows {qualified} qualified out of {pool_size}; Standards shows {trained} out of {path['headcount']}. Reconcile the imports before changing the target.")
        else:
            record["pool_match"] = True
        if target > pool_size and record["pool_match"]:
            warnings.append("The configured target exceeds the active source headcount.")
        if allowed is not None and sources - allowed:
            warnings.append("The configured source conflicts with the staffing policy.")
        if sibling_sources & sources:
            warnings.append("Another standard uses the same source and destination on this shift. Confirm how its pool is split.")
        if home_path and len(sources) > 1:
            warnings.append("This standard combines home and external sources. Confirm separate targets before changing it.")
        if len(days) < minimum:
            warnings.append(f"Only {len(days)} of the {minimum} required shifts have both volume and attendance.")
        if owner and (not rates.get(owner) or any(not rates[d] for d in sources)):
            warnings.append("The home team or a configured source lacks usable UPH evidence on this shift.")
        if any(qual[d] and not rates[d] for d in peer_permitted):
            warnings.append("Another configured source has qualified associates but lacks a measured rate.")
        if warnings:
            record["warnings"] = warnings
            record["options"] = [option("hold", target, warnings[0])]
            return record

        current = coverage()
        record["coverage"] = current
        record["warnings"] = []
        hold = option("hold", target, "Keep the configured target during review.", current)
        target_as_qualified = coverage(min(pool_size, target))
        record["target_coverage"] = target_as_qualified

        def minimum_target(factor):
            if coverage(pool_size, factor) < bar:
                return None
            low, high = 0, pool_size
            while low < high:
                mid = (low + high) // 2
                if coverage(mid, factor) >= bar:
                    high = mid
                else:
                    low = mid + 1
            return low

        need = minimum_target(1)
        options = [hold]
        if need is not None and need > target:
            options.insert(0, option("increase", need, "The configured target falls short when qualified capacity is replayed against historical demand.",
                                     coverage(need)))
        elif need is not None and current < bar and trained < target:
            options.insert(0, option("fill", target, "Complete qualifications against the existing target before changing it.",
                                     target_as_qualified))
        elif need is not None and current >= bar:
            buffered = planned_count < minimum
            stress = xt_labour.OBSERVED_VOLUME_BUFFER if buffered else 1
            can_cut = owner_confirmed and not protected and (
                not buffered or (len(days) >= max(20, minimum * 2) and measured_count >= minimum
                                 and hit_count / measured_count >= bar))
            cut = minimum_target(stress) if can_cut and need < target else None
            reduced = max(cut, peak) if cut is not None else None
            if reduced is not None and reduced < target:
                options.insert(0, option("decrease", reduced, "The smaller pool still clears the coverage threshold and retains the observed peak from this source.",
                                         coverage(reduced, stress), stress))
            else:
                reason = "The existing target is supported by the replay."
                if need < target:
                    reason = ("Protect the pool through " + protected["name"] + "." if protected else
                              "The evidence does not yet support lowering the target.")
                hold.update(key="keep", reason=reason)
        elif need is None:
            reason = "Even a fully qualified source pool does not meet the coverage threshold."
            if measured_count and rate_misses > measured_count / 2:
                reason = "More than half of measured shifts missed rate. Check throughput before changing the target."
            elif owner_confirmed and home_attendance and hour_short_days >= minimum and (allowed is None or owner in allowed):
                # Estimate a home-capacity alternative for this destination only.
                # Never infer a hire from a low rate or missing planned units.
                high = max(1, len(pool[owner]))
                if coverage(home_hires=high) >= bar:
                    low = 1
                    while low < high:
                        mid = (low + high) // 2
                        if coverage(home_hires=mid) >= bar:
                            high = mid
                        else:
                            low = mid + 1
                    options.insert(0, option("hire", target, "Review additional qualified home capacity. Expanding this source pool alone does not close the recorded hours gap.",
                                             coverage(home_hires=low), hire=low))
            hold["reason"] = reason
        record["options"] = options
        return record
