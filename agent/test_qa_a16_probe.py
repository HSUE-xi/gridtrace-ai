"""A16: Independent QA black-box & security tests for `python -B -m agent.probe`.

Strictly isolated local synthetic tests:
- Real local loopback 127.0.0.1 random ports + temporary SQLite (no preview DB).
- Compose target tests intercept HTTP via httpx.MockTransport (zero external network).
- Verifies stdin password handling, sanitized output (zero secret/token leak),
  read-only guarantee (zero drafts/commands), non-zero exit on all failure modes,
  and Docker packaging / portability hygiene.
"""
import ast
import io
import json
import secrets
import socket
import subprocess
import sys
import threading
import time
from copy import deepcopy
from datetime import datetime
from pathlib import Path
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
from agent import probe
from agent.main import demo_inputs, example
from agent.model import mock_predict
from agent.network import ENV_NETWORK_MODE

AGENT_DIR = Path(__file__).resolve().parent
REPO_ROOT = AGENT_DIR.parent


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


@pytest.fixture(scope="module")
def probe_stack():
    now_ts = datetime.fromisoformat(demo_inputs()["now"]).timestamp()
    secret = f"QA_SYNTH_AGENT_PW_{secrets.token_urlsafe(16)}"
    state = {
        "ctx_mode": "ok",
        "wf_mode": "ok",
        "mdl_mode": "ok",
    }

    sim_app = FastAPI()

    @sim_app.get("/api/v1/runs/{run_id}/context")
    def sim_ctx(run_id: str):
        if state["ctx_mode"] == "404":
            raise HTTPException(404, "QA-SECRET-CTX-404")
        if state["ctx_mode"] == "wrong_incident":
            ctx = example("agent-context")
            ctx["incident_id"] = "INC-WRONG"
            return ctx
        if state["ctx_mode"] == "timeout":
            time.sleep(0.25)
        return example("agent-context")

    @sim_app.get("/api/v1/runs/{run_id}/waveforms/{wf_ref}")
    def sim_wf(run_id: str, wf_ref: str):
        if state["wf_mode"] == "404":
            raise HTTPException(404, "QA-SECRET-WF-404")
        if state["wf_mode"] == "wrong_event":
            wf = example("model-request")
            wf["event_id"] = "EV-FOREIGN"
            return wf
        return example("model-request")

    mdl_app = FastAPI()

    @mdl_app.post("/api/v1/predict")
    def mdl_predict(req: dict):
        if state["mdl_mode"] == "timeout":
            time.sleep(0.25)
        if state["mdl_mode"] == "500":
            raise HTTPException(500, "QA-SECRET-MDL-500")
        if state["mdl_mode"] == "bad_sum":
            res = example("model-result")
            res["probabilities"] = {"TREE": 0.60, "ANIMAL": 0.60, "NORMAL": 0.0}
            return res
        return example("model-result")

    with TemporaryDirectory() as folder:
        db = Store(f"sqlite:///{folder}/qa_a16.db", lambda: now_ts)
        be_srv, be_thr, be_sock, be_port = _start_server(make_app(db, mqtt_enabled=False))
        sim_srv, sim_thr, sim_sock, sim_port = _start_server(sim_app)
        mdl_srv, mdl_thr, mdl_sock, mdl_port = _start_server(mdl_app)
        try:
            with db.tx() as c:
                for role in ("agent", "viewer", "operator", "simulator", "admin"):
                    create_account(c, f"qa_{role}", role, secret)
            _seed_run(db, example("register"), [example("event"), example("water")])
            yield be_port, sim_port, mdl_port, secret, db, state
        finally:
            _stop_server(mdl_srv, mdl_thr, mdl_sock)
            _stop_server(sim_srv, sim_thr, sim_sock)
            _stop_server(be_srv, be_thr, be_sock)


@pytest.fixture(autouse=True)
def _reset_probe_state(request):
    if "probe_stack" not in request.fixturenames:
        return
    _, _, _, _, _, state = request.getfixturevalue("probe_stack")
    state["ctx_mode"] = "ok"
    state["wf_mode"] = "ok"
    state["mdl_mode"] = "ok"


def _assert_clean_db(db):
    with db.tx() as c:
        assert c.scalar(select(func.count()).select_from(drafts)) == 0
        assert c.scalar(select(func.count()).select_from(sessions)) == 0


# ---------------------------------------------------------------------------
# 1. Black-box subprocess success test (stdin CRLF, sanitized JSON, zero writes)
# ---------------------------------------------------------------------------

