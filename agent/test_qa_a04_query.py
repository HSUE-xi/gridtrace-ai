"""Independent QA contract tests for A04 (read-only query, session, RBAC, CLI).

Uses only local loopback 127.0.0.1 random port, temporary SQLite, and synthetic data.
"""
import json
import secrets
import socket
import sys
import threading
import time
from datetime import datetime
from tempfile import TemporaryDirectory

import httpx
import pytest
import uvicorn
from sqlalchemy import func, select

from auth import create_account, sessions
from main import make_app
from models import EVENT, HEART, Registration
from storage import Store
from agent import query
from agent.backend import BackendError, agent_session
from agent.main import demo_inputs, example


def _seed(db, registration, events):
    rid = registration["run_id"]
    db.register(rid, Registration(**registration))
    for row in events:
        assert db.ingest(EVENT, json.dumps(row).encode()) == "created"
    hb = dict(example("heartbeat"), run_id=rid)
    assert db.ingest(HEART, json.dumps(hb).encode()) == "heartbeat"


@pytest.fixture(scope="module")
def qa_backend():
    now = [datetime.fromisoformat(demo_inputs()["now"]).timestamp()]
    secret = secrets.token_urlsafe(32)
    with TemporaryDirectory() as folder, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        db = Store(f"sqlite:///{folder}/qa_a04.db", lambda: now[0])
        config = uvicorn.Config(make_app(db, mqtt_enabled=False), log_level="error", access_log=False)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(500):
                if server.started:
                    break
                assert thread.is_alive()
                time.sleep(0.01)
            assert server.started
            with db.tx() as c:
                for role in ("agent", "viewer", "operator", "admin", "simulator"):
                    create_account(c, f"qa_{role}", role, secret)
                create_account(c, "qa_disabled_agent", "agent", secret)
                # Disable account directly via accounts table for RBAC verification
                from auth import accounts
                from sqlalchemy import update
                c.execute(update(accounts).where(accounts.c.username == "qa_disabled_agent").values(enabled=False))

            # Standard RAIN-002 (5 devices, no SW-04)
            _seed(db, example("register"), [example("event"), example("water")])

            # Multi-page incident (>100 events) in a synthetic run
            reg_multi = dict(example("register"), run_id="QA-MULTI-01")
            ev_base = example("event")
            many_events = [
                dict(ev_base, run_id="QA-MULTI-01", incident_id="INC-BIG",
                     event_id=f"EV-M-{i:03d}")
                for i in range(105)
            ]
            # Also add another incident in same run to verify isolation
            other_event = dict(ev_base, run_id="QA-MULTI-01", incident_id="INC-OTHER",
                               event_id="EV-OTHER-001")
            _seed(db, reg_multi, many_events + [other_event])

            yield sock.getsockname()[1], secret, db
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive()


def _assert_no_active_sessions(db):
    with db.tx() as c:
        assert c.scalar(select(func.count()).select_from(sessions)) == 0


@pytest.mark.parametrize("role", ["viewer", "operator", "admin", "simulator"])
def test_qa_a04_rejects_non_agent_roles_and_cleans_session(qa_backend, role):
    port, secret, db = qa_backend
    with pytest.raises(BackendError, match="Agent") as exc:
        with agent_session(f"qa_{role}", secret, port=port):
            pytest.fail(f"non-agent role {role} must not obtain session")
    assert secret not in str(exc.value)
    _assert_no_active_sessions(db)


def test_qa_a04_disabled_agent_rejected(qa_backend):
    port, secret, db = qa_backend
    with pytest.raises(BackendError, match="401") as exc:
        with agent_session("qa_disabled_agent", secret, port=port):
            pytest.fail("disabled agent must not log in")
    assert secret not in str(exc.value)
    _assert_no_active_sessions(db)


def test_qa_a04_session_logs_out_on_caller_exception(qa_backend):
    port, secret, db = qa_backend
    with pytest.raises(RuntimeError, match="caller-boom"):
        with agent_session("qa_agent", secret, port=port) as get:
            assert get("/api/v1/runs")["total"] >= 2
            raise RuntimeError("caller-boom")
    _assert_no_active_sessions(db)


