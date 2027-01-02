"""A05 & A06: local simulator context & /trials HTTP integration with investigate_sources.

Uses real local FastAPI backend (temporary SQLite) and a separate local loopback
simulator HTTP stub on 127.0.0.1 random ports. Local synthetic test doubles only;
not cross-team acceptance.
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
from fastapi.responses import JSONResponse

from auth import create_account
from main import make_app
from models import EVENT, HEART, Registration
from storage import Store
from agent.backend import agent_session
from agent.main import demo_inputs, example, investigate_sources, mock_case, mock_trials
from agent.simulator import SimulatorError, simulator_session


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
def env():
    now_ts = datetime.fromisoformat(demo_inputs()["now"]).timestamp()
    secret = secrets.token_urlsafe(32)

    sim_state = {
        "contexts": {},
        "calls": [],
        "drift_on_trial": False,
        "fail_context_times": 0,
        "trial_mode": "ok",
        "context_override": None,
    }

    sim_app = FastAPI()

    @sim_app.get("/api/v1/runs/{run_id}/context")
    def sim_context(run_id: str):
        sim_state["calls"].append(("GET", f"/api/v1/runs/{run_id}/context"))
        if sim_state["fail_context_times"] > 0:
            sim_state["fail_context_times"] -= 1
            time.sleep(0.25)
        if sim_state["context_override"] is not None:
            override = sim_state["context_override"]
            if isinstance(override, tuple):
                return JSONResponse(status_code=override[0], content=override[1])
            return override
        ctx = sim_state["contexts"].get(run_id)
        if ctx is None:
            raise HTTPException(404, "UNKNOWN_RUN")
        return deepcopy(ctx)

    @sim_app.post("/api/v1/trials")
    def sim_trials(req: dict):
        sim_state["calls"].append(("POST", "/api/v1/trials"))
        mode = sim_state["trial_mode"]
        if mode == "timeout":
            time.sleep(0.25)
        elif mode == "500":
            raise HTTPException(500, "private-sim-error")
        elif mode == "wrong_version":
            res = mock_trials(req)
            res["state_version"] = req["state_version"] - 1
            return res
        elif mode == "wrong_request_id":
            res = mock_trials(req)
            res["request_id"] = "REQ-OTHER"
            return res
        ctx = sim_state["contexts"].get(req["run_id"])
        sw03 = ctx["switches"].get("SW-03") if ctx else None
        if sim_state["drift_on_trial"] and ctx is not None:
            ctx["state_version"] += 1
        return mock_trials(req, sw03=sw03)

    with TemporaryDirectory() as folder:
        db = Store(f"sqlite:///{folder}/a05_a06.db", lambda: now_ts)
        be_srv, be_thr, be_sock, be_port = _start_server(make_app(db, mqtt_enabled=False))
        sim_srv, sim_thr, sim_sock, sim_port = _start_server(sim_app)
        try:
            with db.tx() as c:
                create_account(c, "agent", "agent", secret)

            # 1. Seed S2 DRY
            dry_ctx, dry_events = mock_case(False)
            dry_reg = dict(example("register"), run_id=dry_ctx["run_id"],
                           devices=demo_inputs(False)["devices"]["items"])
            _seed_run(db, dry_reg, dry_events)
            sim_state["contexts"][dry_ctx["run_id"]] = deepcopy(dry_ctx)

            # 2. Seed S2 FLOOD
            flood_ctx, flood_events = mock_case(True)
            flood_reg = dict(example("register"), run_id=flood_ctx["run_id"],
                             devices=demo_inputs(True)["devices"]["items"])
            _seed_run(db, flood_reg, flood_events)
            sim_state["contexts"][flood_ctx["run_id"]] = deepcopy(flood_ctx)

            # 3. Seed RAIN-002 (5 devices, NO SW-04!)
            _seed_run(db, example("register"), [example("event"), example("water")])
            sim_state["contexts"]["RAIN-002"] = example("agent-context")

            yield be_port, sim_port, secret, sim_state
        finally:
            _stop_server(sim_srv, sim_thr, sim_sock)
            _stop_server(be_srv, be_thr, be_sock)


@pytest.fixture(autouse=True)
def reset_sim(env):
    _, _, _, sim_state = env
    sim_state["calls"].clear()
    sim_state["drift_on_trial"] = False
    sim_state["fail_context_times"] = 0
    sim_state["trial_mode"] = "ok"
    sim_state["context_override"] = None
    dry_ctx, _ = mock_case(False)
    flood_ctx, _ = mock_case(True)
    sim_state["contexts"][dry_ctx["run_id"]] = deepcopy(dry_ctx)
    sim_state["contexts"][flood_ctx["run_id"]] = deepcopy(flood_ctx)
    sim_state["contexts"]["RAIN-002"] = example("agent-context")


def test_a05_a06_s2_dry_review(env):
    be_port, sim_port, secret, sim_state = env
    data = demo_inputs(False)
    with agent_session("agent", secret, port=be_port) as backend_get, \
            simulator_session(port=sim_port) as sim:
        report = investigate_sources(
            backend_get, sim.get, sim.trial,
            run_id=data["run_id"], incident_id=data["incident_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
    assert report["outcome"] == "REVIEW", report["summary"]
    assert report["draft"]["recommended_id"] == "P1"
    assert report["draft"]["state_version"] == 11
    assert sim_state["calls"] == [
        ("GET", "/api/v1/runs/MOCK-S2-DRY/context"),
        ("POST", "/api/v1/trials"),
        ("GET", "/api/v1/runs/MOCK-S2-DRY/context"),
    ]


def test_a05_a06_s2_flood_no_feasible_plan(env):
    be_port, sim_port, secret, _ = env
    data = demo_inputs(True)
    with agent_session("agent", secret, port=be_port) as backend_get, \
            simulator_session(port=sim_port) as sim:
        report = investigate_sources(
            backend_get, sim.get, sim.trial,
            run_id=data["run_id"], incident_id=data["incident_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
    assert report["outcome"] == "NO_FEASIBLE_PLAN", report["summary"]
    assert report["draft"]["recommended_id"] is None
    assert all(not p["steps"] and p["check"] is None for p in report["draft"]["plans"])


def test_a05_no_fabricate_sw04_on_rain002(env):
    """RAIN-002 has 5 devices without SW-04; Agent must NOT fabricate SW-04."""
    be_port, sim_port, secret, sim_state = env
    with agent_session("agent", secret, port=be_port) as backend_get, \
            simulator_session(port=sim_port) as sim:
        ctx = sim.get_context("RAIN-002", incident_id="INC-02")
        assert "SW-04" not in ctx["switches"]
        report = investigate_sources(
            backend_get, sim.get, sim.trial,
            run_id="RAIN-002", incident_id="INC-02",
            section="S2", trial_section="S2", required_kw=60, now=demo_inputs()["now"],
        )
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None
    # Must stop before calling /trials because SW-04 is absent
    assert all(path != "/api/v1/trials" for _, path in sim_state["calls"])


def test_a06_snapshot_drift_during_trial_becomes_manual(env):
    be_port, sim_port, secret, sim_state = env
    sim_state["drift_on_trial"] = True
    data = demo_inputs(False)
    with agent_session("agent", secret, port=be_port) as backend_get, \
            simulator_session(port=sim_port) as sim:
        report = investigate_sources(
            backend_get, sim.get, sim.trial,
            run_id=data["run_id"], incident_id=data["incident_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None


def test_a05_incident_and_run_mismatch(env):
    be_port, sim_port, secret, sim_state = env
    data = demo_inputs(False)
    # 1. Context incident_id mismatch -> MANUAL before trial
    sim_state["contexts"][data["run_id"]]["incident_id"] = "INC-OTHER"
    with agent_session("agent", secret, port=be_port) as backend_get, \
            simulator_session(port=sim_port) as sim:
        report = investigate_sources(
            backend_get, sim.get, sim.trial,
            run_id=data["run_id"], incident_id=data["incident_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None

    # 2. Context run_id mismatch -> SimulatorError -> MANUAL
    bad_ctx = deepcopy(data["context"])
    bad_ctx["run_id"] = "OTHER-RUN"
    sim_state["context_override"] = bad_ctx
    with simulator_session(port=sim_port) as sim:
        with pytest.raises(SimulatorError, match="批次"):
            sim.get_context(data["run_id"])


def test_a05_get_retries_on_transient_timeout_and_a06_no_blind_retry(env):
    be_port, sim_port, secret, sim_state = env
    data = demo_inputs(False)

    # Transient timeout on 1st GET /context succeeds on 2nd attempt
    sim_state["fail_context_times"] = 1
    with agent_session("agent", secret, port=be_port) as backend_get, \
            simulator_session(port=sim_port, timeout=0.1, retries=2, backoff=0.01) as sim:
        report = investigate_sources(
            backend_get, sim.get, sim.trial,
            run_id=data["run_id"], incident_id=data["incident_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
    assert report["outcome"] == "REVIEW"

    # POST /trials timeout MUST NOT retry blindly (only 1 POST attempt)
    sim_state["calls"].clear()
    sim_state["trial_mode"] = "timeout"
    with agent_session("agent", secret, port=be_port) as backend_get, \
            simulator_session(port=sim_port, timeout=0.1, retries=2, backoff=0.01) as sim:
        report = investigate_sources(
            backend_get, sim.get, sim.trial,
            run_id=data["run_id"], incident_id=data["incident_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None
    trial_posts = [c for c in sim_state["calls"] if c == ("POST", "/api/v1/trials")]
    assert len(trial_posts) == 1


@pytest.mark.parametrize("trial_mode", ["500", "wrong_version", "wrong_request_id"])
def test_a06_trial_failures_become_manual_without_leak(env, trial_mode):
    be_port, sim_port, secret, sim_state = env
    sim_state["trial_mode"] = trial_mode
    data = demo_inputs(False)
    with agent_session("agent", secret, port=be_port) as backend_get, \
            simulator_session(port=sim_port) as sim:
        report = investigate_sources(
            backend_get, sim.get, sim.trial,
            run_id=data["run_id"], incident_id=data["incident_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None
    assert "private-sim-error" not in json.dumps(report, ensure_ascii=False)
    trial_posts = [c for c in sim_state["calls"] if c == ("POST", "/api/v1/trials")]
    assert len(trial_posts) == 1  # No duplicate POST /trials on error


def test_a05_a06_exact_080m_threshold_blocks_sw03_over_http(env):
    """Exact 0.80m water level (even if blocked_devices is empty) must exclude SW-03."""
    be_port, sim_port, secret, sim_state = env
    data = demo_inputs(False)
    # Seed a dedicated 0.80m run via existing simulator stub + backend?
    # Use MOCK-S2-FLOOD adjusted to 0.80m? Backend already has 0.82m for FLOOD.
    # Instead verify simulator context 0.80m + matching backend events via isolated temp DB.
    now_ts = datetime.fromisoformat(data["now"]).timestamp()
    ctx, events = mock_case(True)
    ctx["run_id"] = "MOCK-S2-080"
    ctx["incident_id"] = "INC-S2-080"
    ctx["water_m"] = 0.80
    ctx["blocked_devices"] = []
    for ev in events:
        ev["run_id"] = ctx["run_id"]
        ev["incident_id"] = ctx["incident_id"]
    events[1]["measurements"]["water_m"] = 0.80
    sim_state["contexts"][ctx["run_id"]] = deepcopy(ctx)

    with TemporaryDirectory() as folder:
        db = Store(f"sqlite:///{folder}/a05_080.db", lambda: now_ts)
        be_srv, be_thr, be_sock, local_be_port = _start_server(make_app(db, mqtt_enabled=False))
        try:
            with db.tx() as c:
                create_account(c, "agent", "agent", secret)
            reg = dict(example("register"), run_id=ctx["run_id"],
                       devices=demo_inputs(True)["devices"]["items"])
            _seed_run(db, reg, events)
            with agent_session("agent", secret, port=local_be_port) as backend_get, \
                    simulator_session(port=sim_port) as sim:
                report = investigate_sources(
                    backend_get, sim.get, sim.trial,
                    run_id=ctx["run_id"], incident_id=ctx["incident_id"],
                    section="S2", trial_section="S2", required_kw=60, now=data["now"],
                )
        finally:
            _stop_server(be_srv, be_thr, be_sock)
    assert report["outcome"] == "NO_FEASIBLE_PLAN", report["summary"]
    assert report["draft"]["recommended_id"] is None
    assert all(not p["steps"] and p["check"] is None for p in report["draft"]["plans"])


@pytest.mark.parametrize("bad_backoff", [-0.1, float("nan"), float("inf"), float("-inf"), True, "0.1"])
def test_a11_simulator_rejects_invalid_backoff(bad_backoff):
    with pytest.raises(SimulatorError, match="退避時間"):
        with simulator_session(port=8003, backoff=bad_backoff):
            pytest.fail("invalid backoff should be rejected")


@pytest.mark.parametrize("fault", ["redirect", "invalid_json", "connect_error", "protocol_error"])
def test_a11_simulator_redirect_and_invalid_json_become_manual(monkeypatch, fault):
    data = demo_inputs(False)

    def respond(request):
        if fault == "redirect":
            return httpx.Response(307, headers={"location": "/private-redirect"})
        if fault == "connect_error":
            raise httpx.ConnectError("private-connect-target")
        if fault == "protocol_error":
            raise httpx.RemoteProtocolError("private-protocol-detail")
        return httpx.Response(200, content=b"not-json-private-body")

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(respond), **kw),
    )
    with simulator_session(port=8003, retries=0) as sim:
        with pytest.raises(SimulatorError) as exc:
            sim.get_context(data["run_id"])
    assert "private" not in str(exc.value)


def test_a06_zero_restoration_no_check_plan_stays_conservative_manual():
    """Conservative policy: passed plan with 0 restored_users, 0 critical_sites, check=None is NOT recommended."""
    from agent.main import investigate

    data = demo_inputs(False)

    def zero_restore_trial(req):
        res = mock_trials(req)
        res["plans"][0].update(
            passed=True,
            steps=[{"device_id": "SW-03", "target": "OPEN"}],
            check=None,
            restored_users=0,
            critical_sites=0,
            peak_load_pct=0,
            reason="僅隔離無復電負載",
        )
        return res

    report = investigate(data, zero_restore_trial)
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None


def test_a05_rejects_extra_fields_and_bad_paths(env):
    _, sim_port, _, sim_state = env
    bad = deepcopy(example("agent-context"))
    bad["extra"] = 1
    sim_state["context_override"] = bad
    with simulator_session(port=sim_port) as sim:
        with pytest.raises(SimulatorError, match="契約不符"):
            sim.get_context("RAIN-002")
        for bad_path in ("//other/context", "/api/v1/runs/../context", "/api/v1/runs/RAIN-002/other"):
            with pytest.raises(SimulatorError, match="無效"):
                sim.get(bad_path)
