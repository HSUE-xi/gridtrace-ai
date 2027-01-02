"""A15: Independent QA tests for A13 (FastAPI 8001 /health) & A14 (Compose clients + Dockerfile).

Strictly isolated local synthetic tests only:
- No Docker daemon, no image pulls, no external network calls.
- All Compose target tests (backend:8000, model:8002, simulator:8003) intercept
  HTTP traffic via httpx.MockTransport without opening real network sockets.
"""
import ast
import re
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from agent import app as agent_app_mod
from agent.backend import BackendError, agent_session
from agent.main import draft as build_draft, example, mock_case, mock_trials
from agent.model import ModelError, mock_predict, model_session
from agent.network import ENV_NETWORK_MODE, resolve_base_url, resolve_network_mode
from agent.simulator import SimulatorError, simulator_session
from agent.submission import agent_draft_session

AGENT_DIR = Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# 1. A13 FastAPI 8001 GET /health: no egress, no secret leak, no control/DB/MQTT
# ---------------------------------------------------------------------------

def test_qa_a15_health_liveness_loopback_and_no_egress_no_secret_leak(monkeypatch):
    # Inject synthetic secret-looking env vars; /health must never echo any of them
    secrets_map = {
        "AGENT_PASSWORD": "QA-SECRET-AGENT-PW-1",
        "MQTT_PASSWORD": "QA-SECRET-MQTT-PW-2",
        "DATABASE_URL": "postgresql://user:QA-SECRET-DB-3@postgres:5432/gridtrace",
        "SECRET_KEY": "QA-SECRET-KEY-4",
    }
    for k, v in secrets_map.items():
        monkeypatch.setenv(k, v)

    # 1. ASGI check with outbound socket & HTTPTransport blocked -> proves zero egress
    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: pytest.fail("health must not open sockets"))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda *a, **kw: pytest.fail("health must not make HTTP calls"))

    client = TestClient(agent_app_mod.make_app())
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "status": "ok",
        "service": "agent",
        "schema_version": "1.0",
        "downstream_checked": False,
    }
    raw = resp.text + str(dict(resp.headers))
    for secret_val in secrets_map.values():
        assert secret_val not in raw


def test_qa_a15_health_real_loopback_uvicorn_random_port():
    assert agent_app_mod.DEFAULT_PORT == 8001
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(agent_app_mod.make_app(), log_level="error", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        for _ in range(500):
            if server.started:
                break
            assert thread.is_alive()
            time.sleep(0.01)
        assert server.started
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, follow_redirects=False) as c:
            r = c.get("/health")
            assert r.status_code == 200
            assert r.json()["service"] == "agent"
            assert r.json()["downstream_checked"] is False
            assert c.post("/health").status_code == 405
            assert c.get("/docs").status_code == 404
            assert c.get("/redoc").status_code == 404
            assert c.get("/openapi.json").status_code == 404
            for forbidden in (
                "/api/v1/drafts",
                "/api/v1/decisions/1/execute",
                "/api/v1/commands",
                "/api/v1/auth/login",
            ):
                assert c.post(forbidden).status_code == 404
    finally:
        server.should_exit = True
        thread.join(5)
        sock.close()
        assert not thread.is_alive()


