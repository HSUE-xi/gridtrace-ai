"""Run inside backend via stdin. Uses real trial data; no command endpoints."""
from datetime import datetime, timezone
import os
import sys
import time
import httpx

rid, host = sys.argv[1:]
wet = host == "simulator"
assert host in ("simulator", "normal")
run = "runs/" + rid
case = run + "/incidents/INC-02"
api = httpx.Client(base_url="http://127.0.0.1:8000/api/v1/", timeout=5, trust_env=False)
sim = httpx.Client(base_url=f"http://{host}:8003/api/v1/", timeout=6, trust_env=False)
roles = {}


def get(path):
    return api.get(path, headers=roles["agent"]).raise_for_status().json()


try:
    for role in ("agent", "operator", "viewer"):
        login = api.post("auth/login", json={"username": role,
                         "password": os.environ["LOGIN_" + role.upper() + "_PASSWORD"]})
        data = login.raise_for_status().json()
        assert data["role"] == role
        roles[role] = {"Authorization": "Bearer " + data["access_token"]}
    assert get(run + "/devices")["total"] == 6
    assert get(run + "/devices/SW-04")["location"] == "A2"
    for _ in range(30):
        events = get(case + "/events")
        if events["total"] == 2 and get(run + "/connectivity-summary")["counts"] == {"ONLINE": 2}:
            break
        time.sleep(.1)
    else:
        raise RuntimeError("Events or heartbeat incomplete")
    ctx = sim.get(run + "/context").raise_for_status().json()
    assert (ctx["water_m"] >= .8) == wet
    assert len(ctx["switches"]) == 4 and ("SW-03" in ctx["blocked_devices"]) == wet
    evidence = []
    for e in events["items"]:
        assert e["device_verified"] and e["run_id"] == rid
        if e["device_id"] == "WL-01":
            assert e["measurements"]["water_m"] == ctx["water_m"]
        if e["waveform_ref"]:
            waveform = sim.get(run + "/waveforms/" + e["waveform_ref"]).raise_for_status().json()
            assert waveform["event_id"] == e["event_id"] and waveform["run_id"] == rid
            model = api.post("http://model:8002/api/v1/predict", json=waveform).raise_for_status().json()
            if (model["event_id"], model["run_id"]) != (e["event_id"], rid):
                print("Mock model IDs differ; excluded from evidence")
        evidence.append(dict(source_id=e["source_id"], event_id=e["event_id"],
                             checked_at=datetime.now(timezone.utc).isoformat(), measurements=e["measurements"]))
    request = dict(run_id=rid, incident_id=ctx["incident_id"], state_version=ctx["state_version"],
                   request_id="REQ-" + rid, excluded_devices=ctx["blocked_devices"], evidence=evidence)
    result = sim.post("trials", json=request).raise_for_status().json()
    assert all(result[k] == request[k] for k in ("request_id","run_id","incident_id","state_version"))
    assert sim.post("trials", json=request).raise_for_status().json() == result
    after = sim.get(run + "/context").raise_for_status().json()
    assert all(after[k] == ctx[k] for k in ("switches", "state_version"))
    plans = result["plans"]
    print(rid, "trial", [(p["plan_id"],p["passed"],len(p["steps"])) for p in plans])
    viable = [p for p in plans if p["passed"] and p["check"] and p["steps"]]
    assert bool(viable) != wet
    if not wet:
        assert any(step["device_id"] == "SW-04" for step in viable[0]["steps"])
    else:
        assert all(not p["passed"] for p in plans)
    rank = sorted(viable, key=lambda p: (-p["critical_sites"], -p["restored_users"], len(p["steps"]), p["plan_id"]))
    best = rank[0]["plan_id"] if rank else None
    draft = dict(schema_version="1.0", run_id=rid, incident_id=ctx["incident_id"], source_id="agent-01",
                 submission_id="SUB-" + rid, evidence=evidence, state_version=ctx["state_version"],
                 ranking_version="v1", recommended_id=best, plans=plans)
    created = api.post(case + "/drafts", headers=roles["agent"], json=draft)
    if created.status_code != 201:
        raise RuntimeError(("draft", created.status_code, created.json().get("detail")))
    review = created.json()
    assert review["status"] == ("NO_FEASIBLE_PLAN" if wet else "PENDING_REVIEW")
    for p in plans:
        assert get(case + "/trials/" + p["trial_id"])["plan"] == p
    route = "drafts/" + review["draft_id"] + "/decisions"
    choice = dict(decision="APPROVE", version=review["version"], plan_id=best or "P1")
    for role in ("agent","viewer"):
        assert api.post(route, headers=roles[role], json=choice).status_code == 403
    decision = api.post(route, headers=roles["operator"], json=choice)
    assert decision.status_code == (409 if wet else 201), decision.status_code
    assert decision.json()["status"] == ("NO_FEASIBLE_PLAN" if wet else "STANDBY")
    assert api.post(route, headers=roles["operator"], json=choice).status_code == 409
    print("PASS", rid, decision.status_code, decision.json()["status"])
finally:
    for header in roles.values():
        api.post("auth/logout", headers=header)
    api.close()
    sim.close()