def test_qa_a16_subprocess_rain002_success_sanitized_and_readonly(probe_stack):
    be_port, sim_port, mdl_port, secret, db, _ = probe_stack
    proc = subprocess.run(
        [
            sys.executable, "-B", "-m", "agent.probe",
            "--username", "qa_agent",
            "--run-id", "RAIN-002",
            "--incident-id", "INC-02",
            "--mode", "local",
            "--backend-port", str(be_port),
            "--simulator-port", str(sim_port),
            "--model-port", str(mdl_port),
        ],
        input=secret + "\r\n",
        text=True,
        capture_output=True,
        cwd=str(REPO_ROOT),
        timeout=15,
    )
    assert proc.returncode == probe.EXIT_OK, proc.stdout + proc.stderr
    combined = proc.stdout + proc.stderr
    assert secret not in combined
    assert "access_token" not in combined
    assert "Authorization" not in combined
    assert "Bearer " not in combined

    data = json.loads(proc.stdout)
    assert data["status"] == "ok"
    assert data["read_only"] is True
    assert data["draft_submitted"] is False
    assert data["commands_issued"] is False
    assert data["scope"] == {"run_id": "RAIN-002", "incident_id": "INC-02"}
    assert data["backend"]["event_count"] == 2
    assert set(data["backend"]["event_ids"]) == {"EV-201", "EV-202"}
    assert data["backend"]["all_devices_verified"] is True
    assert data["sw04_registered"] is False
    assert data["sw04_in_context"] is False
    assert len(data["model"]) == 1
    assert data["model"][0]["event_id"] == "EV-201"
    assert data["model"][0]["cause"] == "UNKNOWN"
    assert data["model"][0]["confidence"] == 0.42
    assert data["model"][0]["identity_verified"] is True
    assert data["model"][0]["is_mock"] is True
    assert data["skipped_waveforms"] == [{"source_id": "sim-01", "event_id": "EV-202", "status": "SKIPPED"}]

    _assert_clean_db(db)


# ---------------------------------------------------------------------------
# 2. Failure counterexamples: never fake success, never leak secrets, zero writes
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_stdin", ["", "\n", "   \r\n"])
def test_qa_a16_empty_or_whitespace_stdin_fails_input_error(bad_stdin, capsys):
    rc = probe.main(["--username", "qa_agent"], stdin=io.StringIO(bad_stdin))
    out = capsys.readouterr().out
    assert rc == probe.EXIT_INPUT_ERROR
    body = json.loads(out)
    assert body["status"] == "error"
    assert body["stage"] == "input"
    assert body["draft_submitted"] is False
    assert body["commands_issued"] is False


@pytest.mark.parametrize("bad_args", [
    ["--run-id", ".."],
    ["--incident-id", "INC/02"],
    ["--mode", "remote"],
    ["--backend-port", "0"],
    ["--mode", "compose", "--backend-port", "8001"],
])
def test_qa_a16_invalid_cli_inputs_fail_before_network(bad_args, capsys):
    pw = "QA_SYNTH_NEVER_LEAK_INPUT"
    rc = probe.main(["--username", "qa_agent", *bad_args], stdin=io.StringIO(pw + "\n"))
    captured = capsys.readouterr()
    assert rc == probe.EXIT_INPUT_ERROR
    assert pw not in captured.out + captured.err
    assert json.loads(captured.out)["status"] == "error"


@pytest.mark.parametrize("user,pw_override,incident_id", [
    ("qa_agent", "WRONG_SECRET_PW_999", "INC-02"),
    ("qa_viewer", None, "INC-02"),
    ("qa_operator", None, "INC-02"),
    ("qa_simulator", None, "INC-02"),
    ("qa_admin", None, "INC-02"),
    ("qa_agent", None, "INC-ABSENT"),
])
def test_qa_a16_backend_auth_rbac_and_404_never_fake_success_or_leak(
    probe_stack, capsys, user, pw_override, incident_id
):
    be_port, sim_port, mdl_port, secret, db, _ = probe_stack
    pw = secret if pw_override is None else pw_override
    rc = probe.main(
        [
            "--username", user,
            "--run-id", "RAIN-002",
            "--incident-id", incident_id,
            "--mode", "local",
            "--backend-port", str(be_port),
            "--simulator-port", str(sim_port),
            "--model-port", str(mdl_port),
        ],
        stdin=io.StringIO(pw + "\n"),
    )
    captured = capsys.readouterr()
    assert rc == probe.EXIT_BACKEND_ERROR
    assert pw not in captured.out + captured.err
    assert secret not in captured.out + captured.err
    body = json.loads(captured.out)
    assert body["status"] == "error"
    assert body["stage"] == "backend"
    assert body["draft_submitted"] is False
    _assert_clean_db(db)


