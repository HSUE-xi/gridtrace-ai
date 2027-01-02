"""A16: Synthetic local tests for python -m agent.probe, Compose targets, and Dockerfile updates.

Uses isolated local 127.0.0.1 random ports, temporary SQLite, and MockTransport.
Does NOT run Docker, pull images, read real secrets/.env, or touch external networks.
"""
import ast
import io
import json
import re
import secrets
import socket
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
from agent import app as agent_app_mod
from agent import probe
from agent.main import demo_inputs, example
from agent.network import ENV_NETWORK_MODE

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


@pytest.fixture()
def rain_stack():
    now_ts = datetime.fromisoformat(demo_inputs()["now"]).timestamp()
    secret = secrets.token_urlsafe(32)
    state = {"sim_mode": "ok", "wf_mode": "ok", "model_mode": "ok"}

    sim_app = FastAPI()
    mdl_app = FastAPI()

    @sim_app.get("/api/v1/runs/{run_id}/context")
    def sim_context(run_id: str):
        if state["sim_mode"] == "404" or run_id != "RAIN-002":
            raise HTTPException(404, "UNKNOWN_RUN")
        return example("agent-context")

    @sim_app.get("/api/v1/runs/{run_id}/waveforms/{waveform_ref}")
    def sim_waveform(run_id: str, waveform_ref: str):
        if state["wf_mode"] == "404" or run_id != "RAIN-002" or waveform_ref != "WAVE-02":
            raise HTTPException(404, "UNKNOWN_WAVEFORM")
        wf = example("model-request")
        if state["wf_mode"] == "mismatch":
            wf["event_id"] = "EV-WRONG"
        return wf

    @mdl_app.post("/api/v1/predict")
    def mdl_predict(req: dict):
        if state["model_mode"] == "500":
            raise HTTPException(500, "private-model-err")
        res = example("model-result")
        if state["model_mode"] == "mismatch":
            res["event_id"] = "EV-OTHER"
        return res

    with TemporaryDirectory() as folder:
        db = Store(f"sqlite:///{folder}/a16_probe.db", lambda: now_ts)
        be_srv, be_thr, be_sock, be_port = _start_server(make_app(db, mqtt_enabled=False))
        sim_srv, sim_thr, sim_sock, sim_port = _start_server(sim_app)
        mdl_srv, mdl_thr, mdl_sock, mdl_port = _start_server(mdl_app)
        try:
            with db.tx() as c:
                create_account(c, "agent", "agent", secret)
                create_account(c, "viewer", "viewer", secret)
            reg = example("register")
            db.register("RAIN-002", Registration(**reg))
            for ev in (example("event"), example("water")):
                assert db.ingest(EVENT, json.dumps(ev).encode()) == "created"
            hb = dict(example("heartbeat"), run_id="RAIN-002")
            assert db.ingest(HEART, json.dumps(hb).encode()) == "heartbeat"
            yield be_port, sim_port, mdl_port, secret, db, state
        finally:
            _stop_server(mdl_srv, mdl_thr, mdl_sock)
            _stop_server(sim_srv, sim_thr, sim_sock)
            _stop_server(be_srv, be_thr, be_sock)


def test_a16_probe_rain002_loopback_ok_readonly_and_deidentified(rain_stack, capsys, monkeypatch):
    be_port, sim_port, mdl_port, secret, db, _ = rain_stack
    monkeypatch.delenv(ENV_NETWORK_MODE, raising=False)

    code = probe.main(
        argv=[
            "--username", "agent",
            "--run-id", "RAIN-002",
            "--incident-id", "INC-02",
            "--backend-port", str(be_port),
            "--simulator-port", str(sim_port),
            "--model-port", str(mdl_port),
        ],
        stdin=io.StringIO(secret + "\n"),
    )
    out = capsys.readouterr()
    assert code == probe.EXIT_OK
    assert secret not in out.out + out.err
    assert "access_token" not in out.out

    data = json.loads(out.out)
    assert data["status"] == "ok"
    assert data["exit_code"] == 0
    assert data["read_only"] is True
    assert data["draft_submitted"] is False
    assert data["commands_issued"] is False
    assert data["scope"] == {"run_id": "RAIN-002", "incident_id": "INC-02"}
    assert data["backend"]["event_count"] == 2
    assert set(data["backend"]["event_ids"]) == {"EV-201", "EV-202"}
    assert data["backend"]["all_devices_verified"] is True
    assert data["backend"]["registered_device_count"] == 5
    assert data["simulator"]["state_version"] == 11
    assert data["simulator"]["water_m"] == 0.82
    assert data["sw04_registered"] is False
    assert data["sw04_in_context"] is False

    assert len(data["model"]) == 1
    m = data["model"][0]
    assert m["event_id"] == "EV-201"
    assert m["waveform_ref"] == "WAVE-02"
    assert m["model_version"] == "mock-01"
    assert m["cause"] == "UNKNOWN"
    assert m["confidence"] == 0.42
    assert m["identity_verified"] is True
    assert m["is_mock"] is True

    lims = "\n".join(data["limitations"])
    assert "mock" in lims.lower()
    assert "SW-04" in lims

    with db.tx() as c:
        assert c.scalar(select(func.count()).select_from(sessions)) == 0
        assert c.scalar(select(func.count()).select_from(drafts)) == 0


