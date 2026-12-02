"""Historical labour planning checks with synthetic shift data."""
import json
import os
import sys
import tempfile
from datetime import date, timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import application as app
import bedrock_client as bedrock
import db
from xt_labour import Review
from xt_planning import Prepared

TODAY = date(2026, 12, 2)
SETTINGS = {"min_shifts": 8, "coverage_bar": .95}


def world(target=3, trained=2, volume=4000, donor_volume=3000, hours=40, n=24,
          planned=True, policy=None, alternative=False, peer_hours=0, rate=100, roster=True,
          zero_qualifications=False, absence=0):
    """Three home associates, six Pick associates, and a 10 h shift."""
    profiles = {"Pack": ("Pack Singles", 3, volume), "Pick": ("Pick Work", 6, donor_volume)}
    if alternative:
        profiles["Receive"] = ("Receive Work", 5, 2000)
    dates = [(TODAY - timedelta(days=i)).isoformat() for i in range(n, 0, -1)]
    employees, quals, pday, work, calendar = [], [], [], [], []

    def worked_row(person, process, units, worked):
        return {"work_date": day, "shift": "early", "process": process,
                "employee_login": person, "units": units, "hours": worked}

    for dept, (process, count, _) in profiles.items():
        for i in range(count):
            login = f"synthetic_labour_{dept.lower()}{i}"
            employees.append({"employee_login": login, "shift": "early", "shift_pattern": "DTEST"})
            for name in [process] + (["Pack Singles"] if dept == "Pick" and i < trained else []):
                quals.append({"employee_login": login, "fclm_mapped": dept, "shift": "early",
                              "shift_pattern": "DTEST", "merged_function": name,
                              "trained_status": "Untrained" if zero_qualifications and dept == "Pack" else "Trained"})
    for day in dates:
        calendar.append({"work_date": day, "shift": "early", "shift_code": "DTEST", "hours": 10})
        for dept, (process, count, units) in profiles.items():
            own_actual = volume if dept == "Pack" and not planned else rate * hours if dept == "Pack" else units
            record_hours = hours if dept == "Pack" else units / 100
            pday.append({"work_date": day, "shift": "early", "process": process, "department": dept,
                         "plan_units": units if planned else None, "plan_rate": 100, "units": own_actual,
                         "hours": record_hours})
            for i in range(count):
                if dept == "Pick" and i < absence and i < trained:
                    continue
                login = f"synthetic_labour_{dept.lower()}{i}"
                worked = 10 if dept == "Pack" else record_hours / count
                work.append(worked_row(login, process, worked * (rate if dept == "Pack" else 100), worked))
        work.append(worked_row("synthetic_labour_pick5", "Pack Singles", 100, 1))
        if peer_hours:
            work.append(worked_row("synthetic_labour_pick4", "Peer path", 100 * peer_hours, peer_hours))
    data = {"roster": employees if roster else [], "hours": quals, "calendar": calendar,
            "process_day": pday, "associate_day": work}
    settings = {**SETTINGS, "policies": policy} if policy is not None else SETTINGS
    cell = {"id": "pack singles|early", "target": target, "weights": {"pick": 1}, "train_hours": 20,
            "bar": .95, "home_only": policy == {"process:pack singles": []}}
    prep = Prepared(data, today=TODAY)
    return prep, Review(prep, settings, {}).evaluate(cell)


def decision(label, data, expected, **kwargs):
    option = data["options"][0]
    assert option["action"] == expected, (label, option)
    for k, v in kwargs.items():
        assert option[k] == v, (label, k, v, option)
    print("  PASS  " + label)


