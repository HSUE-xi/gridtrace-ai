"""A09, A10 & A11: return recalculation, Traditional Chinese evidence explanation, and guards.

Uses isolated local FastAPI backend + temporary SQLite + local loopback simulator
HTTP stub on 127.0.0.1 random ports. Never uses preview DB; Agent never approves
or executes; A10 uses local deterministic renderer (no external model).
"""
import json
import secrets
import socket
import threading
import time
from copy import deepcopy
from datetime import datetime
from tempfile import TemporaryDirectory

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, HTTPException
from sqlalchemy import func, select

from auth import create_account, sessions
from main import make_app
from models import EVENT, HEART, Registration
from storage import Store
from agent.backend import BackendError
from agent.explain import build_explanation, render_explanation
from agent.main import demo_inputs, example, investigate, investigate_sources, mock_case, mock_trials
from agent.model import classify_event_waveform, mock_predict
from agent.recalc import _validate_decision, read_returned_draft, recalculate_returned_draft
from agent.simulator import simulator_session
from agent.submission import agent_draft_session, submit_report


def _start_server(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    config = uvicorn.Config(app, log_level="error", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    for _ in range(500):
        if server.started:
            break
        assert thread.is_alive()
        time.sleep(0.01)
    assert server.started
    return server, thread, sock, sock.getsockname()[1]


def _stop_server(server, thread, sock):
    server.should_exit = True
    thread.join(5)
    sock.close()
    assert not thread.is_alive()


def _seed_run(db, registration, events):
    rid = registration["run_id"]
    db.register(rid, Registration(**registration))
    for row in events:
        assert db.ingest(EVENT, json.dumps(row).encode()) == "created"
    hb = dict(example("heartbeat"), run_id=rid)
    assert db.ingest(HEART, json.dumps(hb).encode()) == "heartbeat"


def _sync_context(be_port, secret, ctx):
    with httpx.Client(base_url=f"http://127.0.0.1:{be_port}", timeout=5.0, trust_env=False) as c:
        login = c.post("/api/v1/auth/login", json={"username": "simulator", "password": secret})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        try:
            res = c.put(f"/api/v1/runs/{ctx['run_id']}/context", headers=headers, json=ctx)
            assert res.status_code == 200, res.text
            return res.json()
        finally:
            c.post("/api/v1/auth/logout", headers=headers)


def _operator_decide(be_port, secret, draft_id, *, version, decision, reason, plan_id=None):
    """Test-only helper using operator role to return or approve a draft in isolated temp DB."""
    with httpx.Client(base_url=f"http://127.0.0.1:{be_port}", timeout=5.0, trust_env=False) as c:
        login = c.post("/api/v1/auth/login", json={"username": "operator", "password": secret})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        try:
            body = {"version": version, "decision": decision, "plan_id": plan_id, "reason": reason}
            res = c.post(f"/api/v1/drafts/{draft_id}/decisions", headers=headers, json=body)
            assert res.status_code == 201, res.text
            return res.json()
        finally:
            c.post("/api/v1/auth/logout", headers=headers)


def _assert_no_sessions(db):
    with db.tx() as c:
        assert c.scalar(select(func.count()).select_from(sessions)) == 0


@pytest.fixture()
def env():
    now_ts = datetime.fromisoformat(demo_inputs()["now"]).timestamp()
    secret = secrets.token_urlsafe(32)
    sim_state = {"contexts": {}, "drift_on_trial": False}

    sim_app = FastAPI()

    @sim_app.get("/api/v1/runs/{run_id}/context")
    def sim_context(run_id: str):
        ctx = sim_state["contexts"].get(run_id)
        if ctx is None:
            raise HTTPException(404, "UNKNOWN_RUN")
        return deepcopy(ctx)

    @sim_app.post("/api/v1/trials")
    def sim_trials(req: dict):
        ctx = sim_state["contexts"].get(req["run_id"])
        sw03 = ctx["switches"].get("SW-03") if ctx else None
        if sim_state["drift_on_trial"] and ctx is not None:
            ctx["state_version"] += 1
        return mock_trials(req, sw03=sw03)

    with TemporaryDirectory() as folder:
        db = Store(f"sqlite:///{folder}/a09.db", lambda: now_ts)
        be_srv, be_thr, be_sock, be_port = _start_server(make_app(db, mqtt_enabled=False))
        sim_srv, sim_thr, sim_sock, sim_port = _start_server(sim_app)
        try:
            with db.tx() as c:
                for role in ("agent", "operator", "simulator"):
                    create_account(c, role, role, secret)

            dry_ctx, dry_events = mock_case(False)
            dry_reg = dict(example("register"), run_id=dry_ctx["run_id"],
                           devices=demo_inputs(False)["devices"]["items"])
            _seed_run(db, dry_reg, dry_events)
            sim_state["contexts"][dry_ctx["run_id"]] = deepcopy(dry_ctx)
            _sync_context(be_port, secret, dry_ctx)

            yield be_port, sim_port, secret, db, sim_state
        finally:
            _stop_server(sim_srv, sim_thr, sim_sock)
            _stop_server(be_srv, be_thr, be_sock)


def test_a09_returned_draft_recalculates_to_v2_and_blocks_old_version_overwrite(env):
    be_port, sim_port, secret, db, sim_state = env
    data = demo_inputs(False)
    rid, iid = data["run_id"], data["incident_id"]

    # 1. Agent submits v1
    with agent_draft_session("agent", secret, port=be_port) as client, \
            simulator_session(port=sim_port) as sim:
        r1 = investigate_sources(
            client.get, sim.get, sim.trial,
            run_id=rid, incident_id=iid, section="S2", trial_section="S2",
            required_kw=60, now=data["now"],
        )
        sub1 = submit_report(client, r1)
        assert sub1["status_code"] == 201
        v1 = sub1["review"]
        assert v1["version"] == 1

    # 2. Operator returns v1
    _operator_decide(be_port, secret, v1["draft_id"], version=1,
                     decision="RETURN", reason="請更新快照版本後重新試算")

    # 3. Simulator updates snapshot to v12 and syncs backend
    sim_state["contexts"][rid]["state_version"] = 12
    _sync_context(be_port, secret, sim_state["contexts"][rid])

    # 4. Agent recalculates returned v1 -> creates v2 with new submission_id
    with agent_draft_session("agent", secret, port=be_port) as client, \
            simulator_session(port=sim_port) as sim:
        res = recalculate_returned_draft(
            client, sim.get, sim.trial,
            run_id=rid, incident_id=iid, draft_id=v1["draft_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
        assert res["submitted"] is True
        assert res["created"] is True
        assert res["status_code"] == 201
        assert res["return_reason"] == "請更新快照版本後重新試算"
        assert "actor" not in res["decision"]

        v2 = res["review"]
        assert v2["version"] == 2
        assert v2["status"] == "PENDING_REVIEW"
        assert v2["draft_id"] != v1["draft_id"]
        assert v2["submission_id"] != v1["submission_id"]
        assert v2["state_version"] == 12

        # Idempotent replay of v2 report -> 200, still only 2 drafts total
        replay = submit_report(client, res["report"])
        assert replay["status_code"] == 200
        assert replay["idempotent_replay"] is True
        assert replay["review"]["draft_id"] == v2["draft_id"]
        hist = client.get(f"/api/v1/runs/{rid}/incidents/{iid}/drafts")
        assert hist["total"] == 2

        # Old-version overwrite attempt using v1 draft_id MUST be rejected
        with pytest.raises(BackendError, match="非最新版本"):
            recalculate_returned_draft(
                client, sim.get, sim.trial,
                run_id=rid, incident_id=iid, draft_id=v1["draft_id"],
                section="S2", trial_section="S2", required_kw=60, now=data["now"],
            )
        assert client.get(f"/api/v1/runs/{rid}/incidents/{iid}/drafts")["total"] == 2

    _assert_no_sessions(db)


def test_a09_rejects_non_returned_and_wrong_incident(env):
    be_port, sim_port, secret, db, _ = env
    data = demo_inputs(False)
    rid, iid = data["run_id"], data["incident_id"]

    with agent_draft_session("agent", secret, port=be_port) as client, \
            simulator_session(port=sim_port) as sim:
        r1 = investigate_sources(
            client.get, sim.get, sim.trial,
            run_id=rid, incident_id=iid, section="S2", trial_section="S2",
            required_kw=60, now=data["now"],
        )
        v1 = submit_report(client, r1)["review"]

        # PENDING_REVIEW cannot be recalculated as returned
        with pytest.raises(BackendError, match="RETURNED"):
            read_returned_draft(client, run_id=rid, incident_id=iid, draft_id=v1["draft_id"])

        # Wrong incident rejected
        with pytest.raises(BackendError, match="不屬於"):
            read_returned_draft(client, run_id=rid, incident_id="INC-OTHER", draft_id=v1["draft_id"])

    # STANDBY (approved) cannot be recalculated as returned
    _operator_decide(be_port, secret, v1["draft_id"], version=1,
                     decision="APPROVE", plan_id="P1", reason=None)
    with agent_draft_session("agent", secret, port=be_port) as client:
        with pytest.raises(BackendError, match="RETURNED"):
            read_returned_draft(client, run_id=rid, incident_id=iid, draft_id=v1["draft_id"])

    _assert_no_sessions(db)


def test_a09_unchanged_snapshot_and_manual_drift_stop_without_resubmit(env):
    be_port, sim_port, secret, db, sim_state = env
    data = demo_inputs(False)
    rid, iid = data["run_id"], data["incident_id"]

    with agent_draft_session("agent", secret, port=be_port) as client, \
            simulator_session(port=sim_port) as sim:
        r1 = investigate_sources(
            client.get, sim.get, sim.trial,
            run_id=rid, incident_id=iid, section="S2", trial_section="S2",
            required_kw=60, now=data["now"],
        )
        v1 = submit_report(client, r1)["review"]

    _operator_decide(be_port, secret, v1["draft_id"], version=1,
                     decision="RETURN", reason="請確認最新水位")

    # Case 1: Snapshot/evidence unchanged -> same submission_id -> stops cleanly (MANUAL), no submit
    with agent_draft_session("agent", secret, port=be_port) as client, \
            simulator_session(port=sim_port) as sim:
        res_same = recalculate_returned_draft(
            client, sim.get, sim.trial,
            run_id=rid, incident_id=iid, draft_id=v1["draft_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
        assert res_same["submitted"] is False
        assert res_same["outcome"] == "MANUAL"
        assert res_same["review"] is None
        assert "submission_id" in res_same["summary"]
        assert client.get(f"/api/v1/runs/{rid}/incidents/{iid}/drafts")["total"] == 1

    # Case 2: Snapshot drifts during trial -> MANUAL -> stops cleanly, no submit
    sim_state["contexts"][rid]["state_version"] = 12
    _sync_context(be_port, secret, sim_state["contexts"][rid])
    sim_state["drift_on_trial"] = True
    with agent_draft_session("agent", secret, port=be_port) as client, \
            simulator_session(port=sim_port) as sim:
        res_drift = recalculate_returned_draft(
            client, sim.get, sim.trial,
            run_id=rid, incident_id=iid, draft_id=v1["draft_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
        assert res_drift["submitted"] is False
        assert res_drift["outcome"] == "MANUAL"
        assert res_drift["review"] is None
        assert client.get(f"/api/v1/runs/{rid}/incidents/{iid}/drafts")["total"] == 1

    _assert_no_sessions(db)


def test_a09_a11_rejects_actor_leak_in_decision():
    review = {"draft_id": "D-1", "version": 1}
    leaked = {
        "decision_id": "DEC-1",
        "draft_id": "D-1",
        "version": 1,
        "decision": "RETURN",
        "plan_id": None,
        "reason": "重算",
        "decided_at": "2027-01-04T02:30:04Z",
        "status": "RETURNED",
        "actor": "op-secret",
    }
    with pytest.raises(BackendError, match="審核人"):
        _validate_decision(leaked, review)


def test_a09_a11_timeout_during_resubmit_does_not_blind_retry(monkeypatch):
    data = demo_inputs(False)
    r1 = investigate(data)
    v1_review = dict(r1["draft"], draft_id="D-V1", version=1, status="RETURNED")

    ctx_v12 = deepcopy(data["context"])
    ctx_v12["state_version"] = 12
    calls = []

    def respond(request):
        calls.append((request.method, request.url.path))
        p = request.url.path
        if p.endswith("/auth/login"):
            return httpx.Response(200, json={"role": "agent", "token_type": "bearer", "access_token": "tok1"})
        if p.endswith("/auth/me"):
            return httpx.Response(200, json={"username": "agent", "role": "agent"})
        if p.endswith("/auth/logout"):
            return httpx.Response(204)
        if p == "/api/v1/drafts/D-V1":
            return httpx.Response(200, json=v1_review)
        if p == "/api/v1/drafts/D-V1/decision":
            return httpx.Response(200, json={
                "decision_id": "DEC-1", "draft_id": "D-V1", "version": 1,
                "decision": "RETURN", "plan_id": None, "reason": "請更新快照",
                "decided_at": "2027-01-04T02:30:04Z", "status": "RETURNED",
            })
        if request.method == "GET" and p.endswith("/drafts"):
            return httpx.Response(200, json={"items": [v1_review], "total": 1})
        if p.endswith("/devices"):
            return httpx.Response(200, json=data["devices"])
        if p.endswith("/events") and "/incidents/" in p:
            return httpx.Response(200, json=data["incident"])
        if p == "/api/v1/events":
            return httpx.Response(200, json=data["history"])
        if p.endswith("/device-status"):
            return httpx.Response(200, json=data["statuses"])
        if p.endswith("/connectivity-summary"):
            return httpx.Response(200, json=data["connectivity"])
        if request.method == "POST" and p.endswith("/drafts"):
            raise httpx.ReadTimeout("private-resubmit-timeout")
        raise AssertionError(f"unexpected {request.method} {p}")

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(respond), **kw),
    )

    with agent_draft_session("agent", "secret-pw") as client:
        with pytest.raises(BackendError, match="逾時") as exc:
            recalculate_returned_draft(
                client, lambda _path: deepcopy(ctx_v12), mock_trials,
                run_id=data["run_id"], incident_id=data["incident_id"], draft_id="D-V1",
                section="S2", trial_section="S2", required_kw=60, now=data["now"],
            )
    assert "private" not in str(exc.value)
    assert "secret-pw" not in str(exc.value)
    post_drafts = [c for c in calls if c[0] == "POST" and c[1].endswith("/drafts")]
    assert len(post_drafts) == 1  # Never blindly retries POST


def test_a09_concurrent_v2_during_trial_blocks_submit_zero_posts(env):
    """Counterexample: v2 PENDING_REVIEW appears during trial; pre-submit re-check must send 0 POSTs."""
    be_port, sim_port, secret, db, sim_state = env
    data = demo_inputs(False)
    rid, iid = data["run_id"], data["incident_id"]

    # 1. Agent submits v1
    with agent_draft_session("agent", secret, port=be_port) as client, \
            simulator_session(port=sim_port) as sim:
        r1 = investigate_sources(
            client.get, sim.get, sim.trial,
            run_id=rid, incident_id=iid, section="S2", trial_section="S2",
            required_kw=60, now=data["now"],
        )
        v1 = submit_report(client, r1)["review"]

    # 2. Operator returns v1
    _operator_decide(be_port, secret, v1["draft_id"], version=1,
                     decision="RETURN", reason="請更新快照版本")

    # 3. Simulator upgrades snapshot 11 -> 12 and syncs backend
    sim_state["contexts"][rid]["state_version"] = 12
    _sync_context(be_port, secret, sim_state["contexts"][rid])

    # 4. During trial, another agent session submits a valid PENDING_REVIEW v2
    with agent_draft_session("agent", secret, port=be_port) as client, \
            simulator_session(port=sim_port) as sim:
        submit_calls = []
        orig_submit = client.submit_draft

        def spy_submit(body):
            submit_calls.append(body)
            return orig_submit(body)

        client.submit_draft = spy_submit

        def trial_with_concurrent_v2(req):
            # Another worker submits v2 before this trial returns
            with agent_draft_session("agent", secret, port=be_port) as other_client:
                other_report = investigate_sources(
                    other_client.get, sim.get, sim.trial,
                    run_id=rid, incident_id=iid, section="S2", trial_section="S2",
                    required_kw=60, now=data["now"],
                )
                v2_sub = submit_report(other_client, other_report)
                assert v2_sub["status_code"] == 201
                assert v2_sub["review"]["version"] == 2
                assert v2_sub["review"]["status"] == "PENDING_REVIEW"
            return sim.trial(req)

        res = recalculate_returned_draft(
            client, sim.get, trial_with_concurrent_v2,
            run_id=rid, incident_id=iid, draft_id=v1["draft_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
        assert res["submitted"] is False
        assert res["outcome"] == "MANUAL"
        assert res["review"] is None
        assert submit_calls == []  # Zero POST /drafts sent!
        hist = client.get(f"/api/v1/runs/{rid}/incidents/{iid}/drafts")
        assert hist["total"] == 2
        assert hist["items"][0]["version"] == 2
        assert hist["items"][0]["status"] == "PENDING_REVIEW"

    _assert_no_sessions(db)


def test_a10_explanation_review_with_unknown_model_and_return_reason():
    data = demo_inputs(False)
    report = investigate(data)
    before = deepcopy(report)

    # Local synthetic model result aligned to MOCK-S2-DRY / INC-S2-DRY / DRY-EV-201
    ev = deepcopy(data["incident"]["items"][0])
    wf = deepcopy(example("model-request"))
    wf.update(
        run_id=ev["run_id"],
        incident_id=ev["incident_id"],
        source_id=ev["source_id"],
        event_id=ev["event_id"],
        waveform_ref=ev["waveform_ref"],
    )
    model_res = classify_event_waveform(ev, lambda _r, _w: deepcopy(wf), mock_predict)
    assert model_res["cause"] == "UNKNOWN"

    explained = build_explanation(
        report,
        model_result=model_res,
        return_reason="請補查水位與最新快照",
        previous_version=1,
        events=data["incident"]["items"],
    )
    assert report == before  # Never mutates input
    assert explained["mode"] == "LOCAL_DETERMINISTIC"
    assert explained["external_model_used"] is False
    assert explained["outcome"] == "REVIEW"
    assert explained["recommended_id"] == "P1"

    text = explained["text"]
    for required in (
        "未接外部模型",
        "試算不代表已復電",
        "不執行核准或設備操作",
        "不得改選既定推薦結果",
        "既定推薦方案：P1",
        "請補查水位與最新快照",
        "第 1 版",
        "判因 UNKNOWN",
        "P2【已排除】",
        "MT-01",
    ):
        assert required in text


def test_a10_explanation_no_feasible_plan_and_manual_and_unavailable_model():
    # 1. NO_FEASIBLE_PLAN + unavailable waveform model aligned to MOCK-S2-FLOOD / FLOOD-EV-202
    flood_data = demo_inputs(True)
    flood_report = investigate(flood_data)
    flood_water_ev = deepcopy(flood_data["incident"]["items"][1])
    missing_model = classify_event_waveform(
        flood_water_ev,
        lambda _r, _w: (_ for _ in ()).throw(AssertionError("should skip")),
        mock_predict,
    )
    flood_text = render_explanation(
        flood_report,
        model_result=missing_model,
        events=flood_data["incident"]["items"],
    )
    assert "NO_FEASIBLE_PLAN" in flood_text
    assert "既定推薦方案：無" in flood_text
    assert "判因 UNKNOWN（未取得有效機率，不捏造機率）" in flood_text
    assert "未接外部模型" in flood_text

    # 2. MANUAL (missing SW-04) -> no speculation, no candidate plans
    manual_data = demo_inputs(False)
    manual_data["devices"]["items"].pop()
    manual_data["devices"]["total"] -= 1
    manual_report = investigate(manual_data)
    assert manual_report["outcome"] == "MANUAL"
    manual_text = render_explanation(manual_report)
    assert "轉人工確認（MANUAL）" in manual_text
    assert "缺資料不作推測" in manual_text
    assert "無候選方案" in manual_text

    # 3. Invalid inputs rejected
    with pytest.raises(ValueError):
        render_explanation({"outcome": "MANUAL", "summary": "x", "draft": flood_report["draft"]})
    with pytest.raises(ValueError):
        render_explanation(flood_report, return_reason="   ")


def test_a10_rejects_cross_case_and_mismatched_model_results():
    """Counterexample: foreign RAIN-002/INC-02/EV-201 TREE=0.9 must NOT be cited in MOCK-S2-DRY."""
    data = demo_inputs(False)
    report = investigate(data)

    foreign = deepcopy(example("model-result"))
    foreign.update(
        probabilities={"TREE": 0.9, "ANIMAL": 0.1, "NORMAL": 0.0},
        confidence=0.9,
        cause="TREE",
    )
    text = render_explanation(report, model_result=foreign, events=data["incident"]["items"])
    model_section = text.split("【波形模型診斷】", 1)[1].split("【候選方案與排除理由】", 1)[0]
    assert "UNKNOWN" in model_section
    assert "不符" in model_section
    for forbidden in ("TREE", "0.90", "RAIN-002", "INC-02", "EV-201"):
        assert forbidden not in model_section

    # Same run/incident/event but mismatched waveform_ref against events
    ev = data["incident"]["items"][0]
    wrong_wf = dict(
        foreign,
        run_id=ev["run_id"],
        incident_id=ev["incident_id"],
        source_id=ev["source_id"],
        event_id=ev["event_id"],
        waveform_ref="WAVE-OTHER",
    )
    text_wf = render_explanation(report, model_result=wrong_wf, events=data["incident"]["items"])
    wf_section = text_wf.split("【波形模型診斷】", 1)[1].split("【候選方案與排除理由】", 1)[0]
    assert "UNKNOWN" in wf_section
    assert "TREE" not in wf_section
    assert "WAVE-OTHER" not in wf_section

    # Same run/incident but unknown source_id or event_id
    for overrides in ({"source_id": "sim-other"}, {"event_id": "EV-OTHER"}):
        bad = {
            **foreign,
            "run_id": ev["run_id"],
            "incident_id": ev["incident_id"],
            "source_id": ev["source_id"],
            "event_id": ev["event_id"],
            "waveform_ref": ev["waveform_ref"],
            **overrides,
        }
        t = render_explanation(report, model_result=bad)
        sec = t.split("【波形模型診斷】", 1)[1].split("【候選方案與排除理由】", 1)[0]
        assert "UNKNOWN" in sec
        assert "TREE" not in sec
