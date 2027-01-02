"""A13 & A14: Agent FastAPI /health entrypoint, Compose network mode, and Dockerfile checks.

Runs strictly against local 127.0.0.1 random ports and httpx.MockTransport.
Does NOT pull Docker images, launch Docker, or access any external network.
"""
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from agent.app import DEFAULT_PORT, make_app
from agent.backend import BackendError, agent_session
from agent.main import example
from agent.model import ModelError, mock_predict, model_session
from agent.network import ENV_NETWORK_MODE, resolve_base_url
from agent.simulator import SimulatorError, simulator_session
from agent.submission import agent_draft_session

AGENT_DIR = Path(__file__).resolve().parent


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


def test_a13_health_probe_dependency_free_and_minimal_surface(monkeypatch):
    """GET /health works with zero dependencies, leaks no secrets, and exposes no control/submit routes."""
    monkeypatch.setenv("GRIDTRACE_DUMMY_SECRET", "super-secret-value-123")
    assert DEFAULT_PORT == 8001

    app = make_app()
    routes = [(r.path, sorted(r.methods)) for r in app.routes if hasattr(r, "methods")]
    assert routes == [("/health", ["GET"])]

    srv, thr, sock, port = _start_server(app)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5.0, trust_env=False) as c:
            res = c.get("/health")
            assert res.status_code == 200
            body = res.json()
            assert body == {
                "status": "ok",
                "service": "agent",
                "schema_version": "1.0",
                "downstream_checked": False,
            }
            assert "super-secret-value-123" not in res.text
            assert "mqtt" not in body and "db" not in body and "backend" not in body

            # No control, public submission, or docs endpoints exposed
            assert c.post("/health").status_code == 405
            for forbidden in ("/docs", "/redoc", "/openapi.json", "/api/v1/drafts",
                              "/api/v1/decisions", "/api/v1/execute", "/submit"):
                assert c.get(forbidden).status_code == 404
                assert c.post(forbidden).status_code == 404
    finally:
        _stop_server(srv, thr, sock)


def test_a13_preserves_existing_offline_cli():
    """Existing offline CLI (python -B -m agent.main) remains functional."""
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "agent.main", "--prompt"],
        cwd=str(AGENT_DIR.parent),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "試算不代表已復電" in proc.stdout


def test_a14_resolve_base_url_local_and_compose(monkeypatch):
    monkeypatch.delenv(ENV_NETWORK_MODE, raising=False)
    assert resolve_base_url("backend") == "http://127.0.0.1:8000"
    assert resolve_base_url("model") == "http://127.0.0.1:8002"
    assert resolve_base_url("simulator") == "http://127.0.0.1:8003"
    assert resolve_base_url("backend", port=18000) == "http://127.0.0.1:18000"

    assert resolve_base_url("backend", mode="compose") == "http://backend:8000"
    assert resolve_base_url("model", mode="compose") == "http://model:8002"
    assert resolve_base_url("simulator", mode="compose") == "http://simulator:8003"

    monkeypatch.setenv(ENV_NETWORK_MODE, "compose")
    assert resolve_base_url("backend") == "http://backend:8000"
    assert resolve_base_url("model") == "http://model:8002"
    assert resolve_base_url("simulator") == "http://simulator:8003"

    # Explicit local overrides compose env
    assert resolve_base_url("backend", mode="local", port=12345) == "http://127.0.0.1:12345"


@pytest.mark.parametrize("bad_mode", ["", "remote", "COMPOSE", "http://evil.com", 123, True])
def test_a14_rejects_invalid_network_modes(monkeypatch, bad_mode):
    with pytest.raises(BackendError, match="連線模式"):
        with agent_session("agent", "pw", mode=bad_mode):
            pytest.fail("invalid mode accepted")
    with pytest.raises(BackendError, match="連線模式"):
        with agent_draft_session("agent", "pw", mode=bad_mode):
            pytest.fail("invalid mode accepted")
    with pytest.raises(ModelError, match="連線模式"):
        with model_session(mode=bad_mode):
            pytest.fail("invalid mode accepted")
    with pytest.raises(SimulatorError, match="連線模式"):
        with simulator_session(mode=bad_mode):
            pytest.fail("invalid mode accepted")

    if isinstance(bad_mode, str):
        monkeypatch.setenv(ENV_NETWORK_MODE, bad_mode)
        with pytest.raises(SimulatorError, match="連線模式"):
            with simulator_session():
                pytest.fail("invalid env mode accepted")


def test_a14_compose_mode_rejects_non_contract_ports():
    with pytest.raises(BackendError, match="Compose"):
        with agent_session("agent", "pw", port=9000, mode="compose"):
            pytest.fail("custom port accepted in compose mode")
    with pytest.raises(BackendError, match="Compose"):
        with agent_draft_session("agent", "pw", port=9000, mode="compose"):
            pytest.fail("custom port accepted in compose mode")
    with pytest.raises(ModelError, match="Compose"):
        with model_session(port=9002, mode="compose"):
            pytest.fail("custom port accepted in compose mode")
    with pytest.raises(SimulatorError, match="Compose"):
        with simulator_session(port=9003, mode="compose"):
            pytest.fail("custom port accepted in compose mode")


