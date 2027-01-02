"""A12: Independent QA end-to-end acceptance across A04–A11 on local synthetic services.

Uses real local Phase 3/4 FastAPI backend (temporary SQLite), local synthetic
simulator HTTP service, and local synthetic model HTTP service on 127.0.0.1
random ports. Stops strictly at operator approval -> STANDBY (no execution,
no device commands, no cross-team integration claim).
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
from storage import Store, drafts
from agent import query as a04_query
from agent.backend import BackendError, agent_session
from agent.explain import build_explanation, render_explanation
from agent.main import demo_inputs, example, investigate_sources, mock_case, mock_trials
from agent.model import classify_event_waveform, mock_predict, model_session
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


def _login(port, username, password):
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as c:
        res = c.post("/api/v1/auth/login", json={"username": username, "password": password})
        assert res.status_code == 200
        return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _logout(port, headers):
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as c:
        assert c.post("/api/v1/auth/logout", headers=headers).status_code == 204


def _make_s2_case(run_id, incident_id, *, flood=False):
    ctx, events = mock_case(flood)
    ctx["run_id"] = run_id
    ctx["incident_id"] = incident_id
    for ev in events:
        ev["run_id"] = run_id
        ev["incident_id"] = incident_id
        ev["event_id"] = f"{run_id}-{ev['event_id']}"
    reg = dict(example("register"), run_id=run_id, devices=demo_inputs(flood)["devices"]["items"])
    return reg, ctx, events


@pytest.fixture(scope="module")
def a12_stack():
    """Isolated local backend + simulator stub + model stub on 127.0.0.1 random ports."""
    now_ts = datetime.fromisoformat(demo_inputs()["now"]).timestamp()
    secret = secrets.token_urlsafe(32)
    sim_state = {"contexts": {}, "waveforms": {}, "on_trial": None}
    mdl_state = {"mode": "low"}

    sim_app = FastAPI()

    @sim_app.get("/api/v1/runs/{run_id}/context")
    def sim_ctx(run_id: str):
        ctx = sim_state["contexts"].get(run_id)
        if ctx is None:
            raise HTTPException(404, "UNKNOWN_RUN")
        return deepcopy(ctx)

    @sim_app.get("/api/v1/runs/{run_id}/waveforms/{wf_ref}")
    def sim_wf(run_id: str, wf_ref: str):
        wf = sim_state["waveforms"].get((run_id, wf_ref))
        if wf is None:
            raise HTTPException(404, "UNKNOWN_WAVEFORM")
        return deepcopy(wf)

    @sim_app.post("/api/v1/trials")
    def sim_trial(req: dict):
        if sim_state["on_trial"] is not None:
            sim_state["on_trial"](req)
        ctx = sim_state["contexts"].get(req["run_id"])
        return mock_trials(req, sw03=ctx["switches"].get("SW-03") if ctx else None)

    mdl_app = FastAPI()

    @mdl_app.post("/api/v1/predict")
    def mdl_predict(req: dict):
        if mdl_state["mode"] == "tree_090":
            res = mock_predict(req)
            res.update(
                probabilities={"TREE": 0.90, "ANIMAL": 0.10, "NORMAL": 0.0},
                cause="TREE",
                confidence=0.90,
            )
            return res
        return mock_predict(req)

    with TemporaryDirectory() as folder:
        db = Store(f"sqlite:///{folder}/qa_a12.db", lambda: now_ts)
        be_srv, be_thr, be_sock, be_port = _start_server(make_app(db, mqtt_enabled=False))
        sim_srv, sim_thr, sim_sock, sim_port = _start_server(sim_app)
        mdl_srv, mdl_thr, mdl_sock, mdl_port = _start_server(mdl_app)
        try:
            with db.tx() as c:
                create_account(c, "a12_agent", "agent", secret)
                create_account(c, "a12_simulator", "simulator", secret)
                create_account(c, "a12_operator_hidden", "operator", secret)
                create_account(c, "a12_viewer", "viewer", secret)
                create_account(c, "a12_admin", "admin", secret)

            # 1. Seed DRY S2 case
            dry_reg, dry_ctx, dry_events = _make_s2_case("A12-S2-DRY", "INC-A12-DRY", flood=False)
            _seed_run(db, dry_reg, dry_events)
            sim_state["contexts"][dry_ctx["run_id"]] = deepcopy(dry_ctx)
            sim_state["waveforms"][(dry_ctx["run_id"], dry_events[0]["waveform_ref"])] = dict(
                example("model-request"),
                run_id=dry_ctx["run_id"],
                incident_id=dry_ctx["incident_id"],
                source_id=dry_events[0]["source_id"],
                event_id=dry_events[0]["event_id"],
                waveform_ref=dry_events[0]["waveform_ref"],
            )

            # 2. Seed FLOOD S2 case (NO_FEASIBLE_PLAN)
            flood_reg, flood_ctx, flood_events = _make_s2_case("A12-S2-FLOOD", "INC-A12-FLOOD", flood=True)
            _seed_run(db, flood_reg, flood_events)
            sim_state["contexts"][flood_ctx["run_id"]] = deepcopy(flood_ctx)

            # 3. Seed RAIN-002 (5 devices, NO SW-04 -> MANUAL)
            _seed_run(db, example("register"), [example("event"), example("water")])
            sim_state["contexts"]["RAIN-002"] = example("agent-context")
            sim_state["waveforms"][("RAIN-002", "WAVE-02")] = example("model-request")

            # 4. Seed competition case for A09 concurrent v2 check
            race_reg, race_ctx, race_events = _make_s2_case("A12-S2-RACE", "INC-A12-RACE", flood=False)
            _seed_run(db, race_reg, race_events)
            sim_state["contexts"][race_ctx["run_id"]] = deepcopy(race_ctx)

            yield be_port, sim_port, mdl_port, secret, db, sim_state, mdl_state
        finally:
            _stop_server(mdl_srv, mdl_thr, mdl_sock)
            _stop_server(sim_srv, sim_thr, sim_sock)
            _stop_server(be_srv, be_thr, be_sock)


def _assert_zero_sessions(db):
    with db.tx() as c:
        assert c.scalar(select(func.count()).select_from(sessions)) == 0


def test_qa_a12_full_pipeline_to_operator_standby_and_cross_incident_guard(a12_stack):
    """A04 -> A05/A06 -> A07 -> A08 -> A10 -> Operator RETURN -> A09 Recalc v2 -> Operator APPROVE -> STANDBY."""
    be_port, sim_port, mdl_port, secret, db, sim_state, mdl_state = a12_stack
    now = demo_inputs()["now"]
    rid, iid = "A12-S2-DRY", "INC-A12-DRY"
    ctx_v11 = deepcopy(sim_state["contexts"][rid])

    sim_hdr = _login(be_port, "a12_simulator", secret)
    op_hdr = _login(be_port, "a12_operator_hidden", secret)
    vw_hdr = _login(be_port, "a12_viewer", secret)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{be_port}", trust_env=False) as http:
            # Simulator syncs v11 snapshot
            assert http.put(f"/api/v1/runs/{rid}/context", headers=sim_hdr, json=ctx_v11).status_code == 200

            # A04: read-only incident query
            with agent_session("a12_agent", secret, port=be_port) as ro_get:
                inc_data = a04_query.read_incident(ro_get, rid, iid)
                assert inc_data["event_count"] == 2
                ev_uv = next(e for e in inc_data["events"] if e["event_type"] == "UNDERVOLTAGE")

            # A05/A06 + A07 + A08 + A10
            mdl_state["mode"] = "low"
            with agent_draft_session("a12_agent", secret, port=be_port) as client, \
                    simulator_session(port=sim_port) as sim, \
                    model_session(port=mdl_port) as mdl:
                rep1 = investigate_sources(
                    client.get, sim.get, sim.trial,
                    run_id=rid, incident_id=iid,
                    section="S2", trial_section="S2", required_kw=60, now=now,
                )
                assert rep1["outcome"] == "REVIEW"
                assert rep1["draft"]["recommended_id"] == "P1"

                # A07: same-incident low-confidence UNKNOWN
                m_low = classify_event_waveform(ev_uv, sim.get_waveform, mdl.predict)
                assert m_low["status"] == "OK" and m_low["cause"] == "UNKNOWN"

                # A08: submit v1 (201) + idempotent replay (200) + conflict (409)
                sub1 = submit_report(client, rep1)
                assert sub1["status_code"] == 201 and sub1["review"]["status"] == "PENDING_REVIEW"
                d1_id = sub1["review"]["draft_id"]

                replay1 = submit_report(client, rep1)
                assert replay1["status_code"] == 200 and replay1["idempotent_replay"] is True

                bad_conflict = deepcopy(rep1)
                bad_conflict["draft"]["plans"][0]["reason"] = "竄改衝突"
                with pytest.raises(BackendError) as err409:
                    submit_report(client, bad_conflict)
                assert err409.value.status_code == 409

                # A10: same-incident explanation OK; foreign RAIN-002 TREE=0.90 rejected -> UNKNOWN
                exp1 = build_explanation(rep1, model_result=m_low, events=inc_data["events"])
                assert exp1["external_model_used"] is False
                assert "試算不代表已復電" in exp1["text"]
                assert "判因 UNKNOWN" in exp1["text"]

                mdl_state["mode"] = "tree_090"
                foreign_tree = classify_event_waveform(example("event"), sim.get_waveform, mdl.predict)
                assert foreign_tree["cause"] == "TREE"
                cross_txt = render_explanation(rep1, model_result=foreign_tree, events=inc_data["events"])
                assert "保留 UNKNOWN" in cross_txt
                assert "判因 TREE" not in cross_txt
                assert "事件 EV-201" not in cross_txt

            # Synthetic operator RETURNs v1
            ret = http.post(
                f"/api/v1/drafts/{d1_id}/decisions",
                headers=op_hdr,
                json={"version": 1, "decision": "RETURN", "plan_id": None, "reason": "請待新快照重算"},
            )
            assert ret.status_code == 201 and ret.json()["status"] == "RETURNED"
            # Viewer cannot inspect decision (403)
            assert http.get(f"/api/v1/drafts/{d1_id}/decision", headers=vw_hdr).status_code == 403

            # Advance simulator snapshot to v12 -> A09 recalculate & resubmit v2
            ctx_v12 = deepcopy(ctx_v11)
            ctx_v12["state_version"] = 12
            sim_state["contexts"][rid] = deepcopy(ctx_v12)
            assert http.put(f"/api/v1/runs/{rid}/context", headers=sim_hdr, json=ctx_v12).status_code == 200

            with agent_draft_session("a12_agent", secret, port=be_port) as client, \
                    simulator_session(port=sim_port) as sim:
                recalc = recalculate_returned_draft(
                    client, sim.get, sim.trial,
                    run_id=rid, incident_id=iid, draft_id=d1_id,
                    section="S2", trial_section="S2", required_kw=60, now=now,
                )
                assert recalc["submitted"] is True
                assert recalc["status_code"] == 201
                assert recalc["review"]["version"] == 2
                assert recalc["review"]["status"] == "PENDING_REVIEW"
                assert "actor" not in recalc["decision"]
                assert "a12_operator_hidden" not in json.dumps(recalc, ensure_ascii=False)
                d2_id = recalc["review"]["draft_id"]

                exp2 = render_explanation(
                    recalc["report"],
                    return_reason=recalc["return_reason"],
                    previous_version=1,
                )
                assert "第 1 版去識別退回理由「請待新快照重算」" in exp2
                assert "a12_operator_hidden" not in exp2

            # Synthetic operator APPROVEs v2 -> stops at STANDBY (no execution!)
            appr = http.post(
                f"/api/v1/drafts/{d2_id}/decisions",
                headers=op_hdr,
                json={"version": 2, "decision": "APPROVE", "plan_id": "P1", "reason": None},
            )
            assert appr.status_code == 201
            assert appr.json()["status"] == "STANDBY"

            # Duplicate decision on STANDBY v2 -> 409 ALREADY_DECIDED
            dup = http.post(
                f"/api/v1/drafts/{d2_id}/decisions",
                headers=op_hdr,
                json={"version": 2, "decision": "APPROVE", "plan_id": "P1", "reason": None},
            )
            assert dup.status_code == 409
            assert dup.json()["code"] == "ALREADY_DECIDED"
    finally:
        _logout(be_port, vw_hdr)
        _logout(be_port, op_hdr)
        _logout(be_port, sim_hdr)

    _assert_zero_sessions(db)


def test_qa_a12_no_feasible_plan_manual_rbac_and_recalc_competition(a12_stack):
    """Verify NO_FEASIBLE_PLAN cannot be approved, MANUAL never submits, RBAC blocks escalation, and A09 race stops."""
    be_port, sim_port, _, secret, db, sim_state, _ = a12_stack
    now = demo_inputs()["now"]

    sim_hdr = _login(be_port, "a12_simulator", secret)
    op_hdr = _login(be_port, "a12_operator_hidden", secret)
    agent_hdr = _login(be_port, "a12_agent", secret)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{be_port}", trust_env=False) as http:
            # 1. FLOOD -> NO_FEASIBLE_PLAN (201) -> operator CANNOT approve P1
            f_rid, f_iid = "A12-S2-FLOOD", "INC-A12-FLOOD"
            assert http.put(
                f"/api/v1/runs/{f_rid}/context", headers=sim_hdr, json=sim_state["contexts"][f_rid]
            ).status_code == 200
            with agent_draft_session("a12_agent", secret, port=be_port) as client, \
                    simulator_session(port=sim_port) as sim:
                f_rep = investigate_sources(
                    client.get, sim.get, sim.trial,
                    run_id=f_rid, incident_id=f_iid,
                    section="S2", trial_section="S2", required_kw=60, now=now,
                )
                assert f_rep["outcome"] == "NO_FEASIBLE_PLAN"
                f_sub = submit_report(client, f_rep)
                assert f_sub["status_code"] == 201 and f_sub["review"]["status"] == "NO_FEASIBLE_PLAN"
                f_draft_id = f_sub["review"]["draft_id"]

            bad_appr = http.post(
                f"/api/v1/drafts/{f_draft_id}/decisions",
                headers=op_hdr,
                json={"version": 1, "decision": "APPROVE", "plan_id": "P1", "reason": None},
            )
            assert bad_appr.status_code == 409

            # 2. Standard RAIN-002 (no SW-04) -> MANUAL -> never submits (0 drafts)
            with agent_draft_session("a12_agent", secret, port=be_port) as client, \
                    simulator_session(port=sim_port) as sim:
                m_rep = investigate_sources(
                    client.get, sim.get, sim.trial,
                    run_id="RAIN-002", incident_id="INC-02",
                    section="S2", trial_section="S2", required_kw=60, now=now,
                )
                assert m_rep["outcome"] == "MANUAL" and m_rep["draft"] is None
                m_res = submit_report(client, m_rep)
                assert m_res["submitted"] is False
                assert client.get("/api/v1/runs/RAIN-002/incidents/INC-02/drafts")["total"] == 0
                assert "值班人員" in render_explanation(m_rep)

            # 3. RBAC: agent cannot decide (403); non-agent roles cannot open draft session
            assert http.post(
                f"/api/v1/drafts/{f_draft_id}/decisions",
                headers=agent_hdr,
                json={"version": 1, "decision": "RETURN", "plan_id": None, "reason": "越權"},
            ).status_code == 403
            for bad_user in ("a12_viewer", "a12_operator_hidden", "a12_simulator", "a12_admin"):
                with pytest.raises(BackendError, match="Agent"):
                    with agent_draft_session(bad_user, secret, port=be_port):
                        pytest.fail("non-agent must not open draft session")

            # 4. A09 Recalc competition: concurrent v2 appears during trial -> pre-submit recheck stops with 0 POSTs
            r_rid, r_iid = "A12-S2-RACE", "INC-A12-RACE"
            r_ctx11 = deepcopy(sim_state["contexts"][r_rid])
            assert http.put(f"/api/v1/runs/{r_rid}/context", headers=sim_hdr, json=r_ctx11).status_code == 200
            with agent_draft_session("a12_agent", secret, port=be_port) as client, \
                    simulator_session(port=sim_port) as sim:
                r_rep1 = investigate_sources(
                    client.get, sim.get, sim.trial,
                    run_id=r_rid, incident_id=r_iid,
                    section="S2", trial_section="S2", required_kw=60, now=now,
                )
                r_d1_id = submit_report(client, r_rep1)["review"]["draft_id"]

            assert http.post(
                f"/api/v1/drafts/{r_d1_id}/decisions",
                headers=op_hdr,
                json={"version": 1, "decision": "RETURN", "plan_id": None, "reason": "重算競爭測試"},
            ).status_code == 201

            r_ctx12 = deepcopy(r_ctx11)
            r_ctx12["state_version"] = 12
            sim_state["contexts"][r_rid] = deepcopy(r_ctx12)
            assert http.put(f"/api/v1/runs/{r_rid}/context", headers=sim_hdr, json=r_ctx12).status_code == 200

            # Pre-build a competing v2 draft to inject into backend during trial
            with agent_draft_session("a12_agent", secret, port=be_port) as client, \
                    simulator_session(port=sim_port) as sim:
                competing_rep = investigate_sources(
                    client.get, sim.get, sim.trial,
                    run_id=r_rid, incident_id=r_iid,
                    section="S2", trial_section="S2", required_kw=60, now=now,
                )
                competing_body = deepcopy(competing_rep["draft"])
                competing_body["submission_id"] = "SUB-COMPETING-V2"

            def inject_competing_v2(_req):
                sim_state["on_trial"] = None
                resp = http.post(
                    f"/api/v1/runs/{r_rid}/incidents/{r_iid}/drafts",
                    headers=agent_hdr,
                    json=competing_body,
                )
                assert resp.status_code == 201

            sim_state["on_trial"] = inject_competing_v2
            with agent_draft_session("a12_agent", secret, port=be_port) as client, \
                    simulator_session(port=sim_port) as sim:
                r_out = recalculate_returned_draft(
                    client, sim.get, sim.trial,
                    run_id=r_rid, incident_id=r_iid, draft_id=r_d1_id,
                    section="S2", trial_section="S2", required_kw=60, now=now,
                )
                assert r_out["submitted"] is False
                assert r_out["outcome"] == "MANUAL"
                assert r_out["review"] is None
                # Only v1 (RETURNED) + competing v2 (PENDING_REVIEW) exist; NO v3 submitted!
                hist = client.get(f"/api/v1/runs/{r_rid}/incidents/{r_iid}/drafts")
                assert hist["total"] == 2
                assert [(x["version"], x["status"]) for x in hist["items"]] == [
                    (2, "PENDING_REVIEW"),
                    (1, "RETURNED"),
                ]
    finally:
        sim_state["on_trial"] = None
        _logout(be_port, agent_hdr)
        _logout(be_port, op_hdr)
        _logout(be_port, sim_hdr)

    _assert_zero_sessions(db)
