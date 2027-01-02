"""A04: real loopback HTTP, temporary SQLite, no MQTT or external services."""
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

from auth import create_account, sessions, TTL
from main import make_app
from models import EVENT, HEART, Registration
from storage import Store
from agent import query
from agent.backend import BackendError, agent_session
from agent.main import demo_inputs, example, investigate_sources, mock_case, mock_trials


def seed(db, registration, events):
    rid = registration["run_id"]
    db.register(rid, Registration(**registration))
    for row in events:
        assert db.ingest(EVENT, json.dumps(row).encode()) == "created"
    heartbeat = dict(example("heartbeat"), run_id=rid)
    assert db.ingest(HEART, json.dumps(heartbeat).encode()) == "heartbeat"


@pytest.fixture(scope="module")
def local():
    now = [datetime.fromisoformat(demo_inputs()["now"]).timestamp()]
    secret = secrets.token_urlsafe(32)
    with TemporaryDirectory() as folder, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        db = Store(f"sqlite:///{folder}/a04.db", lambda: now[0])
        config = uvicorn.Config(make_app(db, mqtt_enabled=False), log_level="error", access_log=False)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(500):
                if server.started:
                    break
                assert thread.is_alive()
                time.sleep(.01)
            assert server.started
            with db.tx() as c:
                for role in ("agent", "viewer"):
                    create_account(c, role, role, secret)
            seed(db, example("register"), [example("event"), example("water")])
            ctx, rows = mock_case()
            reg = dict(example("register"), run_id=ctx["run_id"], devices=demo_inputs()["devices"]["items"])
            past = [dict(rows[0], incident_id="OLD", event_id=f"H-{i}",
                         occurred_at="2027-01-03T19:00:00Z") for i in range(101)]
            seed(db, reg, rows + past)
            yield sock.getsockname()[1], secret, db, now
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive()


def assert_logged_out(db):
    with db.tx() as c:
        assert c.scalar(select(func.count()).select_from(sessions)) == 0


def test_cli_rain(local, monkeypatch, capsys):
    port, secret, db, _ = local
    monkeypatch.setattr(sys, "argv", ["agent.query", "agent", "RAIN-002", "INC-02", "--port", str(port)])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(query.getpass, "getpass", lambda prompt: secret)
    query.main()
    output = capsys.readouterr()
    assert secret not in output.out + output.err and "access_token" not in output.out
    data = json.loads(output.out)
    assert data["event_count"] == 2
    assert {row["event_id"] for row in data["events"]} == {"EV-201", "EV-202"}
    assert all(row["device_verified"] for row in data["events"])
    assert_logged_out(db)


def test_investigation(local):
    port, secret, db, _ = local
    data = demo_inputs()
    with agent_session("agent", secret, port=port) as get:
        report = investigate_sources(get, lambda path: data["context"], mock_trials,
                                     **{k: data[k] for k in ("run_id", "incident_id", "section",
                                                             "trial_section", "required_kw", "now")})
        assert report["outcome"] == "REVIEW", report["summary"]
        assert report["environment"]["history_count"] == 101
        assert report["draft"]["recommended_id"] == "P1"
        assert len(report["draft"]["evidence"]) == 2
    assert_logged_out(db)
    with pytest.raises(BackendError):
        get("/api/v1/runs")


def test_access(local):
    port, secret, db, _ = local
    for user, password, expected in (("agent", "invalid", "401"), ("viewer", secret, "Agent")):
        with pytest.raises(BackendError, match=expected) as error:
            with agent_session(user, password, port=port):
                pytest.fail("unexpected access")
        assert secret not in str(error.value)
        assert_logged_out(db)
    with pytest.raises(BackendError, match="404"):
        with agent_session("agent", secret, port=port) as get:
            query.read_incident(get, "RAIN-002", "absent")
    assert_logged_out(db)


def test_paths_and_permissions(local):
    port, secret, db, _ = local
    with agent_session("agent", secret, port=port) as get:
        for path in ("//other", "http://other", "/api/v1/../health", "/api/v1/%2e"):
            with pytest.raises(BackendError, match="路徑"):
                get(path)
        with pytest.raises(BackendError, match="403"):
            get("/api/v1/accounts")
    assert_logged_out(db)


def test_expired(local):
    port, secret, db, now = local
    with pytest.raises(BackendError, match="401"):
        with agent_session("agent", secret, port=port) as get:
            now[0] += TTL
            try:
                get("/api/v1/runs")
            except BackendError as exc:
                assert "401" in str(exc)
                raise
            pytest.fail("expired session accepted")
    # The next login triggers Phase 4's normal expired-session cleanup.
    with agent_session("agent", secret, port=port) as get:
        assert get("/api/v1/runs")["total"] == 2
    assert_logged_out(db)
    now[0] -= TTL


@pytest.mark.parametrize("fault", ["duplicate", "changed_count", "other_incident"])
def test_inconsistent_incident(fault):
    rows = [example("event"), example("water")]
    if fault == "duplicate":
        rows[1] = rows[0]
    if fault == "other_incident":
        rows[1]["incident_id"] = "other"

    def get(path, **params):
        if path.endswith("/events"):
            return dict(total=2, items=rows)
        return dict(run_id="RAIN-002", incident_id="INC-02",
                    event_count=3 if fault == "changed_count" else 2)

    with pytest.raises(ValueError, match="不一致"):
        query.read_incident(get, "RAIN-002", "INC-02")


@pytest.mark.parametrize("fault", ["timeout", "redirect", "invalid", "wrong_identity"])
def test_local_failures(monkeypatch, fault):
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if fault == "timeout":
            raise httpx.ReadTimeout("private")
        if fault == "redirect":
            return httpx.Response(307, headers={"location": "/private"})
        if fault == "invalid":
            return httpx.Response(200, content=b"private")
        if request.url.path.endswith("/login"):
            return httpx.Response(200, json=dict(role="agent", token_type="bearer", access_token="private"))
        if request.url.path.endswith("/logout"):
            return httpx.Response(204)
        return httpx.Response(200, json=dict(role="agent", username="other"))

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    with pytest.raises(BackendError) as error:
        with agent_session("agent", "private"):
            pytest.fail("unexpected access")
    assert "private" not in str(error.value)
    assert calls == ["/api/v1/auth/login"] + (
        ["/api/v1/auth/me", "/api/v1/auth/logout"] if fault == "wrong_identity" else [])