def test_qa_a04_read_rain002_without_sw04_and_multipage_incident(qa_backend):
    port, secret, db = qa_backend
    with agent_session("qa_agent", secret, port=port) as get:
        rain = query.read_incident(get, "RAIN-002", "INC-02")
        assert rain["run_id"] == "RAIN-002"
        assert rain["incident_id"] == "INC-02"
        assert rain["event_count"] == 2
        assert {e["event_id"] for e in rain["events"]} == {"EV-201", "EV-202"}

        big = query.read_incident(get, "QA-MULTI-01", "INC-BIG")
        assert big["event_count"] == 105
        assert len(big["events"]) == 105
        assert all(e["incident_id"] == "INC-BIG" for e in big["events"])
    _assert_no_active_sessions(db)


@pytest.mark.parametrize("bad_port", [0, -1, 65536, True, "8000", None])
def test_qa_a04_invalid_port_rejected(bad_port):
    with pytest.raises(BackendError, match="連接埠"):
        with agent_session("qa_agent", "dummy-secret", port=bad_port):
            pytest.fail("invalid port should be rejected")


@pytest.mark.parametrize("bad_path", [
    "",
    "/health",
    "/api/v1",
    "/api/v1/.",
    "/api/v1/..",
    "/api/v1/runs/../auth/me",
    "/api/v1/runs/RAIN-002?limit=1",
    "/api/v1/runs/" + "A" * 81,
    123,
])
def test_qa_a04_invalid_paths_blocked(qa_backend, bad_path):
    port, secret, db = qa_backend
    with agent_session("qa_agent", secret, port=port) as get:
        with pytest.raises(BackendError, match="路徑"):
            get(bad_path)
    _assert_no_active_sessions(db)


@pytest.mark.parametrize("run_id,incident_id", [
    (".", "INC-02"),
    ("..", "INC-02"),
    ("RAIN-002", "."),
    ("RAIN-002", ".."),
    ("RAIN/002", "INC-02"),
    ("RAIN-002", "INC 02"),
    ("R" * 81, "INC-02"),
    ("RAIN-002", ""),
])
def test_qa_a04_read_incident_rejects_bad_ids_before_get(run_id, incident_id):
    def fail_get(path, **params):
        pytest.fail(f"must not call backend for invalid IDs: {path}")

    with pytest.raises(ValueError, match="路徑識別碼無效"):
        query.read_incident(fail_get, run_id, incident_id)


@pytest.mark.parametrize("case", [
    "info_run_mismatch",
    "info_incident_mismatch",
    "row_run_mismatch",
    "row_incident_mismatch",
    "zero_count",
    "bool_count",
    "page_total_drift",
    "empty_page_early",
    "oversized_batch",
    "total_over_1000",
])
def test_qa_a04_read_incident_contract_counterexamples(case):
    ev1 = example("event")
    ev2 = example("water")
    calls = {"events": 0}

    def fake_get(path, **params):
        if not path.endswith("/events"):
            return dict(
                run_id="OTHER-RUN" if case == "info_run_mismatch" else "RAIN-002",
                incident_id="INC-OTHER" if case == "info_incident_mismatch" else "INC-02",
                event_count=0 if case == "zero_count" else (True if case == "bool_count" else 2),
            )
        calls["events"] += 1
        if case == "zero_count":
            return dict(total=0, items=[])
        if case == "bool_count":
            return dict(total=1, items=[ev1])
        if case == "row_run_mismatch":
            return dict(total=2, items=[ev1, dict(ev2, run_id="OTHER-RUN")])
        if case == "row_incident_mismatch":
            return dict(total=2, items=[ev1, dict(ev2, incident_id="INC-OTHER")])
        if case == "page_total_drift":
            return dict(total=2 if calls["events"] == 1 else 3, items=[ev1])
        if case == "empty_page_early":
            return dict(total=2, items=[])
        if case == "oversized_batch":
            return dict(total=101, items=[ev1] * 101)
        if case == "total_over_1000":
            return dict(total=1001, items=[ev1])
        return dict(total=2, items=[ev1, ev2])

    with pytest.raises(ValueError):
        query.read_incident(fake_get, "RAIN-002", "INC-02")


