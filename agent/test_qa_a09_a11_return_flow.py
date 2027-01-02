"""Independent QA contract tests for A09 (returned-draft recalculation) & A11 guardrails.

Tests against real local Phase 3/4 FastAPI backend (127.0.0.1 random port,
temporary SQLite) and existing agent/submission.py + investigate_sources:
- De-identified decision read for agent (actor stripped, never leaked)
- Latest RETURNED draft recalculation with fresh submission_id & trial_id -> v2
- Idempotent replay of RETURNED v1 (200) and conflict rejection (409)
- Cross-incident / stale-version / older-version rejection
- Snapshot drift during recalculation -> MANUAL -> never submitted
- Timeout on resubmission -> no blind retry (POST count == 1)
- RBAC: agent cannot approve/return/execute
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
from fastapi import FastAPI
from sqlalchemy import func, select

from auth import create_account, sessions
from main import make_app
from models import EVENT, HEART, Registration
from storage import Store, drafts
from agent.backend import BackendError
from agent.main import demo_inputs, example, investigate_sources, mock_case, mock_trials
from agent.recalc import read_returned_draft, recalculate_returned_draft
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


@pytest.fixture()
def a09_env():
    now = [datetime.fromisoformat(demo_inputs()["now"]).timestamp()]
    secret = secrets.token_urlsafe(32)
    with TemporaryDirectory() as folder:
        db = Store(f"sqlite:///{folder}/qa_a09.db", lambda: now[0])
        srv, thr, sock, port = _start_server(make_app(db, mqtt_enabled=False))
        try:
            with db.tx() as c:
                create_account(c, "qa_agent", "agent", secret)
                create_account(c, "qa_simulator", "simulator", secret)
                create_account(c, "op_secret_reviewer_77", "operator", secret)
                create_account(c, "qa_viewer", "viewer", secret)
            yield port, secret, db, now
        finally:
            _stop_server(srv, thr, sock)


def _draft_count(db):
    with db.tx() as c:
        return c.scalar(select(func.count()).select_from(drafts))


def _session_count(db):
    with db.tx() as c:
        return c.scalar(select(func.count()).select_from(sessions))


def test_qa_a09_returned_deidentified_recalc_and_resubmit_v2(a09_env):
    """Full A09 lifecycle: v1 PENDING_REVIEW -> operator RETURN -> agent reads de-identified decision -> v2."""
    port, secret, db, _ = a09_env
    reg, ctx_v11, events = _make_s2_case("QA-A09-01", "INC-A09-1", flood=False)
    _seed_run(db, reg, events)

    sim_hdr = _login(port, "qa_simulator", secret)
    op_hdr = _login(port, "op_secret_reviewer_77", secret)
    vw_hdr = _login(port, "qa_viewer", secret)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as c:
            # 1. Sync v11 context and submit v1
            assert c.put(f"/api/v1/runs/{ctx_v11['run_id']}/context", headers=sim_hdr, json=ctx_v11).status_code == 200

            with agent_draft_session("qa_agent", secret, port=port) as client:
                rep1 = investigate_sources(
                    client.get, lambda _: deepcopy(ctx_v11), mock_trials,
                    run_id=ctx_v11["run_id"], incident_id=ctx_v11["incident_id"],
                    section="S2", trial_section="S2", required_kw=60, now=demo_inputs()["now"],
                )
                sub1 = submit_report(client, rep1)
                assert sub1["status_code"] == 201
                d1_id = sub1["review"]["draft_id"]
                assert sub1["review"]["version"] == 1
                assert sub1["review"]["status"] == "PENDING_REVIEW"

            # 2. Operator returns v1 with reason
            ret = c.post(
                f"/api/v1/drafts/{d1_id}/decisions",
                headers=op_hdr,
                json={"version": 1, "decision": "RETURN", "plan_id": None, "reason": "請重新確認最新快照與負載"},
            )
            assert ret.status_code == 201
            assert ret.json()["status"] == "RETURNED"

            # Viewer cannot read decision (403); operator sees actor
            assert c.get(f"/api/v1/drafts/{d1_id}/decision", headers=vw_hdr).status_code == 403
            op_dec = c.get(f"/api/v1/drafts/{d1_id}/decision", headers=op_hdr)
            assert op_dec.status_code == 200
            assert op_dec.json()["actor"] == "op_secret_reviewer_77"

            # 3. Agent reads decision -> MUST be de-identified (no actor!)
            with agent_draft_session("qa_agent", secret, port=port) as client:
                agent_dec = client.get(f"/api/v1/drafts/{d1_id}/decision")
                assert agent_dec["decision"] == "RETURN"
                assert agent_dec["status"] == "RETURNED"
                assert agent_dec["reason"] == "請重新確認最新快照與負載"
                assert "actor" not in agent_dec
                assert "op_secret_reviewer_77" not in json.dumps(agent_dec, ensure_ascii=False)

                # Replaying v1 with same submission_id returns 200 RETURNED (does not resurrect)
                replay_v1 = submit_report(client, rep1)
                assert replay_v1["status_code"] == 200
                assert replay_v1["idempotent_replay"] is True
                assert replay_v1["review"]["status"] == "RETURNED"
                assert replay_v1["review"]["version"] == 1

            # 4. Simulator advances snapshot to v12 -> Agent recalculates with fresh submission_id & trial_id
            ctx_v12 = deepcopy(ctx_v11)
            ctx_v12["state_version"] = 12
            assert c.put(f"/api/v1/runs/{ctx_v12['run_id']}/context", headers=sim_hdr, json=ctx_v12).status_code == 200

            with agent_draft_session("qa_agent", secret, port=port) as client:
                rep2 = investigate_sources(
                    client.get, lambda _: deepcopy(ctx_v12), mock_trials,
                    run_id=ctx_v12["run_id"], incident_id=ctx_v12["incident_id"],
                    section="S2", trial_section="S2", required_kw=60, now=demo_inputs()["now"],
                )
                assert rep2["outcome"] == "REVIEW"
                assert rep2["draft"]["submission_id"] != rep1["draft"]["submission_id"]
                assert rep2["draft"]["plans"][0]["trial_id"] != rep1["draft"]["plans"][0]["trial_id"]

                sub2 = submit_report(client, rep2)
                assert sub2["status_code"] == 201
                assert sub2["review"]["version"] == 2
                assert sub2["review"]["status"] == "PENDING_REVIEW"

                # Replay v2 -> 200 idempotent
                replay_v2 = submit_report(client, rep2)
                assert replay_v2["status_code"] == 200
                assert replay_v2["review"]["draft_id"] == sub2["review"]["draft_id"]

                # History shows v2 PENDING_REVIEW and v1 RETURNED
                hist = client.get(f"/api/v1/runs/{ctx_v12['run_id']}/incidents/{ctx_v12['incident_id']}/drafts")
                assert hist["total"] == 2
                assert [(x["version"], x["status"]) for x in hist["items"]] == [
                    (2, "PENDING_REVIEW"),
                    (1, "RETURNED"),
                ]
    finally:
        _logout(port, vw_hdr)
        _logout(port, op_hdr)
        _logout(port, sim_hdr)

    assert _draft_count(db) == 2
    assert _session_count(db) == 0


def test_qa_a09_snapshot_drift_and_cross_incident_and_rbac_blocked(a09_env):
    """After return: snapshot drift -> MANUAL no submit; cross-incident & agent decision -> rejected."""
    port, secret, db, _ = a09_env
    reg, ctx, events = _make_s2_case("QA-A09-02", "INC-A09-2", flood=False)
    _seed_run(db, reg, events)

    sim_hdr = _login(port, "qa_simulator", secret)
    op_hdr = _login(port, "op_secret_reviewer_77", secret)
    agent_hdr = _login(port, "qa_agent", secret)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as c:
            assert c.put(f"/api/v1/runs/{ctx['run_id']}/context", headers=sim_hdr, json=ctx).status_code == 200

            with agent_draft_session("qa_agent", secret, port=port) as client:
                rep1 = investigate_sources(
                    client.get, lambda _: deepcopy(ctx), mock_trials,
                    run_id=ctx["run_id"], incident_id=ctx["incident_id"],
                    section="S2", trial_section="S2", required_kw=60, now=demo_inputs()["now"],
                )
                d1_id = submit_report(client, rep1)["review"]["draft_id"]

            # Agent MUST NOT be able to approve or return (403 FORBIDDEN)
            for decision, plan_id, reason in (
                ("APPROVE", "P1", None),
                ("RETURN", None, "越權退回"),
            ):
                resp = c.post(
                    f"/api/v1/drafts/{d1_id}/decisions",
                    headers=agent_hdr,
                    json={"version": 1, "decision": decision, "plan_id": plan_id, "reason": reason},
                )
                assert resp.status_code == 403

            # Operator returns v1
            assert c.post(
                f"/api/v1/drafts/{d1_id}/decisions",
                headers=op_hdr,
                json={"version": 1, "decision": "RETURN", "plan_id": None, "reason": "重算"},
            ).status_code == 201

            # Operator trying to decide on already-RETURNED v1 again -> 409 ALREADY_DECIDED
            again = c.post(
                f"/api/v1/drafts/{d1_id}/decisions",
                headers=op_hdr,
                json={"version": 1, "decision": "APPROVE", "plan_id": "P1", "reason": None},
            )
            assert again.status_code == 409
            assert again.json()["code"] == "ALREADY_DECIDED"

            # 1. Snapshot drift during recalculation -> MANUAL -> submit_report does NOT post
            sim_reads = {"n": 0}

            def drifting_sim(_):
                sim_reads["n"] += 1
                snap = deepcopy(ctx)
                if sim_reads["n"] == 2:
                    snap["state_version"] += 1
                return snap

            with agent_draft_session("qa_agent", secret, port=port) as client:
                drifted = investigate_sources(
                    client.get, drifting_sim, mock_trials,
                    run_id=ctx["run_id"], incident_id=ctx["incident_id"],
                    section="S2", trial_section="S2", required_kw=60, now=demo_inputs()["now"],
                )
                assert drifted["outcome"] == "MANUAL"
                assert drifted["draft"] is None
                res = submit_report(client, drifted)
                assert res["submitted"] is False

                # 2. Cross-incident submission attempt (body incident_id changed) -> 422
                wrong_inc = deepcopy(rep1["draft"])
                wrong_inc["incident_id"] = "INC-WRONG"
                wrong_inc["submission_id"] = "SUB-WRONG-INC"
                with pytest.raises(BackendError) as err_inc:
                    client.submit_draft(wrong_inc)
                assert err_inc.value.status_code == 422
    finally:
        _logout(port, agent_hdr)
        _logout(port, op_hdr)
        _logout(port, sim_hdr)

    assert _draft_count(db) == 1
    assert _session_count(db) == 0


def test_qa_a09_resubmit_timeout_does_not_retry_blindly():
    """Timeout during v2 resubmission sends strictly 1 POST and raises controlled BackendError."""
    calls = []
    stub = FastAPI()

    @stub.post("/api/v1/auth/login")
    def login(body: dict):
        return {"access_token": "tok_a09", "token_type": "bearer", "role": "agent", "expires_in": 3600}

    @stub.get("/api/v1/auth/me")
    def me():
        return {"username": "qa_agent", "role": "agent", "expires_at": 9999999999}

    @stub.post("/api/v1/auth/logout", status_code=204)
    def logout():
        return None

    @stub.post("/api/v1/runs/{run_id}/incidents/{incident_id}/drafts")
    def slow_submit(run_id: str, incident_id: str, body: dict):
        calls.append((run_id, incident_id, body["submission_id"]))
        time.sleep(0.25)
        return dict(body, draft_id="D-SLOW", version=2, status="PENDING_REVIEW")

    srv, thr, sock, port = _start_server(stub)
    try:
        from agent.main import draft as build_draft
        ctx, events = mock_case(False)
        ctx["state_version"] = 12
        body = build_draft("S2", ctx, events)
        with agent_draft_session("qa_agent", "qa-secret", port=port, timeout=0.08) as client:
            with pytest.raises(BackendError, match="逾時"):
                client.submit_draft(body)
        assert len(calls) == 1
    finally:
        _stop_server(srv, thr, sock)


# ---------------------------------------------------------------------------
# Direct independent QA for agent/recalc.py (A09)
# ---------------------------------------------------------------------------

def test_qa_a09_recalculate_returned_draft_end_to_end_and_guards(a09_env):
    """Test recalc.recalculate_returned_draft: de-id, fresh v2, unchanged/regressed/old/wrong-incident/non-RETURNED."""
    port, secret, db, _ = a09_env
    reg, ctx_v11, events = _make_s2_case("QA-A09-RECALC", "INC-A09-R", flood=False)
    _seed_run(db, reg, events)

    sim_hdr = _login(port, "qa_simulator", secret)
    op_hdr = _login(port, "op_secret_reviewer_77", secret)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as c:
            assert c.put(f"/api/v1/runs/{ctx_v11['run_id']}/context", headers=sim_hdr, json=ctx_v11).status_code == 200

            with agent_draft_session("qa_agent", secret, port=port) as client:
                rep1 = investigate_sources(
                    client.get, lambda _: deepcopy(ctx_v11), mock_trials,
                    run_id=ctx_v11["run_id"], incident_id=ctx_v11["incident_id"],
                    section="S2", trial_section="S2", required_kw=60, now=demo_inputs()["now"],
                )
                d1_id = submit_report(client, rep1)["review"]["draft_id"]

                # 1. Non-RETURNED (PENDING_REVIEW) draft must be rejected before recalculation
                with pytest.raises(BackendError, match="RETURNED"):
                    read_returned_draft(client, run_id=ctx_v11["run_id"], incident_id=ctx_v11["incident_id"], draft_id=d1_id)

            # Operator returns v1
            assert c.post(
                f"/api/v1/drafts/{d1_id}/decisions",
                headers=op_hdr,
                json={"version": 1, "decision": "RETURN", "plan_id": None, "reason": "請以新版快照重算"},
            ).status_code == 201

            with agent_draft_session("qa_agent", secret, port=port) as client:
                # 2. Wrong incident_id rejected
                with pytest.raises(BackendError, match="不屬於"):
                    read_returned_draft(client, run_id=ctx_v11["run_id"], incident_id="INC-OTHER", draft_id=d1_id)

                # 3. Unchanged snapshot/trial -> same submission_id -> MANUAL, NOT submitted!
                unchanged = recalculate_returned_draft(
                    client, lambda _: deepcopy(ctx_v11), mock_trials,
                    run_id=ctx_v11["run_id"], incident_id=ctx_v11["incident_id"], draft_id=d1_id,
                    section="S2", trial_section="S2", required_kw=60, now=demo_inputs()["now"],
                )
                assert unchanged["submitted"] is False
                assert unchanged["outcome"] == "MANUAL"
                assert unchanged["review"] is None
                assert unchanged["return_reason"] == "請以新版快照重算"
                assert "actor" not in unchanged["decision"]

                # 4. Regressed state_version (v10 < v11) -> MANUAL, NOT submitted!
                ctx_v10 = deepcopy(ctx_v11)
                ctx_v10["state_version"] = 10
                regressed = recalculate_returned_draft(
                    client, lambda _: deepcopy(ctx_v10), mock_trials,
                    run_id=ctx_v11["run_id"], incident_id=ctx_v11["incident_id"], draft_id=d1_id,
                    section="S2", trial_section="S2", required_kw=60, now=demo_inputs()["now"],
                )
                assert regressed["submitted"] is False
                assert regressed["outcome"] == "MANUAL"
                assert regressed["review"] is None

            # 5. Advance snapshot to v12 -> recalculate_returned_draft produces v2 PENDING_REVIEW
            ctx_v12 = deepcopy(ctx_v11)
            ctx_v12["state_version"] = 12
            assert c.put(f"/api/v1/runs/{ctx_v12['run_id']}/context", headers=sim_hdr, json=ctx_v12).status_code == 200

            with agent_draft_session("qa_agent", secret, port=port) as client:
                res_v2 = recalculate_returned_draft(
                    client, lambda _: deepcopy(ctx_v12), mock_trials,
                    run_id=ctx_v12["run_id"], incident_id=ctx_v12["incident_id"], draft_id=d1_id,
                    section="S2", trial_section="S2", required_kw=60, now=demo_inputs()["now"],
                )
                assert res_v2["submitted"] is True
                assert res_v2["created"] is True
                assert res_v2["status_code"] == 201
                assert res_v2["review"]["version"] == 2
                assert res_v2["review"]["status"] == "PENDING_REVIEW"
                assert res_v2["review"]["draft_id"] != d1_id
                assert res_v2["review"]["submission_id"] != rep1["draft"]["submission_id"]
                assert "actor" not in res_v2["decision"]

                # 6. Older RETURNED v1 is no longer latest -> MUST be rejected!
                with pytest.raises(BackendError, match="非最新"):
                    read_returned_draft(client, run_id=ctx_v12["run_id"], incident_id=ctx_v12["incident_id"], draft_id=d1_id)
    finally:
        _logout(port, op_hdr)
        _logout(port, sim_hdr)

    assert _draft_count(db) == 2
    assert _session_count(db) == 0


def test_qa_a09_read_returned_draft_rejects_leaked_actor_and_non_return_decision():
    """If a faulty backend leaks `actor` or non-RETURN decision to agent, recalc must reject."""
    from agent.main import draft as build_draft
    d = build_draft("S2", *mock_case(False))
    review = dict(d, draft_id="D-RET-1", version=1, status="RETURNED")

    for bad_decision in (
        dict(decision_id="DEC-1", draft_id="D-RET-1", version=1, decision="RETURN",
             plan_id=None, reason="重算", decided_at="2027-01-04T02:31:00Z",
             status="RETURNED", actor="leaked_operator"),
        dict(decision_id="DEC-2", draft_id="D-RET-1", version=1, decision="APPROVE",
             plan_id="P1", reason="核准", decided_at="2027-01-04T02:31:00Z", status="STANDBY"),
        dict(decision_id="DEC-3", draft_id="D-RET-1", version=2, decision="RETURN",
             plan_id=None, reason="版本錯", decided_at="2027-01-04T02:31:00Z", status="RETURNED"),
        dict(decision_id="DEC-4", draft_id="D-RET-1", version=1, decision="RETURN",
             plan_id=None, reason="   ", decided_at="2027-01-04T02:31:00Z", status="RETURNED"),
        dict(decision_id="DEC-5", draft_id="D-RET-1", version=1, decision="RETURN",
             plan_id=None, reason="無時區", decided_at="2027-01-04T02:31:00", status="RETURNED"),
    ):
        class StubClient:
            def get(self, path, **params):
                if path == "/api/v1/drafts/D-RET-1":
                    return deepcopy(review)
                if path.endswith("/drafts"):
                    return {"items": [deepcopy(review)], "total": 1}
                if path == "/api/v1/drafts/D-RET-1/decision":
                    return deepcopy(bad_decision)
                raise AssertionError(f"unexpected path: {path}")

        with pytest.raises(BackendError):
            read_returned_draft(
                StubClient(), run_id=d["run_id"], incident_id=d["incident_id"], draft_id="D-RET-1"
            )


@pytest.mark.parametrize("interruption", [
    "concurrent_v2_pending_review",
    "recheck_timeout",
    "recheck_decision_changed",
])
def test_qa_a09_presubmit_recheck_blocks_submit_on_concurrent_change_or_error(interruption):
    """Verify recalc.py re-verifies latest RETURNED draft right before POST; zero submit on drift/error."""
    from agent.main import draft as build_draft
    data = demo_inputs(False)
    iid = data["incident_id"]
    ctx11 = deepcopy(data["context"])
    d1 = build_draft("S2", ctx11, data["incident"]["items"])
    rev1 = dict(d1, draft_id="D-V1", version=1, status="RETURNED")

    ctx12 = deepcopy(ctx11)
    ctx12["state_version"] = 12
    d2 = build_draft("S2", ctx12, data["incident"]["items"])
    rev2 = dict(d2, draft_id="D-V2", version=2, status="PENDING_REVIEW")

    state = {
        "history": [rev1],
        "decision_reason": "請重算",
        "fail_recheck": False,
        "submit_calls": 0,
    }

    class SpyClient:
        def get(self, path, **params):
            if path == "/api/v1/drafts/D-V1":
                if state["fail_recheck"]:
                    raise BackendError("後端請求逾時")
                return deepcopy(rev1)
            if path.endswith("/drafts"):
                return {"items": deepcopy(state["history"]), "total": len(state["history"])}
            if path == "/api/v1/drafts/D-V1/decision":
                return dict(
                    decision_id="DEC-1",
                    draft_id="D-V1",
                    version=1,
                    decision="RETURN",
                    plan_id=None,
                    reason=state["decision_reason"],
                    decided_at="2027-01-04T02:31:00Z",
                    status="RETURNED",
                )
            base = "/api/v1/runs/" + data["run_id"]
            mapping = {
                base + "/devices": data["devices"],
                f"{base}/incidents/{iid}/events": data["incident"],
                base + "/device-status": data["statuses"],
                base + "/connectivity-summary": data["connectivity"],
                "/api/v1/events": data["history"],
            }
            return deepcopy(mapping[path])

        def submit_draft(self, body):
            state["submit_calls"] += 1
            pytest.fail("submit_draft must NOT be called when pre-submit recheck detects change or error")

    def trial_with_interruption(req):
        if interruption == "concurrent_v2_pending_review":
            state["history"].insert(0, rev2)
        elif interruption == "recheck_timeout":
            state["fail_recheck"] = True
        elif interruption == "recheck_decision_changed":
            state["decision_reason"] = "決定已異動"
        return mock_trials(req, sw03="CLOSED")

    res = recalculate_returned_draft(
        SpyClient(), lambda _: deepcopy(ctx12), trial_with_interruption,
        run_id=data["run_id"], incident_id=iid, draft_id="D-V1",
        section="S2", trial_section="S2", required_kw=60, now=data["now"],
    )
    assert res["submitted"] is False
    assert res["outcome"] == "MANUAL"
    assert res["review"] is None
    assert state["submit_calls"] == 0