def engine():
    _, case = world(target=2, trained=1, volume=4900, hours=49)
    decision("fill a qualification gap within the existing target", case, "fill", target=2, new_trainees=1)
    _, case = world(target=8, trained=1, volume=4900, hours=49)
    decision("qualification gap can close when the existing target is above donor headcount",
             case, "fill", target=8, new_trainees=1)
    _, case = world(target=2, trained=1, volume=4900, hours=49, absence=1)
    decision("historical absence increases the required qualified pool",
             case, "increase", target=3)
    _, case = world(target=1, trained=1, volume=5900, hours=59)
    decision("raise a target when the observed workload requires more qualified depth", case,
             "increase", target=3, new_trainees=2, training_hours=40)
    _, case = world(target=4, trained=4, volume=4000)
    decision("lower a demonstrably oversized target and retain historical peak usage", case, "decrease", target=1)
    _, case = world(target=5, trained=5, volume=4000, planned=False)
    decision("completed-volume history can expose excess after the conservative stress test", case, "decrease", target=2)
    _, case = world(target=5, trained=5, volume=4000, planned=False, n=9)
    decision("short completed-volume history cannot justify reducing a target", case, "keep", target=5)
    _, case = world(target=2, trained=2, volume=5000, hours=50, donor_volume=6000, alternative=True)
    decision("switch to a donor with usable capacity after its own workload", case, "switch", source="Receive", target=2)
    _, case = world(target=2, trained=2, volume=5000, hours=50, donor_volume=4500, peer_hours=15)
    decision("existing loans and donor workload can make hiring the only checked fix", case, "hire", source="Pack", hire=2)
    _, case = world(target=2, trained=2, volume=5000, hours=50, rate=70)
    decision("poor rate is not reported as a hiring gap", case, "fix_rate")
    _, case = world(target=2, trained=2, volume=5000, hours=50, policy={"process:pack singles": []})
    decision("home-only policy prevents cross-training recommendations", case, "hire", source="Pack")
    _, case = world(target=2, trained=2, volume=4000, roster=False)
    decision("no current roster keeps recommendations on hold", case, "hold")
    _, case = world(target=2, trained=2, volume=4000, zero_qualifications=True)
    assert case["home_trained"] == 0
    print("  PASS  unqualified home associates do not count as qualified")


def routes():
    prep, _ = world(target=1, trained=1, volume=5900, hours=59)
    paths = [{"id": 20, "headcount": 6, "process": "Pack Singles", "shift": "early", "target": 1, "source_departments": ["Pick"],
              "kind": "standard", "group": "ob", "label": "Pick to Pack Singles", "trained": 1}]
    url = "/ld-management/cross-training?tab=model"
    route = url.split("?")[0] + "/model/labour-review?cell=pack+singles%7Cearly"
    calls = []

    def exchange(body):
        raw = body["messages"][0]["content"]
        assert "synthetic_labour" not in raw
        payload = json.loads(raw)
        calls.append(payload)
        proposed = {"option": payload["calculated_choice"], "reason": "The existing pool is too small.",
                    "limitation": "The comparison uses completed shifts."}
        if len(calls) > 1:
            proposed["option"] = 9999
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(proposed)}]}

    status = {k: {"n": 10} for k in ("process_day", "associate_day", "roster", "calendar")}
    with tempfile.TemporaryDirectory() as temp, patch.object(db, "DB_PATH", os.path.join(temp, "app.db")), \
            patch.object(db, "GLOBAL_DB_PATH", os.path.join(temp, "registry.db")), \
            patch.object(app, "_xt_paths_with_sources", return_value=paths), \
            patch.object(app, "_xt_prepared", return_value=(prep, {"evaluations": {}})), \
            patch.object(db, "planning_data_status", return_value=status):
        client = app.app.test_client()
        with client.session_transaction() as session:
            session["login"], session["role"] = "admin", "admin"
        bedrock.set_transport(exchange)
        legacy_url = client.get(url + "&mview=labour", follow_redirects=True)
        assert legacy_url.status_code == 200 and b"Standards by shift" in legacy_url.data
        assert b"mview=labour" not in legacy_url.data and b">Labour planning</a>" not in legacy_url.data
        print("  PASS  the former tab opens the approved standards workspace")
        detail = client.get("/ld-management/cross-training/model/standard?cell=pack+singles%7Cearly")
        assert detail.status_code == 200 and b"Review with Claude" in detail.data
        assert b"Avg. units / shift" in detail.data and b"I've applied it" not in detail.data
        print("  PASS  the standard detail shows historical evidence and Claude review")
        new_path = client.get("/ld-management/cross-training/model/standard?cell=receive+work%7Cearly")
        assert new_path.status_code == 302  # Receive is absent from this fixture.
        new_path = client.get("/ld-management/cross-training/model/standard?cell=pick+work%7Cearly")
        assert new_path.status_code == 200 and b"No new cross-training target needed" in new_path.data
        print("  PASS  a process with history and no configured standard opens in the same detail view")
        pick = client.get(route).get_json()
        assert pick["status"] == "ok" and pick["choice"]["target"] == 3, pick
        print("  PASS  Claude selects a checked option using aggregate evidence")
        bedrock.clear_cache()
        assert client.get(route).get_json()["status"] == "unchecked"
        print("  PASS  Claude cannot invent an option")
        denied = app.app.test_client()
        assert denied.get(route).status_code == 401
        print("  PASS  the Claude review requires authorization")
        bedrock.set_transport(None)


if __name__ == "__main__":
    engine()
    routes()
    print("ALL LABOUR PLANNING CHECKS PASSED")