@pytest.mark.parametrize("fault_key,fault_val,expected_rc,expected_stage,secret_marker", [
    ("ctx_mode", "404", probe.EXIT_SIMULATOR_ERROR, "simulator", "QA-SECRET-CTX-404"),
    ("ctx_mode", "wrong_incident", probe.EXIT_SIMULATOR_ERROR, "simulator", ""),
    ("ctx_mode", "timeout", probe.EXIT_SIMULATOR_ERROR, "simulator", ""),
    ("wf_mode", "404", probe.EXIT_SIMULATOR_ERROR, "simulator", "QA-SECRET-WF-404"),
    ("wf_mode", "wrong_event", probe.EXIT_SIMULATOR_ERROR, "simulator", ""),
    ("mdl_mode", "timeout", probe.EXIT_MODEL_ERROR, "model", ""),
    ("mdl_mode", "500", probe.EXIT_MODEL_ERROR, "model", "QA-SECRET-MDL-500"),
    ("mdl_mode", "bad_sum", probe.EXIT_MODEL_ERROR, "model", ""),
])
def test_qa_a16_simulator_and_model_faults_fail_explicitly_without_leak(
    probe_stack, capsys, fault_key, fault_val, expected_rc, expected_stage, secret_marker
):
    be_port, sim_port, mdl_port, secret, db, state = probe_stack
    state[fault_key] = fault_val
    rc = probe.main(
        [
            "--username", "qa_agent",
            "--run-id", "RAIN-002",
            "--incident-id", "INC-02",
            "--mode", "local",
            "--backend-port", str(be_port),
            "--simulator-port", str(sim_port),
            "--model-port", str(mdl_port),
            "--timeout", "0.08",
        ],
        stdin=io.StringIO(secret + "\n"),
    )
    captured = capsys.readouterr()
    assert rc == expected_rc
    assert secret not in captured.out + captured.err
    if secret_marker:
        assert secret_marker not in captured.out + captured.err
    body = json.loads(captured.out)
    assert body["status"] == "error"
    assert body["stage"] == expected_stage
    assert body["draft_submitted"] is False
    _assert_clean_db(db)


# ---------------------------------------------------------------------------
# 3. Compose mode interception (zero real network)
# ---------------------------------------------------------------------------

def test_qa_a16_compose_mode_routes_to_contract_services_without_network(monkeypatch):
    monkeypatch.setenv(ENV_NETWORK_MODE, "compose")
    seen = []
    ev1 = dict(example("event"), device_verified=True)
    ev2 = dict(example("water"), device_verified=True)
    reg = example("register")

    def handler(request):
        seen.append((request.method, str(request.url)))
        p = request.url.path
        if p == "/api/v1/auth/login":
            return httpx.Response(200, json={"role": "agent", "token_type": "bearer", "access_token": "tok_cmp_1"})
        if p == "/api/v1/auth/me":
            return httpx.Response(200, json={"username": "qa_agent", "role": "agent"})
        if p == "/api/v1/auth/logout":
            return httpx.Response(204)
        if p == "/api/v1/runs/RAIN-002/incidents/INC-02":
            return httpx.Response(200, json={"run_id": "RAIN-002", "incident_id": "INC-02", "event_count": 2})
        if p == "/api/v1/runs/RAIN-002/incidents/INC-02/events":
            return httpx.Response(200, json={"total": 2, "items": [ev1, ev2]})
        if p == "/api/v1/runs/RAIN-002/devices":
            return httpx.Response(200, json={"total": len(reg["devices"]), "items": reg["devices"]})
        if p == "/api/v1/runs/RAIN-002/connectivity-summary":
            return httpx.Response(200, json={"phase": "running", "source_down": False, "counts": {"ONLINE": 2}})
        if p == "/api/v1/runs/RAIN-002/context":
            return httpx.Response(200, json=example("agent-context"))
        if p == "/api/v1/runs/RAIN-002/waveforms/WAVE-02":
            return httpx.Response(200, json=example("model-request"))
        if p == "/api/v1/predict":
            return httpx.Response(200, json=mock_predict(example("model-request")))
        return httpx.Response(404)

    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))

    pw = "QA_COMPOSE_SYNTH_PW"
    rc, summary = probe.run_probe(username="qa_agent", password=pw)
    assert rc == probe.EXIT_OK
    assert summary["network_mode"] == "compose"
    assert summary["targets"] == {
        "backend": "http://backend:8000",
        "simulator": "http://simulator:8003",
        "model": "http://model:8002",
    }
    assert pw not in json.dumps(summary, ensure_ascii=False)
    assert any(u.startswith("http://backend:8000/") for _, u in seen)
    assert any(u.startswith("http://simulator:8003/") for _, u in seen)
    assert any(u == "http://model:8002/api/v1/predict" for _, u in seen)
    # Strictly read-only: no POST /drafts or /decisions or /trials
    assert all(not u.endswith(("/drafts", "/decisions", "/trials")) for _, u in seen)


# ---------------------------------------------------------------------------
# 4. Delivery risk static checks: permissions, portability, Dockerfile sync
# ---------------------------------------------------------------------------

def test_qa_a16_probe_static_permissions_portability_and_docker_packaging():
    src = (AGENT_DIR / "probe.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    imported_names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                imported_names.add(a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_names.add(node.module.split(".")[0])
            for a in node.names:
                imported_names.add(a.name)

    # Must NOT import write/submit/demo/DB/MQTT primitives
    forbidden = {
        "agent_draft_session", "submit_draft", "submit_report",
        "example", "mock_case", "demo_inputs",
        "sqlalchemy", "sqlite3", "psycopg", "paho",
    }
    assert imported_names.isdisjoint(forbidden)
    assert "--password" not in src

    # Dockerfile and .dockerignore both package probe.py cleanly
    dockerfile = (AGENT_DIR / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (AGENT_DIR / ".dockerignore").read_text(encoding="utf-8")
    assert "probe.py" in dockerfile
    assert "!probe.py" in dockerignore
    assert "USER 10001" in dockerfile
