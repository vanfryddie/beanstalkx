"""Cross-training target reviews using imported operating history.

Coverage is a counterfactual: recent workload and attendance replayed
against the current qualifications, or against a proposed training pool.
The module produces headcount recommendations, with no associate assignments.
"""
from collections import Counter, defaultdict
from math import ceil
from statistics import median

import xt_planning as planning

MIN_RATE_HOURS = 8
OBSERVED_VOLUME_BUFFER = 1.10
EPS = 1e-8


class Review:
    def __init__(self, prep, settings, plans):
        self.prep, self.settings, self.plans = prep, settings, plans
        self.series = defaultdict(list)
        self.rates = defaultdict(lambda: defaultdict(Counter))
        self.peer_hours = defaultdict(Counter)
        self.work_hours = defaultdict(Counter)
        self.owned_seen = defaultdict(set)
        self.known_demand = set()
        self.candidate_dates = planning.day_filter(prep, settings, None)[0]
        for (day, shift, p), row in prep.pday.items():
            if prep.window_start <= day < prep.window_end:
                self.series[p, shift].append((day, row))
                owner = prep.owner.get(p)
                if owner:
                    self.owned_seen[owner, shift].add(p)
                if row.get("plan_units") is not None or row.get("units") is not None:
                    self.known_demand.add((day, shift, p))
        for (day, shift, p), entries in prep.work.items():
            if not prep.window_start <= day < prep.window_end:
                continue
            owner = prep.owner.get(p)
            for login, units, hours in entries:
                home = prep.home_key.get(login)
                if not home or not hours:
                    continue
                self.work_hours[day, shift, p][home] += hours
                if home != owner:
                    self.peer_hours[day, shift, home][p] += hours
                if (day, shift, p, login) in prep.missing_work_units:
                    continue
                self.rates[p, shift][home].update({"units": units, "hours": hours})

    def _plan_rate(self, p, shift, row):
        return row.get("plan_rate") or self.plans.get((p, shift)) or self.plans.get((p, ""))

    @staticmethod
    def _rate(sums):
        return round(sums["units"] / sums["hours"], 1) if sums["hours"] >= MIN_RATE_HOURS else None

    def _spare(self, department, shift, day, destination, length):
        prep = self.prep
        own = self.owned_seen[department, shift]
        if not own or prep.blocked(department, shift, day):
            return 0
        # Observed non-volume work also consumes labour. An unobserved
        # donor process on a given day is treated as unknown, not idle.
        if any((day, shift, p) not in self.known_demand for p in own):
            return 0
        need = 0.0
        for p in own:
            row = prep.pday[day, shift, p]
            # The team's own measured pace on its own work first: converted at
            # a plan it beats, its work looked longer than it was and it could
            # never spare anyone. The plan stands in where nothing is measured.
            rate = self._rate(self.rates[p, shift][department]) or self._plan_rate(p, shift, row)
            volume = row["plan_units"] if row.get("plan_units") is not None else (row.get("units") or 0)
            tracked = self.work_hours[day, shift, p][department]
            if volume and not rate and not row.get("hours") and not tracked:
                return 0
            need += max((volume / rate) if rate else 0, row.get("hours") or 0, tracked)
        # Keep the capacity already used by other destinations on this date.
        other = self.peer_hours[day, shift, department]
        need += sum(h for p, h in other.items() if p != destination)
        present = len(prep.present_by_dept.get((day, shift), {}).get(department, ()))
        return max(0.0, present * length - need)

    def evaluate(self, cell):
        prep = self.prep
        p, shift = cell["id"].rsplit("|", 1)
        owner = prep.owner.get(p)
        configured = cell["weights"]
        qualified = {d: people & prep.trained.get(p, set())
                     for (d, s), people in prep.people.items() if s == shift}
        population = {d: len(people) for (d, s), people in prep.people.items() if s == shift}
        allowed = planning.policy_for(prep, p, self.settings)
        sources = {d: w for d, w in configured.items()
                   if d in population and d != owner and (allowed is None or d in allowed)}
        total_weight = sum(sources.values())
        sources = {d: w / total_weight for d, w in sources.items()} if total_weight else {}
        donors = [d for d in sorted(population) if d != owner and (allowed is None or d in allowed)]
        home_rate = self._rate(self.rates[p, shift][owner])
        mixed = Counter()
        for d in self.rates[p, shift]:
            if d != owner:
                mixed.update(self.rates[p, shift][d])
        xt_rate = self._rate(mixed)
        donor_rates = {d: self._rate(self.rates[p, shift][d]) for d in donors}
        pooled_sources = [d for d in donors if donor_rates[d] is None and xt_rate]
        rates = {d: donor_rates[d] if donor_rates[d] is not None else xt_rate for d in donors}
        home = len(qualified.get(owner, ()))
        other = sum(len(qualified[d]) for d in qualified if d != owner)
        rows = []
        completed, planned, worked, observed_need = [], [], [], []
        actual_checks = actual_hits = rate_misses = 0
        for day, row in sorted(self.series[p, shift]):
            if self.candidate_dates and not self.candidate_dates(day):
                continue
            volume = row["plan_units"] if row.get("plan_units") is not None else (row.get("units") or 0)
            if volume <= 0 or not prep.present.get((day, shift)):
                continue
            actual, hours = row.get("units"), row.get("hours")
            plan_rate = self._plan_rate(p, shift, row)
            if actual is not None:
                completed.append(actual)
                if hours:
                    worked.append((actual, hours))
            if row.get("plan_units"):
                planned.append(row["plan_units"])
            if actual is not None and (row.get("plan_units") or (plan_rate and hours)):
                actual_checks += 1
                rate_met = not (plan_rate and hours) or actual / hours >= plan_rate - EPS
                actual_hits += rate_met and (not row.get("plan_units") or actual >= row["plan_units"])
                rate_misses += not rate_met
            length = prep.length(day, shift)
            present = prep.present_by_dept.get((day, shift), {})
            home_in = len(present.get(owner, set()) & qualified.get(owner, set()))
            # Keep the time home staff spent on other processes they own.
            # This includes indirect work recorded in hours on those paths.
            other_home_hours = sum(self.work_hours[day, shift, q][owner]
                                   for q in prep.owned.get(owner, ()) if q != p)
            home_hours = max(0, home_in * length - other_home_hours)
            if allowed is not None and owner not in allowed and not cell.get("home_standard"):
                home_hours = 0
            spare = {d: self._spare(d, shift, day, p, length) for d in donors if rates[d]}
            qualified_in = {d: len(present.get(d, set()) & qualified[d]) for d in spare}
            current = {d: min(qualified_in[d] * length, h) for d, h in spare.items()}
            rows.append({"day": day, "volume": volume, "length": length, "home_hours": home_hours,
                         "present": {d: len(present.get(d, ())) for d in spare}, "qualified_in": qualified_in,
                         "current": current, "spare": spare, "plan_rate": plan_rate})
            observed_need.append(sum(h for d, h in self.work_hours[day, shift, p].items() if d != owner) / length)

        # Each candidate names the route-specific pool it actually needs.
        # Proportional totals alone can hide a short donor behind an excess
        # in another department.
        splits = {}
        def split(target, weights):
            if len(weights) < 2:
                return {d: target for d in weights}
            key = tuple(sorted(weights.items()))
            sequence = splits.setdefault(key, [dict.fromkeys(weights, 0)])
            # Increasing a target must never take a seat away from a
            # source, otherwise the minimum-target search is invalid.
            while target >= len(sequence):
                pool = sequence[-1].copy()
                chosen = max(sorted(weights), key=lambda d: weights[d] / (pool[d] + 1))
                pool[chosen] += 1
                sequence.append(pool)
            return sequence[target]

        def coverage(pools=None, hires=0, volume_factor=1):
            if not rows or home_rate is None:
                return None
            covered = 0
            for day in rows:
                home_hours = day["home_hours"] + hires * day["length"] * home_presence
                cross = []
                for d, spare in day["spare"].items():
                    if pools is None:
                        hours = day["current"][d]
                    else:
                        count = min(pools.get(d, 0), population[d])
                        trained = len(qualified[d])
                        present = day["qualified_in"][d]
                        if count <= trained:
                            headcount = present * count / trained if trained else 0
                        else:
                            other_present = day["present"][d] - present
                            others = population[d] - trained
                            headcount = present + (count - trained) * other_present / others if others else present
                        hours = min(spare, headcount * day["length"])
                    cross.append((rates[d], hours))
                # Test usable volume at the planned hours when a rate plan
                # exists. Only spend the hours required to close the gap.
                plan_rate = day["plan_rate"]
                demand = day["volume"] * volume_factor
                budget = demand / plan_rate if plan_rate else float("inf")
                groups = sorted(cross + [(home_rate, home_hours)], reverse=True)
                output = 0
                for rate, hours in groups:
                    used = min(budget, hours)
                    output += used * rate
                    budget -= used
                covered += output + EPS >= demand
            return covered / len(rows)

        def target_for(weights, volume_factor=1):
            if not weights:
                return 0 if (coverage({}, volume_factor=volume_factor) or 0) >= bar else None
            top = sum(population.get(d, 0) for d in weights)
            low = 0
            while low < top:
                mid = (top + low + 1) // 2
                if all(n <= population[d] for d, n in split(mid, weights).items()):
                    low = mid
                else:
                    top = mid - 1
            if (coverage(split(top, weights), volume_factor=volume_factor) or 0) < bar:
                return None
            low = 0
            while low < top:
                mid = (top + low) // 2
                if (coverage(split(mid, weights), volume_factor=volume_factor) or 0) >= bar:
                    top = mid
                else:
                    low = mid + 1
            return low

        def option(action, target, weights, cov, source=None, hire=None, reason=""):
            pools = split(target, weights)
            new = sum(max(0, count - len(qualified.get(d, ()))) for d, count in pools.items())
            return {"action": action, "target": target, "source": source, "hire": hire,
                    "coverage": round(cov, 4) if cov is not None else None, "new_trainees": new,
                    "training_hours": round(new * cell["train_hours"], 1),
                    "route_targets": {prep.departments.get(d, d): n for d, n in pools.items()},
                    "reason": reason, "flags": [], "refused": None, "confidence": None}

        n = len(rows)
        home_presence = (sum(prep.presence_share(owner, day["day"], shift) for day in rows) / n) if n else 0
        bar = cell["bar"]
        current = coverage()
        plan_cov = coverage(split(cell["target"], sources))
        floor = ceil(max(observed_need, default=0) - EPS)
        data = {"shifts": n, "planned_shifts": len(planned), "actual_checks": actual_checks,
                "actual_hits": actual_hits, "rate_misses": rate_misses,
                "completed_units": round(sum(completed) / len(completed)) if completed else None,
                "planned_units": round(sum(planned) / len(planned)) if planned else None,
                "uph": round(sum(u for u, _ in worked) / sum(h for _, h in worked), 1) if worked else None,
                "plan_uph": round(median(rs), 1) if (rs := [r["plan_rate"] for r in rows if r["plan_rate"]]) else None,
                "home_rate": home_rate, "xt_rate": xt_rate, "home_trained": home, "cross_trained": other,
                "current_coverage": round(current, 4) if current is not None else None,
                "target_coverage": round(plan_cov, 4) if plan_cov is not None else None,
                "peak_cross_fte": floor,
                "configured_qualified": sum(len(qualified[d]) for d in sources),
                "configured_gap": sum(max(0, n - len(qualified[d])) for d, n in split(cell["target"], sources).items()),
                "volume_trend": None, "rate_trend": None,
                "sources": [{"department": prep.departments.get(d, d), "trained": len(qualified[d]),
                             "rate": rates[d], "pooled_rate": d in pooled_sources,
                             "days_spare": sum(r["spare"].get(d, 0) > EPS for r in rows)}
                            for d in donors],
                "options": []}

        # Compare whole halves of the selected window, in time order.
        if len(completed) >= 8:
            mid = len(completed) // 2
            old = sum(completed[:mid]) / mid
            if old:
                data["volume_trend"] = round(100 * ((sum(completed[mid:]) / (len(completed) - mid)) / old - 1), 1)
        if len(worked) >= 8:
            mid = len(worked) // 2
            old = sum(u for u, _ in worked[:mid]) / sum(h for _, h in worked[:mid])
            latest = sum(u for u, _ in worked[mid:]) / sum(h for _, h in worked[mid:])
            if old:
                data["rate_trend"] = round(100 * (latest / old - 1), 1)

        hold = option("hold", cell["target"], sources, current)
        if not (prep.has_roster and owner and n >= self.settings["min_shifts"] and home_rate is not None):
            hold["reason"] = "Hold until there is enough same-shift volume, roster, and home rate history."
            data["options"] = [hold]
            return data
        baseline = option("keep", cell["target"], sources, current,
                          reason="The current qualified pool covers the operating history at the selected threshold.")
        if current < bar:
            hold["reason"] = "The current qualified pool falls below the coverage threshold."
            data["options"].append(hold)
        else:
            data["options"].append(baseline)
        if cell.get("home_standard") and home < cell["target"] and population.get(owner, 0) >= cell["target"]:
            data["options"].insert(0, option("train_home", cell["target"], {owner: 1}, current,
                                           prep.departments.get(owner, owner),
                                           reason="Train existing home associates to fill the home qualification gap."))
            return data
        if cell["home_only"] and cell["target"] and current >= bar:
            data["options"].insert(0, option("remove", 0, {}, current, reason="The home team covers this work and the policy reserves it for them."))
            return data
        own_target = target_for(sources)
        season = planning.protected_season_near(prep.today, self.settings.get("seasons") or [],
                                                self.settings.get("protect_weeks", 8))
        # Imported volume alone can support a cautious cut when there is
        # a long, observable history and the smaller pool also covers a
        # downside workload test. Planned-demand evidence needs no uplift.
        has_planned_history = len(planned) >= self.settings["min_shifts"]
        cut_ready = has_planned_history or (n >= max(20, self.settings["min_shifts"] * 2)
                                            and actual_checks >= self.settings["min_shifts"]
                                            and actual_hits / actual_checks >= bar)
        cut_factor = 1 if has_planned_history else OBSERVED_VOLUME_BUFFER
        if own_target is not None and sources:
            required = max(floor, own_target)
            proposed = split(required, sources)
            if all(count <= population.get(d, 0) for d, count in proposed.items()):
                if required < cell["target"] and current >= bar and not season and cut_ready:
                    smaller = target_for(sources, volume_factor=cut_factor)
                    if smaller is not None and max(floor, smaller) < cell["target"]:
                        smaller = max(floor, smaller)
                        tested = coverage(split(smaller, sources), volume_factor=cut_factor)
                        result = option("decrease", smaller, sources, tested, reason=(
                            "A smaller target covers planned demand and retains the observed peak cross-trained hours."
                            if has_planned_history else
                            "A smaller target passes a 10% volume stress test on completed work and retains the observed peak cross-trained hours. Confirm future demand before changing the standard."))
                        result["tested_volume_factor"] = cut_factor
                        data["options"].insert(0, result)
                elif required > cell["target"] or any(len(qualified.get(d, ())) < count for d, count in proposed.items()):
                    if current < bar or (plan_cov is not None and plan_cov < bar):
                        action = "increase" if required > cell["target"] else "fill"
                        # Closing the demonstrated gap can require fewer
                        # qualifications than hitting the entire standard.
                        target = cell["target"] if action == "fill" else required
                        proposed_option = option(action, required, sources, coverage(proposed),
                                                 reason="The source pool would cover more shifts once the qualification gap is closed.")
                        proposed_option["target"] = target
                        data["options"].append(proposed_option)

        needs_route = current < bar or (plan_cov is not None and plan_cov < bar)
        if needs_route:
            for d in donors:
                if set(sources) == {d} or not rates[d]:
                    continue
                needed = target_for({d: 1})
                if needed is not None and needed > 0:
                    needed = max(needed, floor)
                    if needed <= population[d]:
                        data["options"].append(option("switch" if sources else "add", needed, {d: 1},
                                                      coverage({d: needed}), prep.departments.get(d, d),
                                                      reason="This department has usable capacity after its own workload and other recorded loans."))
            fixes = [o for o in data["options"] if o["action"] in ("fill", "increase", "switch", "add")
                     and o["coverage"] is not None and o["coverage"] >= bar - .00005]
            # Hiring is a second option where it can improve resilience.
            # An apparent headcount deficit can also come from low UPH.
            if current < bar and home_presence and (allowed is None or owner in allowed):
                if actual_checks and rate_misses > actual_checks / 2 and not fixes:
                    hold.update(action="fix_rate", reason="More than half of measured shifts missed rate. Review throughput before adding headcount.")
                elif not actual_checks and not fixes:
                    hold["reason"] = "Confirm historical performance against a rate or volume plan before adding home headcount."
                elif actual_checks and rate_misses <= actual_checks / 2 and coverage(hires=200) >= bar:
                    low, high = 1, 200
                    while low < high:
                        mid = (low + high) // 2
                        if coverage(hires=mid) >= bar:
                            high = mid
                        else:
                            low = mid + 1
                    reason = ("Added home depth clears the historical gap with the currently qualified cross-trained pool."
                              if fixes else "Changing the cross-training pool does not close the recurring gap in the tested options.")
                    hired = option("hire", cell["target"], {}, coverage(hires=low),
                                   prep.departments.get(owner, owner), low, reason)
                    hired["added_hours_per_worked_shift"] = round(low * median(d["length"] for d in rows), 1)
                    data["options"].append(hired)
        if (sources and current >= bar and own_target is not None and max(floor, own_target) < cell["target"]
                and not any(o["action"] == "decrease" for o in data["options"])):
            baseline["reason"] = ("Keep the existing target through the protected season." if season else
                                  "The worked volume suggests a smaller pool. Confirm demand before lowering the target.")
        order = {"decrease": 0, "remove": 0, "train_home": 0, "increase": 1, "fill": 1, "switch": 1,
                 "add": 1, "hire": 2, "keep": 3, "fix_rate": 4, "hold": 4}
        data["options"] = sorted((o for o in data["options"] if o["action"] in ("keep", "hold", "fix_rate", "train_home")
                                  or (o["coverage"] is not None and o["coverage"] >= bar - .00005)),
                                 key=lambda o: (order[o["action"]], o["training_hours"], o["target"]))[:8]
        return data
