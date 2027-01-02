"""A08 & A11: local draft submission, idempotency, conflict/expiry 409, and MANUAL guard.

Uses isolated local FastAPI backend + temporary SQLite + local loopback simulator
HTTP stub on 127.0.0.1 random ports. Never uses preview DB; never approves or executes.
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
from agent.main import demo_inputs, example, investigate_sources, mock_case, mock_trials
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


def _sync_context(be_port, sim_secret, ctx):
    """Test helper: simulator role syncs context to backend via PUT /runs/{run_id}/context."""
    with httpx.Client(base_url=f"http://127.0.0.1:{be_port}", timeout=5.0, trust_env=False) as c:
        login = c.post("/api/v1/auth/login", json={"username": "simulator", "password": sim_secret})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        try:
            res = c.put(f"/api/v1/runs/{ctx['run_id']}/context", headers=headers, json=ctx)
            assert res.status_code == 200, res.text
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
    sim_state = {"contexts": {}}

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
        return mock_trials(req, sw03=sw03)

    with TemporaryDirectory() as folder:
        db = Store(f"sqlite:///{folder}/a08.db", lambda: now_ts)
        be_srv, be_thr, be_sock, be_port = _start_server(make_app(db, mqtt_enabled=False))
        sim_srv, sim_thr, sim_sock, sim_port = _start_server(sim_app)
        try:
            with db.tx() as c:
                for role in ("agent", "viewer", "operator", "simulator"):
                    create_account(c, role, role, secret)

            # Seed S2 DRY
            dry_ctx, dry_events = mock_case(False)
            dry_reg = dict(example("register"), run_id=dry_ctx["run_id"],
                           devices=demo_inputs(False)["devices"]["items"])
            _seed_run(db, dry_reg, dry_events)
            sim_state["contexts"][dry_ctx["run_id"]] = deepcopy(dry_ctx)
            _sync_context(be_port, secret, dry_ctx)

            # Seed S2 FLOOD
            flood_ctx, flood_events = mock_case(True)
            flood_reg = dict(example("register"), run_id=flood_ctx["run_id"],
                             devices=demo_inputs(True)["devices"]["items"])
            _seed_run(db, flood_reg, flood_events)
            sim_state["contexts"][flood_ctx["run_id"]] = deepcopy(flood_ctx)
            _sync_context(be_port, secret, flood_ctx)

            # Seed RAIN-002 (5 devices, no SW-04)
            _seed_run(db, example("register"), [example("event"), example("water")])
            rain_ctx = example("agent-context")
            sim_state["contexts"]["RAIN-002"] = deepcopy(rain_ctx)
            _sync_context(be_port, secret, rain_ctx)

            yield be_port, sim_port, secret, db, sim_state
        finally:
            _stop_server(sim_srv, sim_thr, sim_sock)
            _stop_server(be_srv, be_thr, be_sock)


def test_a08_submit_201_idempotent_200_and_verify_persisted_records(env):
    be_port, sim_port, secret, db, _ = env
    data = demo_inputs(False)

    with agent_draft_session("agent", secret, port=be_port) as client, \
            simulator_session(port=sim_port) as sim:
        report = investigate_sources(
            client.get, sim.get, sim.trial,
            run_id=data["run_id"], incident_id=data["incident_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
        assert report["outcome"] == "REVIEW"

        # 1st submit -> 201 Created
        first = submit_report(client, report)
        assert first["submitted"] is True
        assert first["outcome"] == "REVIEW"
        assert first["created"] is True
        assert first["idempotent_replay"] is False
        assert first["status_code"] == 201
        review = first["review"]
        assert review["status"] == "PENDING_REVIEW"
        assert review["version"] == 1
        assert review["recommended_id"] == "P1"

        # 2nd identical submit -> 200 OK idempotent replay
        second = submit_report(client, report)
        assert second["submitted"] is True
        assert second["created"] is False
        assert second["idempotent_replay"] is True
        assert second["status_code"] == 200
        assert second["review"]["draft_id"] == review["draft_id"]
        assert second["review"]["version"] == 1

        # Verify persisted draft, history, and trials on backend
        fetched = client.get(f"/api/v1/drafts/{review['draft_id']}")
        assert fetched == review
        hist = client.get(f"/api/v1/runs/{data['run_id']}/incidents/{data['incident_id']}/drafts")
        assert hist["total"] == 1
        for plan in review["plans"]:
            trial = client.get(
                f"/api/v1/runs/{data['run_id']}/incidents/{data['incident_id']}/trials/{plan['trial_id']}"
            )
            assert trial["state_version"] == review["state_version"]
            assert trial["plan"] == plan

    _assert_no_sessions(db)


def test_a08_content_conflict_and_stale_snapshot_return_409(env):
    be_port, sim_port, secret, db, sim_state = env
    data = demo_inputs(False)

    with agent_draft_session("agent", secret, port=be_port) as client, \
            simulator_session(port=sim_port) as sim:
        report = investigate_sources(
            client.get, sim.get, sim.trial,
            run_id=data["run_id"], incident_id=data["incident_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
        first = submit_report(client, report)
        draft_id = first["review"]["draft_id"]

        # Same submission_id with modified content -> 409 SUBMISSION_CONFLICT
        mutated = deepcopy(report["draft"])
        mutated["plans"][0]["reason"] = "竄改理由測試衝突"
        with pytest.raises(BackendError, match="409") as exc:
            client.submit_draft(mutated)
        assert exc.value.status_code == 409

        # Advance snapshot context on backend (state_version 11 -> 12) => v1 EXPIRED
        newer_ctx = deepcopy(sim_state["contexts"][data["run_id"]])
        newer_ctx["state_version"] = 12
        _sync_context(be_port, secret, newer_ctx)

        expired_view = client.get(f"/api/v1/drafts/{draft_id}")
        assert expired_view["status"] == "EXPIRED"

        # Submitting a stale draft (state_version 11, new submission_id) -> 409
        stale = deepcopy(report["draft"])
        stale["submission_id"] = "SUB-STALE-V11"
        with pytest.raises(BackendError, match="409") as exc2:
            client.submit_draft(stale)
        assert exc2.value.status_code == 409

    _assert_no_sessions(db)


def test_a08_no_feasible_plan_submitted_while_manual_never_submitted(env):
    be_port, sim_port, secret, db, _ = env
    flood = demo_inputs(True)

    with agent_draft_session("agent", secret, port=be_port) as client, \
            simulator_session(port=sim_port) as sim:
        # 1. NO_FEASIBLE_PLAN (flood >= 0.80m) -> submitted with status NO_FEASIBLE_PLAN
        flood_report = investigate_sources(
            client.get, sim.get, sim.trial,
            run_id=flood["run_id"], incident_id=flood["incident_id"],
            section="S2", trial_section="S2", required_kw=60, now=flood["now"],
        )
        assert flood_report["outcome"] == "NO_FEASIBLE_PLAN"
        res = submit_report(client, flood_report)
        assert res["submitted"] is True
        assert res["status_code"] == 201
        assert res["review"]["status"] == "NO_FEASIBLE_PLAN"
        assert res["review"]["recommended_id"] is None

        # Replay -> 200
        replay = submit_report(client, flood_report)
        assert replay["status_code"] == 200
        assert replay["idempotent_replay"] is True

        # 2. MANUAL (RAIN-002 missing SW-04) -> NEVER submitted
        manual_report = investigate_sources(
            client.get, sim.get, sim.trial,
            run_id="RAIN-002", incident_id="INC-02",
            section="S2", trial_section="S2", required_kw=60, now=flood["now"],
        )
        assert manual_report["outcome"] == "MANUAL"
        assert manual_report["draft"] is None
        manual_res = submit_report(client, manual_report)
        assert manual_res["submitted"] is False
        assert manual_res["outcome"] == "MANUAL"
        assert manual_res["review"] is None

        # Confirm zero drafts created for RAIN-002/INC-02
        hist = client.get("/api/v1/runs/RAIN-002/incidents/INC-02/drafts")
        assert hist["total"] == 0

        # Inconsistent MANUAL-with-draft must raise BackendError
        with pytest.raises(BackendError, match="MANUAL"):
            submit_report(client, {"outcome": "MANUAL", "draft": flood_report["draft"]})

    _assert_no_sessions(db)


def test_a08_identity_and_readonly_a04_separation(env):
    be_port, _, secret, db, _ = env
    # Non-agent roles cannot open agent_draft_session
    for role in ("viewer", "operator", "simulator"):
        with pytest.raises(BackendError, match="Agent") as exc:
            with agent_draft_session(role, secret, port=be_port):
                pytest.fail("non-agent should not open draft session")
        assert secret not in str(exc.value)
        _assert_no_sessions(db)

    # Wrong password -> 401
    with pytest.raises(BackendError, match="401") as exc:
        with agent_draft_session("agent", "wrong-password", port=be_port):
            pytest.fail("bad password should fail")
    assert exc.value.status_code == 401
    assert "wrong-password" not in str(exc.value)
    _assert_no_sessions(db)

    # A04 agent_session remains strictly read-only callable
    with agent_session("agent", secret, port=be_port) as get:
        assert callable(get)
        assert not hasattr(get, "submit_draft")
    _assert_no_sessions(db)

    # DraftSubmitClient has no approve/execute methods
    with agent_draft_session("agent", secret, port=be_port) as client:
        assert not hasattr(client, "approve")
        assert not hasattr(client, "execute")
        assert not hasattr(client, "decide")
    _assert_no_sessions(db)


@pytest.mark.parametrize("fault", ["timeout", "connect_error", "503", "redirect", "invalid_json"])
def test_a11_ambiguous_submit_never_retries_blindly_or_leaks(monkeypatch, fault):
    calls = []
    draft_body = demo_inputs(False)
    from agent.main import draft as build_draft
    body = build_draft("S2", draft_body["context"], draft_body["incident"]["items"])

    def respond(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/auth/login"):
            return httpx.Response(200, json={
                "role": "agent", "token_type": "bearer", "access_token": "tok_test_123"
            })
        if request.url.path.endswith("/auth/me"):
            return httpx.Response(200, json={"username": "agent", "role": "agent"})
        if request.url.path.endswith("/auth/logout"):
            return httpx.Response(204)
        if fault == "timeout":
            raise httpx.ReadTimeout("private-timeout-detail")
        if fault == "connect_error":
            raise httpx.ConnectError("private-connect-detail")
        if fault == "503":
            return httpx.Response(503, json={"detail": "private-db-down"})
        if fault == "redirect":
            return httpx.Response(307, headers={"location": "/private"})
        return httpx.Response(201, content=b"private-corrupt-json")

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(respond), **kw),
    )

    with agent_draft_session("agent", "secret-pw") as client:
        with pytest.raises(BackendError) as exc:
            client.submit_draft(body)

    assert "private" not in str(exc.value)
    assert "secret-pw" not in str(exc.value)
    assert "tok_test_123" not in str(exc.value)
    post_drafts = [c for c in calls if c[0] == "POST" and c[1].endswith("/drafts")]
    assert len(post_drafts) == 1  # Strictly no blind retry on ambiguous write response


@pytest.mark.parametrize("bad_timeout", [0, -1.0, float("nan"), float("inf"), True])
def test_a11_invalid_timeout_rejected(bad_timeout):
    with pytest.raises(BackendError, match="逾時"):
        with agent_draft_session("agent", "secret", timeout=bad_timeout):
            pytest.fail("invalid timeout should be rejected")


@pytest.mark.parametrize("bad_status", [[], {}, None, 123, True, "UNKNOWN_STATUS"])
@pytest.mark.parametrize("code", [200, 201])
def test_a08_validate_review_rejects_non_string_and_invalid_status_without_type_error(bad_status, code):
    from agent.main import draft as build_draft
    from agent.submission import validate_review

    body = build_draft("S2", *mock_case(False))
    review = dict(body, draft_id="D1", version=1, status=bad_status)
    with pytest.raises(BackendError, match="狀態") as exc:
        validate_review(review, body, status_code=code)
    assert exc.value.status_code == code


def test_a08_validate_review_status_consistency_200_vs_201():
    from agent.main import draft as build_draft
    from agent.submission import validate_review

    rec_body = build_draft("S2", *mock_case(False))
    assert rec_body["recommended_id"] == "P1"

    # Recommended draft: 200 accepts valid lifecycle states, rejects NO_FEASIBLE_PLAN
    for valid_200 in ("PENDING_REVIEW", "SUPERSEDED", "EXPIRED", "STANDBY", "RETURNED"):
        rev = dict(rec_body, draft_id="D1", version=1, status=valid_200)
        assert validate_review(rev, rec_body, status_code=200)["status"] == valid_200
    with pytest.raises(BackendError, match="不一致"):
        validate_review(dict(rec_body, draft_id="D1", version=1, status="NO_FEASIBLE_PLAN"),
                        rec_body, status_code=200)

    # Recommended draft: 201 accepts only PENDING_REVIEW
    assert validate_review(dict(rec_body, draft_id="D1", version=1, status="PENDING_REVIEW"),
                           rec_body, status_code=201)["status"] == "PENDING_REVIEW"
    for invalid_201 in ("SUPERSEDED", "EXPIRED", "STANDBY", "RETURNED", "NO_FEASIBLE_PLAN"):
        with pytest.raises(BackendError, match="不一致"):
            validate_review(dict(rec_body, draft_id="D1", version=1, status=invalid_201),
                            rec_body, status_code=201)

    # No-feasible-plan draft: reverse contradiction rejected on both 200 and 201
    none_body = build_draft("S2", *mock_case(True))
    assert none_body["recommended_id"] is None
    for code in (200, 201):
        assert validate_review(dict(none_body, draft_id="D2", version=1, status="NO_FEASIBLE_PLAN"),
                               none_body, status_code=code)["status"] == "NO_FEASIBLE_PLAN"
        for invalid in ("PENDING_REVIEW", "SUPERSEDED", "EXPIRED", "STANDBY", "RETURNED"):
            with pytest.raises(BackendError, match="不一致"):
                validate_review(dict(none_body, draft_id="D2", version=1, status=invalid),
                                none_body, status_code=code)


@pytest.mark.parametrize("code,bad_status", [(200, "NO_FEASIBLE_PLAN"), (201, [])])
def test_a08_invalid_review_response_fails_controlled_without_retry(monkeypatch, code, bad_status):
    from agent.main import draft as build_draft

    calls = []
    body = build_draft("S2", *mock_case(False))
    bad_review = dict(body, draft_id="D1", version=1, status=bad_status)

    def respond(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/auth/login"):
            return httpx.Response(200, json={
                "role": "agent", "token_type": "bearer", "access_token": "tok_test_456"
            })
        if request.url.path.endswith("/auth/me"):
            return httpx.Response(200, json={"username": "agent", "role": "agent"})
        if request.url.path.endswith("/auth/logout"):
            return httpx.Response(204)
        return httpx.Response(code, json=bad_review)

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(respond), **kw),
    )
    with agent_draft_session("agent", "secret-pw") as client:
        with pytest.raises(BackendError) as exc:
            client.submit_draft(body)
    assert exc.value.status_code == code
    post_drafts = [c for c in calls if c[0] == "POST" and c[1].endswith("/drafts")]
    assert len(post_drafts) == 1