def test_qa_a15_app_has_only_health_route_and_no_db_or_mqtt_imports():
    app = agent_app_mod.make_app()
    paths = sorted(r.path for r in app.routes)
    assert paths == ["/health"]

    tree = ast.parse((AGENT_DIR / "app.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    forbidden_modules = {"sqlalchemy", "sqlite3", "psycopg", "paho", "storage", "auth", "receiver", "phase3", "phase4"}
    assert imported.isdisjoint(forbidden_modules)


# ---------------------------------------------------------------------------
# 2. A14 Local defaults & Compose target interception (no real network)
# ---------------------------------------------------------------------------

def _install_intercepting_client(monkeypatch, handler, captured_kwargs):
    real_client = httpx.Client

    def factory(**kwargs):
        captured_kwargs.append(kwargs)
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", factory)


def test_qa_a15_local_default_and_compose_targets_for_all_three_clients(monkeypatch):
    monkeypatch.delenv(ENV_NETWORK_MODE, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")

    seen_urls = []
    client_kwargs = []
    draft_body = build_draft("S2", *mock_case(False))

    def handler(request):
        seen_urls.append((request.method, str(request.url)))
        path = request.url.path
        if path == "/api/v1/auth/login":
            return httpx.Response(200, json={"role": "agent", "token_type": "bearer", "access_token": "tok_a15"})
        if path == "/api/v1/auth/me":
            return httpx.Response(200, json={"username": "agent", "role": "agent"})
        if path == "/api/v1/auth/logout":
            return httpx.Response(204)
        if path == "/api/v1/runs":
            return httpx.Response(200, json={"items": [], "total": 0})
        if path.endswith("/drafts"):
            return httpx.Response(201, json=dict(draft_body, draft_id="D-A15", version=1, status="PENDING_REVIEW"))
        if path == "/api/v1/predict":
            return httpx.Response(200, json=mock_predict(example("model-request")))
        if path.endswith("/context"):
            return httpx.Response(200, json=example("agent-context"))
        if path == "/api/v1/trials":
            req = example("trial-request")
            return httpx.Response(200, json=mock_trials(req))
        return httpx.Response(404)

    _install_intercepting_client(monkeypatch, handler, client_kwargs)

    # A. Local defaults (127.0.0.1:8000 / 8002 / 8003)
    with agent_session("agent", "pw") as get:
        assert get("/api/v1/runs")["total"] == 0
    with agent_draft_session("agent", "pw") as client:
        assert client.submit_draft(draft_body)["status_code"] == 201
    with model_session() as mdl:
        assert mdl.predict(example("model-request"))["cause"] == "UNKNOWN"
    with simulator_session() as sim:
        assert sim.get_context("RAIN-002")["run_id"] == "RAIN-002"

    assert any(u == "http://127.0.0.1:8000/api/v1/runs" for _, u in seen_urls)
    assert any(u == "http://127.0.0.1:8002/api/v1/predict" for _, u in seen_urls)
    assert any(u == "http://127.0.0.1:8003/api/v1/runs/RAIN-002/context" for _, u in seen_urls)

    # B. Compose mode via GRIDTRACE_NETWORK_MODE=compose -> backend:8000, model:8002, simulator:8003
    seen_urls.clear()
    monkeypatch.setenv(ENV_NETWORK_MODE, "compose")

    with agent_session("agent", "pw") as get:
        assert get("/api/v1/runs")["total"] == 0
    with agent_draft_session("agent", "pw") as client:
        assert client.submit_draft(draft_body)["status_code"] == 201
    with model_session() as mdl:
        assert mdl.predict(example("model-request"))["cause"] == "UNKNOWN"
    with simulator_session() as sim:
        assert sim.get_context("RAIN-002")["run_id"] == "RAIN-002"

    assert any(u == "http://backend:8000/api/v1/runs" for _, u in seen_urls)
    assert any(u.startswith("http://backend:8000/api/v1/runs/") and u.endswith("/drafts") for _, u in seen_urls)
    assert any(u == "http://model:8002/api/v1/predict" for _, u in seen_urls)
    assert any(u == "http://simulator:8003/api/v1/runs/RAIN-002/context" for _, u in seen_urls)

    # C. Explicit mode="local" overrides GRIDTRACE_NETWORK_MODE=compose
    seen_urls.clear()
    with simulator_session(port=18003, mode="local") as sim:
        assert sim.get_context("RAIN-002")["run_id"] == "RAIN-002"
    assert seen_urls == [("GET", "http://127.0.0.1:18003/api/v1/runs/RAIN-002/context")]

    # All client instances enforce trust_env=False and follow_redirects=False
    assert client_kwargs
    assert all(kw["trust_env"] is False and kw["follow_redirects"] is False for kw in client_kwargs)


@pytest.mark.parametrize("bad_mode", ["COMPOSE", "remote", "http://evil.com", "backend", "", 123, [], {}])
def test_qa_a15_rejects_disallowed_modes_and_env(monkeypatch, bad_mode):
    with pytest.raises(BackendError):
        with agent_session("agent", "pw", mode=bad_mode):
            pytest.fail("invalid mode must be rejected")
    with pytest.raises(BackendError):
        with agent_draft_session("agent", "pw", mode=bad_mode):
            pytest.fail("invalid mode must be rejected")
    with pytest.raises(ModelError):
        with model_session(mode=bad_mode):
            pytest.fail("invalid mode must be rejected")
    with pytest.raises(SimulatorError):
        with simulator_session(mode=bad_mode):
            pytest.fail("invalid mode must be rejected")

    if isinstance(bad_mode, str):
        monkeypatch.setenv(ENV_NETWORK_MODE, bad_mode)
        with pytest.raises(ValueError):
            resolve_network_mode()


@pytest.mark.parametrize("bad_service", ["postgres", "mosquitto", "frontend", "http://evil.com", ""])
def test_qa_a15_rejects_disallowed_services_and_compose_non_contract_ports(bad_service):
    with pytest.raises(ValueError, match="未知"):
        resolve_base_url(bad_service, mode="compose")

    # Compose mode rejects any port other than contract-fixed 8000/8002/8003
    with pytest.raises(BackendError, match="固定埠號"):
        with agent_session("agent", "pw", mode="compose", port=8001):
            pytest.fail("wrong compose port")
    with pytest.raises(BackendError, match="固定埠號"):
        with agent_draft_session("agent", "pw", mode="compose", port=8003):
            pytest.fail("wrong compose port")
    with pytest.raises(ModelError, match="固定埠號"):
        with model_session(mode="compose", port=8000):
            pytest.fail("wrong compose port")
    with pytest.raises(SimulatorError, match="固定埠號"):
        with simulator_session(mode="compose", port=8002):
            pytest.fail("wrong compose port")


@pytest.mark.parametrize("status_code", [301, 302, 307, 308])
def test_qa_a15_compose_clients_reject_redirects_without_following(monkeypatch, status_code):
    requests_seen = []

    def redirect_handler(request):
        requests_seen.append(str(request.url))
        return httpx.Response(status_code, headers={"location": "http://evil.example/steal"})

    _install_intercepting_client(monkeypatch, redirect_handler, [])

    with pytest.raises(BackendError) as e_be:
        with agent_session("agent", "pw", mode="compose"):
            pytest.fail("redirect must not succeed")
    assert e_be.value.status_code == status_code

    with pytest.raises(BackendError) as e_sub:
        with agent_draft_session("agent", "pw", mode="compose"):
            pytest.fail("redirect must not succeed")
    assert e_sub.value.status_code == status_code

    with model_session(mode="compose") as mdl:
        with pytest.raises(ModelError) as e_mdl:
            mdl.predict(example("model-request"))
        assert e_mdl.value.status_code == status_code

    with simulator_session(mode="compose") as sim:
        with pytest.raises(SimulatorError) as e_sim:
            sim.get_context("RAIN-002")
        assert e_sim.value.status_code == status_code

    assert all("evil.example" not in u for u in requests_seen)


# ---------------------------------------------------------------------------
# 3. A14 Dockerfile, .dockerignore, and requirements.txt static audit (no Docker)
# ---------------------------------------------------------------------------

def test_qa_a15_dockerfile_minimal_packaging_non_root_and_no_secrets():
    dockerfile = (AGENT_DIR / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (AGENT_DIR / ".dockerignore").read_text(encoding="utf-8")
    requirements = (AGENT_DIR / "requirements.txt").read_text(encoding="utf-8")

    lines = [ln.strip() for ln in dockerfile.splitlines() if ln.strip() and not ln.strip().startswith("#")]

    # 1. Non-root USER required, never root/0
    user_lines = [ln for ln in lines if ln.upper().startswith("USER ")]
    assert len(user_lines) == 1
    user_val = user_lines[0].split(None, 1)[1].strip()
    assert user_val not in ("root", "0", "0:0")

    # 2. Exposes 8001 and runs uvicorn agent.app:app on 8001
    assert any(ln == "EXPOSE 8001" for ln in lines)
    assert any("agent.app:app" in ln and "8001" in ln for ln in lines if ln.upper().startswith("CMD "))
    assert "GRIDTRACE_NETWORK_MODE=compose" in dockerfile
    assert "--only-binary=:all:" in dockerfile

    # 3. Minimal packaging: no wildcard COPY . ., no parent traversal, no test/db/secret files
    copy_lines = [ln for ln in lines if ln.upper().startswith("COPY ")]
    assert copy_lines
    copied_py = []
    for ln in copy_lines:
        parts = ln.split()[1:-1]  # sources only
        for src in parts:
            assert src not in (".", "./", "*")
            assert ".." not in src
            assert not src.startswith("test_")
            assert not src.endswith((".db", ".sqlite", ".env", ".pem", ".key"))
            assert (AGENT_DIR / src).is_file(), f"Dockerfile COPY missing file: {src}"
            if src.endswith(".py"):
                copied_py.append(src)
    assert {"__init__.py", "app.py", "backend.py", "network.py", "model.py", "simulator.py", "submission.py"} <= set(copied_py)

    # 4. .dockerignore uses deny-all '*' and whitelists only requirements.txt + copied product .py files
    ig_lines = [ln.strip() for ln in dockerignore.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert ig_lines[0] == "*"
    whitelisted = {ln[1:] for ln in ig_lines[1:] if ln.startswith("!")}
    assert whitelisted == {"requirements.txt", *copied_py}
    assert not any(w.startswith("test_") or w.endswith(".db") for w in whitelisted)

    # 5. requirements.txt strictly pinned, minimal (no DB/MQTT/LLM packages)
    req_lines = [ln.strip() for ln in requirements.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert req_lines
    for req in req_lines:
        assert re.fullmatch(r"[A-Za-z0-9_.-]+==[A-Za-z0-9_.-]+", req), f"unpinned requirement: {req}"
        pkg = req.split("==", 1)[0].lower()
        assert pkg not in {"sqlalchemy", "psycopg", "psycopg2", "paho-mqtt", "openai", "anthropic", "google-genai"}

    # 6. No hardcoded credentials in packaging files
    combined = (dockerfile + "\n" + dockerignore + "\n" + requirements).lower()
    for bad_token in ("password=", "secret=", "bearer ", "mqtt_password", "database_url"):
        assert bad_token not in combined
