"""A12: Local synthetic joint flow test covering A04 through A11 end-to-end.

Wires together three isolated local loopback servers on 127.0.0.1 random ports:
1. Existing FastAPI backend (make_app) backed by temporary SQLite (no preview DB).
2. Local synthetic simulator HTTP stub (/context, /trials, /waveforms).
3. Local synthetic model HTTP stub (/predict).

Stops strictly at synthetic operator APPROVE -> STANDBY (no execution or switch
commands). Local synthetic test doubles only; NOT cross-team integration.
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
from agent.backend import BackendError, agent_session
from agent.explain import build_explanation, render_explanation
from agent.main import demo_inputs, example, investigate_sources, mock_case, mock_trials
from agent.model import classify_event_waveform, mock_predict, model_session
from agent.query import read_incident
from agent.recalc import recalculate_returned_draft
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
    """Test-only synthetic operator action; Agent itself never approves or executes."""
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
def stack():
    now_ts = datetime.fromisoformat(demo_inputs()["now"]).timestamp()
    secret = secrets.token_urlsafe(32)
    state = {
        "contexts": {},
        "waveforms": {},
        "trial_mode": "ok",
        "drift_on_trial": False,
        "model_mode": "ok",
        "trial_calls": 0,
        "model_calls": 0,
    }

    sim_app = FastAPI()
    mdl_app = FastAPI()

    @sim_app.get("/api/v1/runs/{run_id}/context")
    def sim_context(run_id: str):
        ctx = state["contexts"].get(run_id)
        if ctx is None:
            raise HTTPException(404, "UNKNOWN_RUN")
        return deepcopy(ctx)

    @sim_app.get("/api/v1/runs/{run_id}/waveforms/{waveform_ref}")
    def sim_waveform(run_id: str, waveform_ref: str):
        wf = state["waveforms"].get((run_id, waveform_ref))
        if wf is None:
            raise HTTPException(404, "UNKNOWN_WAVEFORM")
        return deepcopy(wf)

    @sim_app.post("/api/v1/trials")
    def sim_trials(req: dict):
        state["trial_calls"] += 1
        if state["trial_mode"] == "timeout":
            time.sleep(0.25)
        ctx = state["contexts"].get(req["run_id"])
        sw03 = ctx["switches"].get("SW-03") if ctx else None
        if state["drift_on_trial"] and ctx is not None:
            ctx["state_version"] += 1
        return mock_trials(req, sw03=sw03)

    @mdl_app.post("/api/v1/predict")
    def mdl_predict(req: dict):
        state["model_calls"] += 1
        if state["model_mode"] == "timeout":
            time.sleep(0.25)
        return mock_predict(req)

    with TemporaryDirectory() as folder:
        db = Store(f"sqlite:///{folder}/a12_e2e.db", lambda: now_ts)
        be_srv, be_thr, be_sock, be_port = _start_server(make_app(db, mqtt_enabled=False))
        sim_srv, sim_thr, sim_sock, sim_port = _start_server(sim_app)
        mdl_srv, mdl_thr, mdl_sock, mdl_port = _start_server(mdl_app)
        try:
            with db.tx() as c:
                for role in ("agent", "operator", "simulator"):
                    create_account(c, role, role, secret)

            # 1. Custom S2 DRY (6 devices including SW-04)
            dry_ctx, dry_events = mock_case(False)
            dry_reg = dict(example("register"), run_id=dry_ctx["run_id"],
                           devices=demo_inputs(False)["devices"]["items"])
            _seed_run(db, dry_reg, dry_events)
            state["contexts"][dry_ctx["run_id"]] = deepcopy(dry_ctx)
            _sync_context(be_port, secret, dry_ctx)
            dry_wf = deepcopy(example("model-request"))
            dry_wf.update(
                run_id=dry_events[0]["run_id"],
                incident_id=dry_events[0]["incident_id"],
                source_id=dry_events[0]["source_id"],
                event_id=dry_events[0]["event_id"],
                waveform_ref=dry_events[0]["waveform_ref"],
            )
            state["waveforms"][(dry_ctx["run_id"], dry_wf["waveform_ref"])] = dry_wf

            # 2. Custom S2 exact 0.80m FLOOD (6 devices including SW-04)
            f80_ctx, f80_events = mock_case(True)
            f80_ctx.update(run_id="MOCK-S2-080", incident_id="INC-S2-080",
                           water_m=0.80, blocked_devices=[])
            for ev in f80_events:
                ev.update(run_id="MOCK-S2-080", incident_id="INC-S2-080")
            f80_events[1]["measurements"]["water_m"] = 0.80
            f80_reg = dict(example("register"), run_id="MOCK-S2-080",
                           devices=demo_inputs(True)["devices"]["items"])
            _seed_run(db, f80_reg, f80_events)
            state["contexts"]["MOCK-S2-080"] = deepcopy(f80_ctx)
            _sync_context(be_port, secret, f80_ctx)

            # 3. Standard RAIN-002 (5 devices, NO SW-04) — kept strictly separate from custom S2
            _seed_run(db, example("register"), [example("event"), example("water")])
            rain_ctx = example("agent-context")
            state["contexts"]["RAIN-002"] = deepcopy(rain_ctx)
            _sync_context(be_port, secret, rain_ctx)
            rain_wf = example("model-request")
            state["waveforms"][("RAIN-002", rain_wf["waveform_ref"])] = rain_wf

            yield be_port, sim_port, mdl_port, secret, db, state
        finally:
            _stop_server(mdl_srv, mdl_thr, mdl_sock)
            _stop_server(sim_srv, sim_thr, sim_sock)
            _stop_server(be_srv, be_thr, be_sock)


def test_a12_joint_s2_full_flow_to_standby_stop(stack):
    """A04 -> A05/A06 -> A07 -> A08 (201/200) -> A10 -> RETURN -> A09 (v2/200) -> A10 -> STANDBY."""
    be_port, sim_port, mdl_port, secret, db, state = stack
    data = demo_inputs(False)
    rid, iid, now = data["run_id"], data["incident_id"], data["now"]

    # A04: read-only incident query
    with agent_session("agent", secret, port=be_port) as ro_get:
        incident = read_incident(ro_get, rid, iid)
    assert incident["event_count"] == 2
    assert {e["event_id"] for e in incident["events"]} == {"DRY-EV-201", "DRY-EV-202"}
    _assert_no_sessions(db)

    # A05 + A06 + A07 + A08 + A10 (v1)
    with agent_draft_session("agent", secret, port=be_port) as client, \
            simulator_session(port=sim_port) as sim, \
            model_session(port=mdl_port) as mdl:
        report_v1 = investigate_sources(
            client.get, sim.get, sim.trial,
            run_id=rid, incident_id=iid, section="S2", trial_section="S2",
            required_kw=60, now=now,
        )
        assert report_v1["outcome"] == "REVIEW"
        assert report_v1["draft"]["recommended_id"] == "P1"

        # A07: waveform fetch + model predict (matched to DRY-EV-201, low confidence UNKNOWN)
        ev_uv = next(e for e in incident["events"] if e["event_type"] == "UNDERVOLTAGE")
        ev_w = next(e for e in incident["events"] if e["device_id"] == "WL-01")
        model_v1 = classify_event_waveform(ev_uv, sim.get_waveform, mdl.predict)
        assert model_v1["status"] == "OK"
        assert model_v1["cause"] == "UNKNOWN"
        assert model_v1["event_id"] == "DRY-EV-201"
        model_water = classify_event_waveform(ev_w, sim.get_waveform, mdl.predict)
        assert model_water["status"] == "SKIPPED"
        assert model_water["probabilities"] is None

        # A08: submit v1 (201) and idempotent replay (200)
        sub_v1 = submit_report(client, report_v1)
        assert sub_v1["submitted"] is True
        assert sub_v1["status_code"] == 201
        assert sub_v1["created"] is True
        v1 = sub_v1["review"]
        assert v1["version"] == 1
        assert v1["status"] == "PENDING_REVIEW"

        replay_v1 = submit_report(client, report_v1)
        assert replay_v1["status_code"] == 200
        assert replay_v1["idempotent_replay"] is True
        assert replay_v1["review"]["draft_id"] == v1["draft_id"]

        # A10 (v1): Traditional Chinese explanation grounded in v1 evidence
        exp_v1 = build_explanation(report_v1, model_result=model_v1, events=incident["events"])
        assert exp_v1["external_model_used"] is False
        assert exp_v1["recommended_id"] == "P1"
        assert "未接外部模型" in exp_v1["text"]
        assert "試算不代表已復電" in exp_v1["text"]
        assert "判因 UNKNOWN" in exp_v1["text"]
        assert "P2【已排除】" in exp_v1["text"]

    _assert_no_sessions(db)

    # Synthetic operator returns v1
    ret_receipt = _operator_decide(
        be_port, secret, v1["draft_id"], version=1,
        decision="RETURN", reason="請同步最新快照並重新試算",
    )
    assert ret_receipt["status"] == "RETURNED"

    # Simulator advances snapshot 11 -> 12 and syncs backend
    state["contexts"][rid]["state_version"] = 12
    _sync_context(be_port, secret, state["contexts"][rid])

    # A09 + A10 (v2): recalculate returned v1 -> submit v2 -> idempotent replay -> block v1 overwrite
    with agent_draft_session("agent", secret, port=be_port) as client, \
            simulator_session(port=sim_port) as sim:
        recalc = recalculate_returned_draft(
            client, sim.get, sim.trial,
            run_id=rid, incident_id=iid, draft_id=v1["draft_id"],
            section="S2", trial_section="S2", required_kw=60, now=now,
        )
        assert recalc["submitted"] is True
        assert recalc["status_code"] == 201
        assert "actor" not in recalc["decision"]
        assert recalc["return_reason"] == "請同步最新快照並重新試算"

        v2 = recalc["review"]
        assert v2["version"] == 2
        assert v2["status"] == "PENDING_REVIEW"
        assert v2["draft_id"] != v1["draft_id"]
        assert v2["submission_id"] != v1["submission_id"]
        assert v2["state_version"] == 12

        replay_v2 = submit_report(client, recalc["report"])
        assert replay_v2["status_code"] == 200
        assert replay_v2["review"]["draft_id"] == v2["draft_id"]
        assert client.get(f"/api/v1/runs/{rid}/incidents/{iid}/drafts")["total"] == 2

        # Old v1 cannot overwrite v2
        with pytest.raises(BackendError, match="非最新版本"):
            recalculate_returned_draft(
                client, sim.get, sim.trial,
                run_id=rid, incident_id=iid, draft_id=v1["draft_id"],
                section="S2", trial_section="S2", required_kw=60, now=now,
            )

        # A10 (v2): includes de-identified return reason, no secrets/actor
        exp_v2 = render_explanation(
            recalc["report"],
            model_result=model_v1,
            return_reason=recalc["return_reason"],
            previous_version=v1["version"],
            events=incident["events"],
        )
        assert "第 1 版" in exp_v2
        assert "請同步最新快照並重新試算" in exp_v2
        assert "既定推薦方案：P1" in exp_v2
        assert "未接外部模型" in exp_v2
        assert secret not in exp_v2

    _assert_no_sessions(db)

    # Synthetic operator approves v2 -> STANDBY and STOP (no execution / no commands)
    approved = _operator_decide(
        be_port, secret, v2["draft_id"], version=2,
        decision="APPROVE", plan_id="P1", reason=None,
    )
    assert approved["status"] == "STANDBY"
    with agent_session("agent", secret, port=be_port) as ro_get:
        final_v2 = ro_get(f"/api/v1/drafts/{v2['draft_id']}")
        assert final_v2["status"] == "STANDBY"
        assert final_v2["version"] == 2
    _assert_no_sessions(db)


def test_a12_standard_rain002_separated_from_custom_s2(stack):
    """Standard RAIN-002 has 5 devices (no SW-04): readable via A04/A07, MANUAL on S2, 0 drafts."""
    be_port, sim_port, mdl_port, secret, db, _ = stack
    now = demo_inputs()["now"]

    # A04 read RAIN-002
    with agent_session("agent", secret, port=be_port) as ro_get:
        inc = read_incident(ro_get, "RAIN-002", "INC-02")
    assert inc["event_count"] == 2
    assert {e["event_id"] for e in inc["events"]} == {"EV-201", "EV-202"}

    # A07 model works for RAIN-002 EV-201 waveform; A05/A06 S2 refuses to fabricate SW-04 -> MANUAL
    with agent_draft_session("agent", secret, port=be_port) as client, \
            simulator_session(port=sim_port) as sim, \
            model_session(port=mdl_port) as mdl:
        ev_uv = next(e for e in inc["events"] if e["event_id"] == "EV-201")
        model_rain = classify_event_waveform(ev_uv, sim.get_waveform, mdl.predict)
        assert model_rain["status"] == "OK"
        assert model_rain["cause"] == "UNKNOWN"
        assert model_rain["run_id"] == "RAIN-002"

        report = investigate_sources(
            client.get, sim.get, sim.trial,
            run_id="RAIN-002", incident_id="INC-02",
            section="S2", trial_section="S2", required_kw=60, now=now,
        )
        assert report["outcome"] == "MANUAL"
        assert report["draft"] is None

        sub = submit_report(client, report)
        assert sub["submitted"] is False
        assert sub["outcome"] == "MANUAL"
        assert client.get("/api/v1/runs/RAIN-002/incidents/INC-02/drafts")["total"] == 0

        text = render_explanation(report, model_result=model_rain)
        assert "轉人工確認（MANUAL）" in text
        assert "無候選方案" in text
        assert "UNKNOWN" in text
        assert "未接外部模型" in text

    _assert_no_sessions(db)


def test_a12_joint_080m_flood_and_a11_failures_and_cross_case_guard(stack):
    """Joint check: 0.80m NO_FEASIBLE_PLAN + drift/timeout MANUAL (0 drafts) + model timeout + cross-case guard."""
    be_port, sim_port, mdl_port, secret, db, state = stack
    now = demo_inputs()["now"]

    with agent_draft_session("agent", secret, port=be_port) as client, \
            simulator_session(port=sim_port, timeout=0.1, retries=0) as sim, \
            model_session(port=mdl_port, timeout=0.1) as mdl:
        # 1. Exact 0.80m flood -> NO_FEASIBLE_PLAN submitted (201) + replay (200)
        flood_rep = investigate_sources(
            client.get, sim.get, sim.trial,
            run_id="MOCK-S2-080", incident_id="INC-S2-080",
            section="S2", trial_section="S2", required_kw=60, now=now,
        )
        assert flood_rep["outcome"] == "NO_FEASIBLE_PLAN"
        f_sub = submit_report(client, flood_rep)
        assert f_sub["status_code"] == 201
        assert f_sub["review"]["status"] == "NO_FEASIBLE_PLAN"
        assert f_sub["review"]["recommended_id"] is None
        f_rep = submit_report(client, flood_rep)
        assert f_rep["status_code"] == 200
        f_text = render_explanation(flood_rep)
        assert "NO_FEASIBLE_PLAN" in f_text
        assert "既定推薦方案：無" in f_text

        # 2. Cross-case foreign model result (RAIN-002 TREE=0.9) rejected in MOCK-S2-080 explanation
        foreign = deepcopy(example("model-result"))
        foreign.update(probabilities={"TREE": 0.9, "ANIMAL": 0.1, "NORMAL": 0.0},
                       confidence=0.9, cause="TREE")
        guarded = render_explanation(flood_rep, model_result=foreign)
        mdl_sec = guarded.split("【波形模型診斷】", 1)[1].split("【候選方案與排除理由】", 1)[0]
        assert "UNKNOWN" in mdl_sec
        assert "TREE" not in mdl_sec
        assert "EV-201" not in mdl_sec

        # 3. Trial timeout -> MANUAL, 1 POST /trials only, 0 POST /drafts
        state["trial_calls"] = 0
        state["trial_mode"] = "timeout"
        to_rep = investigate_sources(
            client.get, sim.get, sim.trial,
            run_id="MOCK-S2-DRY", incident_id="INC-S2-DRY",
            section="S2", trial_section="S2", required_kw=60, now=now,
        )
        assert to_rep["outcome"] == "MANUAL"
        assert state["trial_calls"] == 1
        assert submit_report(client, to_rep)["submitted"] is False
        assert client.get("/api/v1/runs/MOCK-S2-DRY/incidents/INC-S2-DRY/drafts")["total"] == 0

        # 4. Snapshot drift during trial -> MANUAL, 0 POST /drafts
        state["trial_mode"] = "ok"
        state["drift_on_trial"] = True
        drift_rep = investigate_sources(
            client.get, sim.get, sim.trial,
            run_id="MOCK-S2-DRY", incident_id="INC-S2-DRY",
            section="S2", trial_section="S2", required_kw=60, now=now,
        )
        assert drift_rep["outcome"] == "MANUAL"
        assert submit_report(client, drift_rep)["submitted"] is False
        assert client.get("/api/v1/runs/MOCK-S2-DRY/incidents/INC-S2-DRY/drafts")["total"] == 0

        # 5. Model timeout -> UNKNOWN without fabricated probabilities
        state["model_mode"] = "timeout"
        state["model_calls"] = 0
        dry_ev = mock_case(False)[1][0]
        mdl_to = classify_event_waveform(dry_ev, sim.get_waveform, mdl.predict)
        assert mdl_to["status"] == "MODEL_UNAVAILABLE"
        assert mdl_to["cause"] == "UNKNOWN"
        assert mdl_to["probabilities"] is None
        assert mdl_to["confidence"] is None
        assert state["model_calls"] == 1

    _assert_no_sessions(db)