def test_a14_three_clients_compose_targets_no_proxy_no_redirect(monkeypatch):
    """Verify backend:8000, model:8002, simulator:8003 with trust_env=False and follow_redirects=False."""
    monkeypatch.setenv("HTTP_PROXY", "http://198.51.100.1:8888")
    monkeypatch.setenv("HTTPS_PROXY", "http://198.51.100.1:8888")
    monkeypatch.setenv(ENV_NETWORK_MODE, "compose")

    seen_kwargs = []
    seen_urls = []
    orig_client = httpx.Client

    def respond(request):
        seen_urls.append(str(request.url))
        p = request.url.path
        if p == "/api/v1/auth/login":
            return httpx.Response(200, json={"role": "agent", "token_type": "bearer", "access_token": "tok_cmp"})
        if p == "/api/v1/auth/me":
            return httpx.Response(200, json={"username": "agent", "role": "agent"})
        if p == "/api/v1/auth/logout":
            return httpx.Response(204)
        if p == "/api/v1/runs":
            return httpx.Response(200, json={"items": [], "total": 0})
        if p == "/api/v1/predict":
            return httpx.Response(200, json=mock_predict(example("model-request")))
        if p == "/api/v1/runs/RAIN-002/context":
            return httpx.Response(200, json=example("agent-context"))
        raise AssertionError(f"unexpected {request.url}")

    def wrapped_client(**kw):
        seen_kwargs.append(dict(kw))
        return orig_client(transport=httpx.MockTransport(respond), **kw)

    monkeypatch.setattr(httpx, "Client", wrapped_client)

    with agent_session("agent", "secret-pw") as get:
        assert get("/api/v1/runs")["total"] == 0
    with agent_draft_session("agent", "secret-pw") as client:
        assert client.get("/api/v1/runs")["total"] == 0
    with model_session() as mdl:
        assert mdl.predict(example("model-request"))["cause"] == "UNKNOWN"
    with simulator_session() as sim:
        assert sim.get_context("RAIN-002")["run_id"] == "RAIN-002"

    assert [k["base_url"] for k in seen_kwargs] == [
        "http://backend:8000",
        "http://backend:8000",
        "http://model:8002",
        "http://simulator:8003",
    ]
    assert all(k["trust_env"] is False and k["follow_redirects"] is False for k in seen_kwargs)
    assert all(
        url.startswith(("http://backend:8000/", "http://model:8002/", "http://simulator:8003/"))
        for url in seen_urls
    )


def test_a14_dockerfile_requirements_and_dockerignore_hygiene():
    """Static verification of A14 container artifacts without pulling images or running Docker."""
    dockerfile = (AGENT_DIR / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (AGENT_DIR / ".dockerignore").read_text(encoding="utf-8")
    reqs = (AGENT_DIR / "requirements.txt").read_text(encoding="utf-8")

    # Dockerfile checks
    assert "FROM python:3.12-slim-bookworm" in dockerfile
    assert "GRIDTRACE_NETWORK_MODE=compose" in dockerfile
    assert "EXPOSE 8001" in dockerfile
    assert '"0.0.0.0", "--port", "8001"' in dockerfile
    assert '"agent.app:app"' in dockerfile
    assert re.search(r"^USER\s+(?!root\b|0\b)\S+", dockerfile, re.MULTILINE)
    assert "COPY . " not in dockerfile and "COPY ./ " not in dockerfile

    # Verify every whitelisted product .py file in Dockerfile exists and is non-test
    copy_match = re.search(r"^COPY\s+(.+?)\s+\./agent/$", dockerfile, re.MULTILINE)
    assert copy_match, "Expected explicit whitelist COPY into ./agent/"
    copied_files = copy_match.group(1).split()
    expected_product_files = {
        "__init__.py",
        "app.py",
        "backend.py",
        "environment.py",
        "explain.py",
        "main.py",
        "model.py",
        "network.py",
        "probe.py",
        "query.py",
        "recalc.py",
        "simulator.py",
        "submission.py",
    }
    assert set(copied_files) == expected_product_files
    for fname in copied_files:
        assert fname.endswith(".py") and not fname.startswith("test_")
        assert (AGENT_DIR / fname).is_file(), f"Missing {fname}"

    # .dockerignore checks: deny-all + exact whitelist
    ignore_lines = [ln.strip() for ln in dockerignore.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert ignore_lines[0] == "*"
    whitelisted = [ln[1:] for ln in ignore_lines[1:] if ln.startswith("!")]
    assert set(whitelisted) == {"requirements.txt", *copied_files}
    assert not any("test_" in w for w in whitelisted)

    # requirements.txt checks: minimal web/http only, no DB/MQTT/test packages
    req_names = {ln.split("==")[0].strip().lower() for ln in reqs.splitlines() if ln.strip()}
    assert {"fastapi", "uvicorn", "httpx"} <= req_names
    for forbidden in ("sqlalchemy", "psycopg", "psycopg-binary", "paho-mqtt", "pytest"):
        assert forbidden not in req_names