def test_qa_a04_logout_failure_and_non_dict_json_and_bad_token(monkeypatch):
    # 1. Logout fails after normal body completion -> raises BackendError
    def respond_logout_500(request):
        if request.url.path.endswith("/login"):
            return httpx.Response(200, json=dict(role="agent", token_type="bearer", access_token="tok_ok_1"))
        if request.url.path.endswith("/me"):
            return httpx.Response(200, json=dict(role="agent", username="agent"))
        if request.url.path.endswith("/logout"):
            return httpx.Response(500, text="secret-server-trace")
        return httpx.Response(200, json=dict(items=[], total=0))

    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(respond_logout_500), **kw))
    with pytest.raises(BackendError, match="500") as exc:
        with agent_session("agent", "secret-pw") as get:
            get("/api/v1/runs")
    assert "secret-server-trace" not in str(exc.value)
    assert "secret-pw" not in str(exc.value)

    # 2. Login returns JSON list instead of object -> BackendError
    def respond_list(request):
        return httpx.Response(200, json=["not", "an", "object"])

    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(respond_list), **kw))
    with pytest.raises(BackendError, match="JSON 物件"):
        with agent_session("agent", "secret-pw"):
            pytest.fail("list response must fail")

    # 3. Malformed access_token (contains whitespace/newline) -> BackendError
    def respond_bad_token(request):
        return httpx.Response(200, json=dict(role="agent", token_type="bearer", access_token="bad token\r\n"))

    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(respond_bad_token), **kw))
    with pytest.raises(BackendError, match="憑證格式無效"):
        with agent_session("agent", "secret-pw"):
            pytest.fail("malformed token must fail")


def test_qa_a04_cli_non_tty_and_invalid_id_fail_before_password(monkeypatch, capsys):
    # Non-TTY stdin must exit(1) before getpass
    monkeypatch.setattr(sys, "argv", ["agent.query", "agent", "RAIN-002", "INC-02"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(query.getpass, "getpass", lambda _: pytest.fail("getpass must not be called on non-TTY"))
    with pytest.raises(SystemExit) as exc:
        query.main()
    assert exc.value.code == 1
    assert "互動終端機" in capsys.readouterr().err

    # Invalid run_id must exit(1) before getpass
    monkeypatch.setattr(sys, "argv", ["agent.query", "agent", "..", "INC-02"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    with pytest.raises(SystemExit) as exc2:
        query.main()
    assert exc2.value.code == 1
    assert "停止查詢" in capsys.readouterr().err


def test_qa_a04_backend_error_status_code_and_oserror_wrapping(qa_backend, monkeypatch):
    """Re-verify backend.py 53556071 changes: status_code propagation and OSError handling."""
    port, secret, db = qa_backend

    # 1. HTTP 401 on wrong password -> status_code == 401
    with pytest.raises(BackendError) as e401:
        with agent_session("qa_agent", "wrong-pw", port=port):
            pytest.fail("401 expected")
    assert e401.value.status_code == 401

    # 2. HTTP 403 and 404 inside session -> status_code preserved
    with agent_session("qa_agent", secret, port=port) as get:
        with pytest.raises(BackendError) as e403:
            get("/api/v1/accounts")
        assert e403.value.status_code == 403

        with pytest.raises(BackendError) as e404:
            get("/api/v1/runs/RAIN-002/incidents/NO-SUCH-INC")
        assert e404.value.status_code == 404
    _assert_no_active_sessions(db)

    # 3. Non-dict JSON and invalid JSON preserve status_code == 200; OSError yields status_code is None
    real_client = httpx.Client

    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=[1, 2])), **kw),
    )
    with pytest.raises(BackendError) as e_list:
        with agent_session("qa_agent", "pw"):
            pytest.fail("list JSON expected to fail")
    assert e_list.value.status_code == 200

    def raise_oserror(req):
        raise OSError("QA-SECRET-OSERROR")

    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(raise_oserror), **kw),
    )
    with pytest.raises(BackendError) as e_os:
        with agent_session("qa_agent", "pw"):
            pytest.fail("OSError expected to fail")
    assert e_os.value.status_code is None
    assert "QA-SECRET-OSERROR" not in str(e_os.value)
