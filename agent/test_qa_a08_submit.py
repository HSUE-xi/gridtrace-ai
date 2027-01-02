"""Independent QA contract tests for A08 (draft submission, idempotency, expiry, MANUAL guard, no blind retry).

Covers CONTRACT.md & PHASE3/4.md against real local Phase 3/4 FastAPI backend
(temporary SQLite, 127.0.0.1 random port) and a local timeout/fault HTTP stub.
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
from agent.backend import BackendError
from agent.main import demo_inputs, draft as build_draft, example, investigate_sources, mock_case, mock_trials
from agent.submission import (
    agent_draft_session,
    submit_report,
    validate_review,
    validate_submission,
)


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


def _sim_headers(port, username, password):
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as c:
        res = c.post("/api/v1/auth/login", json={"username": username, "password": password})
        assert res.status_code == 200
        return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _logout_token(port, headers):
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as c:
        res = c.post("/api/v1/auth/logout", headers=headers)
        assert res.status_code == 204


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
def phase3_env():
    """Fresh temporary SQLite + loopback Phase 3/4 backend per test."""
    now = [datetime.fromisoformat(demo_inputs()["now"]).timestamp()]
    secret = secrets.token_urlsafe(32)
    with TemporaryDirectory() as folder:
        db = Store(f"sqlite:///{folder}/qa_a08.db", lambda: now[0])
        srv, thr, sock, port = _start_server(make_app(db, mqtt_enabled=False))
        try:
            with db.tx() as c:
                for role in ("agent", "simulator", "operator", "viewer", "admin"):
                    create_account(c, f"qa_{role}", role, secret)
            yield port, secret, db, now
        finally:
            _stop_server(srv, thr, sock)


def _draft_count(db):
    with db.tx() as c:
        return c.scalar(select(func.count()).select_from(drafts))


def _session_count(db):
    with db.tx() as c:
        return c.scalar(select(func.count()).select_from(sessions))


# ---------------------------------------------------------------------------
# 1. Submit (201 REVIEW & NO_FEASIBLE_PLAN), idempotent replay (200), conflict (409)
# ---------------------------------------------------------------------------

def test_qa_a08_submit_review_replay_200_and_conflict_409(phase3_env):
    port, secret, db, _ = phase3_env
    reg, ctx, events = _make_s2_case("QA-A08-DRY", "INC-A08-1", flood=False)
    _seed_run(db, reg, events)

    # Simulator syncs context snapshot first per PHASE3.md
    sim_hdr = _sim_headers(port, "qa_simulator", secret)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as c:
            put = c.put(f"/api/v1/runs/{ctx['run_id']}/context", headers=sim_hdr, json=ctx)
            assert put.status_code == 200
    finally:
        _logout_token(port, sim_hdr)

    with agent_draft_session("qa_agent", secret, port=port) as client:
        report = investigate_sources(
            client.get, lambda path: deepcopy(ctx), mock_trials,
            run_id=ctx["run_id"], incident_id=ctx["incident_id"],
            section="S2", trial_section="S2", required_kw=60, now=demo_inputs()["now"],
        )
        assert report["outcome"] == "REVIEW"

        # 1st submit -> 201 PENDING_REVIEW
        first = submit_report(client, report)
        assert first["submitted"] is True
        assert first["created"] is True
        assert first["idempotent_replay"] is False
        assert first["status_code"] == 201
        assert first["review"]["status"] == "PENDING_REVIEW"
        assert first["review"]["version"] == 1
        draft_id = first["review"]["draft_id"]

        # Exact same submission_id + identical payload -> 200 idempotent replay
        replay = submit_report(client, report)
        assert replay["submitted"] is True
        assert replay["created"] is False
        assert replay["idempotent_replay"] is True
        assert replay["status_code"] == 200
        assert replay["review"]["draft_id"] == draft_id
        assert replay["review"]["version"] == 1

        # Same submission_id + altered content -> 409 SUBMISSION_CONFLICT
        tampered = deepcopy(report)
        tampered["draft"]["plans"][0]["reason"] = "竄改理由"
        with pytest.raises(BackendError) as err:
            submit_report(client, tampered)
        assert err.value.status_code == 409

    assert _draft_count(db) == 1
    assert _session_count(db) == 0


def test_qa_a08_submit_flood_no_feasible_plan_201(phase3_env):
    port, secret, db, _ = phase3_env
    reg, ctx, events = _make_s2_case("QA-A08-FLOOD", "INC-A08-2", flood=True)
    _seed_run(db, reg, events)

    sim_hdr = _sim_headers(port, "qa_simulator", secret)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as c:
            assert c.put(f"/api/v1/runs/{ctx['run_id']}/context", headers=sim_hdr, json=ctx).status_code == 200
    finally:
        _logout_token(port, sim_hdr)

    with agent_draft_session("qa_agent", secret, port=port) as client:
        report = investigate_sources(
            client.get, lambda path: deepcopy(ctx), mock_trials,
            run_id=ctx["run_id"], incident_id=ctx["incident_id"],
            section="S2", trial_section="S2", required_kw=60, now=demo_inputs()["now"],
        )
        assert report["outcome"] == "NO_FEASIBLE_PLAN"
        res = submit_report(client, report)
        assert res["submitted"] is True
        assert res["created"] is True
        assert res["status_code"] == 201
        assert res["review"]["status"] == "NO_FEASIBLE_PLAN"
        assert res["review"]["recommended_id"] is None

    assert _draft_count(db) == 1
    assert _session_count(db) == 0


# ---------------------------------------------------------------------------
# 2. Expired / stale / offline / inactive run rejections (409)
# ---------------------------------------------------------------------------

def test_qa_a08_stale_snapshot_and_retired_trial_rejected_409(phase3_env):
    port, secret, db, _ = phase3_env
    reg, ctx, events = _make_s2_case("QA-A08-EXPIRE", "INC-A08-3", flood=False)
    _seed_run(db, reg, events)

    # Sync v11 and submit v11 draft
    sim_hdr = _sim_headers(port, "qa_simulator", secret)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as c:
            assert c.put(f"/api/v1/runs/{ctx['run_id']}/context", headers=sim_hdr, json=ctx).status_code == 200
            with agent_draft_session("qa_agent", secret, port=port) as client:
                draft_v11 = build_draft("S2", ctx, events)
                r1 = client.submit_draft(draft_v11)
                assert r1["status_code"] == 201
                old_draft_id = r1["review"]["draft_id"]

            # Advance simulator snapshot to v12 -> expires v11 draft
            ctx_v12 = deepcopy(ctx)
            ctx_v12["state_version"] = 12
            put12 = c.put(f"/api/v1/runs/{ctx['run_id']}/context", headers=sim_hdr, json=ctx_v12)
            assert put12.status_code == 200
            assert put12.json()["expired"] == 1

            with agent_draft_session("qa_agent", secret, port=port) as client:
                # Confirm old draft is now EXPIRED
                assert client.get(f"/api/v1/drafts/{old_draft_id}")["status"] == "EXPIRED"

                # Submitting a new draft with stale state_version=11 -> 409 STALE_DRAFT
                stale_new = deepcopy(draft_v11)
                stale_new["submission_id"] = "SUB-STALE-V11"
                with pytest.raises(BackendError) as err1:
                    client.submit_draft(stale_new)
                assert err1.value.status_code == 409

                # Reusing retired trial_id from EXPIRED draft at v12 -> 409 RETRIAL_REQUIRED
                reused_trial = deepcopy(draft_v11)
                reused_trial["state_version"] = 12
                reused_trial["submission_id"] = "SUB-REUSED-TRIAL"
                with pytest.raises(BackendError) as err2:
                    client.submit_draft(reused_trial)
                assert err2.value.status_code == 409
    finally:
        _logout_token(port, sim_hdr)

    assert _draft_count(db) == 1
    assert _session_count(db) == 0


def test_qa_a08_offline_meter_and_ended_run_rejected_409(phase3_env):
    port, secret, db, now = phase3_env
    reg, ctx, events = _make_s2_case("QA-A08-OFFLINE", "INC-A08-4", flood=False)
    _seed_run(db, reg, events)
    draft_body = build_draft("S2", ctx, events)

    # 1. Advance server clock so MT-01 becomes OFFLINE -> 409 STALE_DRAFT
    now[0] += 20
    with agent_draft_session("qa_agent", secret, port=port) as client:
        with pytest.raises(BackendError) as err_off:
            client.submit_draft(draft_body)
        assert err_off.value.status_code == 409
    assert _draft_count(db) == 0

    # 2. Restore clock, pause run -> 409 INACTIVE_RUN
    now[0] -= 20
    sim_hdr = _sim_headers(port, "qa_simulator", secret)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as c:
            assert c.post(f"/api/v1/runs/{ctx['run_id']}/pause", headers=sim_hdr).status_code == 200
    finally:
        _logout_token(port, sim_hdr)

    with agent_draft_session("qa_agent", secret, port=port) as client:
        with pytest.raises(BackendError) as err_paused:
            client.submit_draft(draft_body)
        assert err_paused.value.status_code == 409

    assert _draft_count(db) == 0
    assert _session_count(db) == 0


# ---------------------------------------------------------------------------
# 3. MANUAL never submits & contradictory report guardrails
# ---------------------------------------------------------------------------

def test_qa_a08_manual_never_posts_and_zero_drafts_in_db(phase3_env):
    port, secret, db, _ = phase3_env
    # Standard RAIN-002 (no SW-04) -> investigate_sources returns MANUAL
    _seed_run(db, example("register"), [example("event"), example("water")])

    with agent_draft_session("qa_agent", secret, port=port) as client:
        report = investigate_sources(
            client.get, lambda path: example("agent-context"), mock_trials,
            run_id="RAIN-002", incident_id="INC-02",
            section="S2", trial_section="S2", required_kw=60, now=demo_inputs()["now"],
        )
        assert report["outcome"] == "MANUAL"
        assert report["draft"] is None

        res = submit_report(client, report)
        assert res["submitted"] is False
        assert res["outcome"] == "MANUAL"
        assert res["status_code"] is None
        assert res["review"] is None

    assert _draft_count(db) == 0
    assert _session_count(db) == 0


def test_qa_a08_contradictory_reports_blocked_before_post():
    class FailClient:
        def submit_draft(self, body):
            pytest.fail("submit_draft must never be called on invalid/MANUAL reports")

    client = FailClient()
    valid_draft = build_draft("S2", *mock_case(False))
    flood_draft = build_draft("S2", *mock_case(True))

    # Pure MANUAL returns submitted=False without touching client
    res = submit_report(client, {"outcome": "MANUAL", "draft": None, "summary": "轉人工"})
    assert res["submitted"] is False

    # Contradictory combinations must raise BackendError before calling submit_draft
    for bad_report in (
        "not-a-dict",
        {},
        {"outcome": "MANUAL", "draft": valid_draft},
        {"outcome": "REVIEW", "draft": None},
        {"outcome": "REVIEW", "draft": flood_draft},
        {"outcome": "NO_FEASIBLE_PLAN", "draft": valid_draft},
        {"outcome": "UNKNOWN_STATE", "draft": valid_draft},
    ):
        with pytest.raises(BackendError):
            submit_report(client, bad_report)


# ---------------------------------------------------------------------------
# 4. Timeout & 503 never retry blindly + RBAC & response validation
# ---------------------------------------------------------------------------

def test_qa_a08_timeout_and_503_never_retry_blindly_and_no_leak():
    state = {"mode": "timeout", "post_calls": 0}
    stub = FastAPI()

    @stub.post("/api/v1/auth/login")
    def login(body: dict):
        return {"access_token": "qa_tok_123", "token_type": "bearer", "role": "agent", "expires_in": 3600}

    @stub.get("/api/v1/auth/me")
    def me():
        return {"username": "qa_agent", "role": "agent", "expires_at": 9999999999}

    @stub.post("/api/v1/auth/logout", status_code=204)
    def logout():
        return None

    @stub.post("/api/v1/runs/{run_id}/incidents/{incident_id}/drafts")
    def post_draft(run_id: str, incident_id: str, body: dict):
        state["post_calls"] += 1
        if state["mode"] == "timeout":
            time.sleep(0.25)
            return dict(body, draft_id="D-LATE", version=1, status="PENDING_REVIEW")
        if state["mode"] == "503":
            raise HTTPException(503, "QA-SECRET-DB-DOWN")
        if state["mode"] == "tampered_review":
            tampered = dict(body, draft_id="D-BAD", version=1, status="STANDBY")
            return tampered
        return dict(body, draft_id="D-OK", version=1, status="PENDING_REVIEW")

    srv, thr, sock, port = _start_server(stub)
    try:
        body = build_draft("S2", *mock_case(False))

        # 1. Timeout -> BackendError, EXACTLY 1 POST attempt (no blind retry)
        state["mode"] = "timeout"
        state["post_calls"] = 0
        with agent_draft_session("qa_agent", "qa-secret-pw", port=port, timeout=0.08) as client:
            with pytest.raises(BackendError, match="逾時"):
                client.submit_draft(body)
        assert state["post_calls"] == 1

        # 2. HTTP 503 -> BackendError(status_code=503), EXACTLY 1 POST, no secret leak
        state["mode"] = "503"
        state["post_calls"] = 0
        with agent_draft_session("qa_agent", "qa-secret-pw", port=port, timeout=0.5) as client:
            with pytest.raises(BackendError) as err503:
                client.submit_draft(body)
            assert err503.value.status_code == 503
            assert "QA-SECRET-DB-DOWN" not in str(err503.value)
        assert state["post_calls"] == 1
    finally:
        _stop_server(srv, thr, sock)


@pytest.mark.parametrize("role", ["viewer", "operator", "admin", "simulator"])
def test_qa_a08_draft_session_rejects_non_agent_roles(phase3_env, role):
    port, secret, db, _ = phase3_env
    with pytest.raises(BackendError, match="Agent"):
        with agent_draft_session(f"qa_{role}", secret, port=port):
            pytest.fail(f"non-agent {role} must not open draft session")
    assert _session_count(db) == 0


def test_qa_a08_validate_submission_and_review_guardrails():
    valid = build_draft("S2", *mock_case(False))
    validate_submission(valid)

    bad_schema = dict(valid, schema_version="2.0")
    with pytest.raises(BackendError):
        validate_submission(bad_schema)

    bad_rec = dict(valid, recommended_id="P2")  # P2 has passed=False
    with pytest.raises(BackendError):
        validate_submission(bad_rec)

    bad_review_status = dict(valid, draft_id="D-1", version=1, status="STANDBY")
    with pytest.raises(BackendError):
        validate_review(bad_review_status, valid, status_code=201)

    bad_review_payload = dict(valid, draft_id="D-1", version=1, status="PENDING_REVIEW", state_version=99)
    with pytest.raises(BackendError):
        validate_review(bad_review_payload, valid, status_code=201)


@pytest.mark.parametrize("status", ["PENDING_REVIEW", "SUPERSEDED", "EXPIRED", "STANDBY", "RETURNED"])
def test_qa_a08_review_200_accepts_legal_history_for_recommended_and_rejects_for_no_rec(status):
    """Per phase3.py/phase4.py: recommended draft can replay into 5 lifecycle states; None-rec cannot."""
    rec_draft = build_draft("S2", *mock_case(False))
    flood_draft = build_draft("S2", *mock_case(True))

    # Recommended draft on 200 replay: all 5 lifecycle states are legal
    ok = dict(rec_draft, draft_id="D-HIST", version=1, status=status)
    assert validate_review(ok, rec_draft, status_code=200) == ok

    # No-recommended draft on 200 or 201: all 5 lifecycle states are contradictory -> BackendError
    for code in (200, 201):
        bad_flood = dict(flood_draft, draft_id="D-BAD", version=1, status=status)
        with pytest.raises(BackendError) as err:
            validate_review(bad_flood, flood_draft, status_code=code)
        assert err.value.status_code == code


def test_qa_a08_review_contradiction_200_and_201_both_directions():
    """Verify exact control-center repro cases and reverse contradictions."""
    rec_draft = build_draft("S2", *mock_case(False))
    flood_draft = build_draft("S2", *mock_case(True))

    # 1. Recommended P1 + NO_FEASIBLE_PLAN rejected on BOTH 200 and 201
    for code in (200, 201):
        bad = dict(rec_draft, draft_id="D1", version=1, status="NO_FEASIBLE_PLAN")
        with pytest.raises(BackendError) as err:
            validate_review(bad, rec_draft, status_code=code)
        assert err.value.status_code == code

    # 2. Recommended P1 on 201 only allows PENDING_REVIEW
    for status in ("SUPERSEDED", "EXPIRED", "STANDBY", "RETURNED"):
        bad = dict(rec_draft, draft_id="D1", version=1, status=status)
        with pytest.raises(BackendError) as err:
            validate_review(bad, rec_draft, status_code=201)
        assert err.value.status_code == 201

    # 3. Flood (recommended_id=None) + NO_FEASIBLE_PLAN accepted on BOTH 200 and 201
    for code in (200, 201):
        ok = dict(flood_draft, draft_id="D2", version=1, status="NO_FEASIBLE_PLAN")
        assert validate_review(ok, flood_draft, status_code=code) == ok

    # 4. Unsupported status_code rejected
    with pytest.raises(BackendError) as err_code:
        validate_review(dict(rec_draft, draft_id="D1", version=1, status="PENDING_REVIEW"), rec_draft, status_code=202)
    assert err_code.value.status_code == 202


@pytest.mark.parametrize("bad_status", [[], {}, None, 123, True, "UNKNOWN_STATUS", ""])
@pytest.mark.parametrize("code", [200, 201])
def test_qa_a08_review_non_string_and_unhashable_status_raises_backend_error_not_typeerror(bad_status, code):
    rec_draft = build_draft("S2", *mock_case(False))
    bad = dict(rec_draft, draft_id="D1", version=1, status=bad_status)
    with pytest.raises(BackendError) as err:
        validate_review(bad, rec_draft, status_code=code)
    assert err.value.status_code == code


@pytest.mark.parametrize("mode,use_flood,http_code", [
    ("rec_200_no_feasible", False, 200),
    ("unhashable_list_201", False, 201),
    ("unhashable_dict_200", False, 200),
    ("flood_200_pending", True, 200),
    ("flood_201_standby", True, 201),
])
def test_qa_a08_illegal_receipt_over_http_fails_controlled_without_retry(monkeypatch, mode, use_flood, http_code):
    """Illegal receipts over HTTP raise BackendError (never TypeError, never false success, 1 POST only)."""
    calls = []
    body = build_draft("S2", *mock_case(use_flood))

    def respond(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/auth/login"):
            return httpx.Response(200, json={"role": "agent", "token_type": "bearer", "access_token": "tok_qa_1"})
        if request.url.path.endswith("/auth/me"):
            return httpx.Response(200, json={"username": "qa_agent", "role": "agent"})
        if request.url.path.endswith("/auth/logout"):
            return httpx.Response(204)
        status_map = {
            "rec_200_no_feasible": "NO_FEASIBLE_PLAN",
            "unhashable_list_201": [],
            "unhashable_dict_200": {"bad": 1},
            "flood_200_pending": "PENDING_REVIEW",
            "flood_201_standby": "STANDBY",
        }
        receipt = dict(body, draft_id="D-BAD-1", version=1, status=status_map[mode])
        return httpx.Response(http_code, json=receipt)

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw),
    )

    with agent_draft_session("qa_agent", "qa-pw") as client:
        with pytest.raises(BackendError) as err:
            client.submit_draft(body)
        assert err.value.status_code == http_code

    post_calls = [c for c in calls if c[0] == "POST" and c[1].endswith("/drafts")]
    assert len(post_calls) == 1