def test_a16_probe_compose_mode_uses_contract_service_names(monkeypatch, capsys):
    monkeypatch.setenv(ENV_NETWORK_MODE, "compose")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    seen_urls = []
    seen_kwargs = []
    orig_client = httpx.Client

    events = [dict(example("event"), device_verified=True), dict(example("water"), device_verified=True)]
    reg = example("register")

    def handler(request):
        seen_urls.append(str(request.url))
        p = request.url.path
        if p == "/api/v1/auth/login":
            return httpx.Response(200, json={"role": "agent", "token_type": "bearer", "access_token": "tok_a16"})
        if p == "/api/v1/auth/me":
            return httpx.Response(200, json={"username": "agent", "role": "agent"})
        if p == "/api/v1/auth/logout":
            return httpx.Response(204)
        if p == "/api/v1/runs/RAIN-002/incidents/INC-02":
            return httpx.Response(200, json={"run_id": "RAIN-002", "incident_id": "INC-02", "event_count": 2})
        if p == "/api/v1/runs/RAIN-002/incidents/INC-02/events":
            return httpx.Response(200, json={"items": events, "total": 2})
        if p == "/api/v1/runs/RAIN-002/devices":
            return httpx.Response(200, json={"items": reg["devices"], "total": len(reg["devices"])})
        if p == "/api/v1/runs/RAIN-002/connectivity-summary":
            return httpx.Response(200, json={"phase": "running", "source_down": False})
        if p == "/api/v1/runs/RAIN-002/context":
            return httpx.Response(200, json=example("agent-context"))
        if p == "/api/v1/runs/RAIN-002/waveforms/WAVE-02":
            return httpx.Response(200, json=example("model-request"))
        if p == "/api/v1/predict":
            return httpx.Response(200, json=example("model-result"))
        return httpx.Response(404)

    def wrapped(**kw):
        seen_kwargs.append(dict(kw))
        return orig_client(transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(httpx, "Client", wrapped)

    code = probe.main(argv=["--username", "agent"], stdin=io.StringIO("synthetic-pw-123\n"))
    out = capsys.readouterr()
    assert code == probe.EXIT_OK
    assert "synthetic-pw-123" not in out.out
    assert "tok_a16" not in out.out
    summary = json.loads(out.out)
    assert summary["network_mode"] == "compose"
    assert summary["targets"] == {
        "backend": "http://backend:8000",
        "simulator": "http://simulator:8003",
        "model": "http://model:8002",
    }
    assert any(u.startswith("http://backend:8000/") for u in seen_urls)
    assert any(u.startswith("http://simulator:8003/") for u in seen_urls)
    assert any(u == "http://model:8002/api/v1/predict" for u in seen_urls)
    assert all(kw["trust_env"] is False and kw["follow_redirects"] is False for kw in seen_kwargs)


def test_a16_probe_explicit_error_exit_codes(rain_stack, capsys, monkeypatch):
    be_port, sim_port, mdl_port, secret, db, state = rain_stack
    monkeypatch.delenv(ENV_NETWORK_MODE, raising=False)
    base_args = [
        "--run-id", "RAIN-002", "--incident-id", "INC-02",
        "--backend-port", str(be_port),
        "--simulator-port", str(sim_port),
        "--model-port", str(mdl_port),
    ]

    # 1. Empty stdin password or interactive TTY stdin -> EXIT_INPUT_ERROR (2)
    assert probe.main(argv=base_args, stdin=io.StringIO("\n")) == probe.EXIT_INPUT_ERROR
    assert json.loads(capsys.readouterr().out)["exit_code"] == 2

    class _FakeTTY:
        def isatty(self):
            return True

        def readline(self):
            pytest.fail("TTY stdin must be rejected before readline")

    assert probe.main(argv=base_args, stdin=_FakeTTY()) == probe.EXIT_INPUT_ERROR
    tty_out = json.loads(capsys.readouterr().out)
    assert tty_out["exit_code"] == 2
    assert "互動終端機" in tty_out["error"]

    # 2. Wrong password / non-agent role -> EXIT_BACKEND_ERROR (3)
    assert probe.main(argv=["--username", "agent", *base_args], stdin=io.StringIO("wrong-pw\n")) == probe.EXIT_BACKEND_ERROR
    out_be = capsys.readouterr().out
    assert "wrong-pw" not in out_be and json.loads(out_be)["exit_code"] == 3

    assert probe.main(argv=["--username", "viewer", *base_args], stdin=io.StringIO(secret + "\n")) == probe.EXIT_BACKEND_ERROR
    assert secret not in capsys.readouterr().out

    # 3. Simulator context 404 or waveform mismatch -> EXIT_SIMULATOR_ERROR (4)
    state["sim_mode"] = "404"
    assert probe.main(argv=["--username", "agent", *base_args], stdin=io.StringIO(secret + "\n")) == probe.EXIT_SIMULATOR_ERROR
    assert json.loads(capsys.readouterr().out)["exit_code"] == 4
    state["sim_mode"] = "ok"

    state["wf_mode"] = "mismatch"
    assert probe.main(argv=["--username", "agent", *base_args], stdin=io.StringIO(secret + "\n")) == probe.EXIT_SIMULATOR_ERROR
    assert json.loads(capsys.readouterr().out)["exit_code"] == 4
    state["wf_mode"] = "ok"

    # 4. Model 500 or identity mismatch -> EXIT_MODEL_ERROR (5)
    state["model_mode"] = "500"
    assert probe.main(argv=["--username", "agent", *base_args], stdin=io.StringIO(secret + "\n")) == probe.EXIT_MODEL_ERROR
    out_m = capsys.readouterr().out
    assert "private-model-err" not in out_m and json.loads(out_m)["exit_code"] == 5

    state["model_mode"] = "mismatch"
    assert probe.main(argv=["--username", "agent", *base_args], stdin=io.StringIO(secret + "\n")) == probe.EXIT_MODEL_ERROR
    assert json.loads(capsys.readouterr().out)["exit_code"] == 5

    with db.tx() as c:
        assert c.scalar(select(func.count()).select_from(sessions)) == 0


def test_a16_no_examples_dependency_no_new_endpoints_and_packaging_alignment():
    # 1. probe.py has no dependency on examples/
    src = (AGENT_DIR / "probe.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and "example" in node.module:
            pytest.fail("probe.py must not import examples")
        if isinstance(node, ast.Name) and node.id in ("example", "EXAMPLES"):
            pytest.fail("probe.py must not depend on examples")

    # 2. agent/app.py still exposes ONLY GET /health
    routes = [(r.path, sorted(r.methods)) for r in agent_app_mod.make_app().routes if hasattr(r, "methods")]
    assert routes == [("/health", ["GET"])]

    # 3. Dockerfile & .dockerignore include probe.py and share python:3.12-slim-bookworm
    dockerfile = (AGENT_DIR / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (AGENT_DIR / ".dockerignore").read_text(encoding="utf-8")
    readme = (AGENT_DIR / "README.md").read_text(encoding="utf-8")

    assert "FROM python:3.12-slim-bookworm" in dockerfile
    assert "probe.py" in dockerfile
    assert "!probe.py" in dockerignore
    assert re.search(r"^USER\s+10001\s*$", dockerfile, re.MULTILINE)
    assert "./agent" in readme and "python -B -m agent.probe" in readme and "SW-04" in readme
