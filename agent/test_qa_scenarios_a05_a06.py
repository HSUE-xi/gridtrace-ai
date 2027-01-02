"""Independent QA contract counterexamples for A05 & A06.

Tests existing investigate_sources with injectable synthetic services AND local
loopback FastAPI backend + agent.simulator.simulator_session (temporary SQLite,
127.0.0.1 random ports). Verifies fail-to-human (MANUAL) and zero submission on
every failure mode.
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
from sqlalchemy import func, select

from auth import create_account, sessions
from main import make_app
from models import EVENT, HEART, Registration
from phase3 import Submission
from storage import Store, drafts
from agent.backend import BackendError, agent_session
from agent.main import (
    demo_inputs,
    example,
    explanation_prompt,
    investigate_sources,
    mock_case,
    mock_trials,
)
from agent.simulator import SimulatorError, simulator_session


# ---------------------------------------------------------------------------
# Injectable synthetic source harness (pure in-memory, zero network)
# ---------------------------------------------------------------------------

class SyntheticSources:
    """Injectable backend_get, simulator_get, trial, and submit gate spy."""

    def __init__(self, flood=False):
        self.data = demo_inputs(flood)
        self.base = "/api/v1/runs/" + self.data["run_id"]
        self.pages = {
            self.base + "/devices": "devices",
            f"{self.base}/incidents/{self.data['incident_id']}/events": "incident",
            self.base + "/device-status": "statuses",
            self.base + "/connectivity-summary": "connectivity",
            "/api/v1/events": "history",
        }
        self.sim_calls = 0
        self.trial_calls = 0
        self.submitted = []
        self.on_backend = None
        self.on_sim = None
        self.on_trial = None

    def backend_get(self, path, **query):
        if self.on_backend is not None:
            override = self.on_backend(path, query)
            if override is not None:
                return override
        page = self.data[self.pages[path]]
        if not query:
            return deepcopy(page)
        start = query["offset"]
        limit = query["limit"]
        return dict(total=page["total"], items=deepcopy(page["items"][start:start + limit]))

    def simulator_get(self, path):
        self.sim_calls += 1
        assert path == self.base + "/context"
        if self.on_sim is not None:
            return self.on_sim(self.sim_calls, deepcopy(self.data["context"]))
        return deepcopy(self.data["context"])

    def trial(self, request):
        self.trial_calls += 1
        if self.on_trial is not None:
            return self.on_trial(request)
        return mock_trials(request, sw03=self.data["context"]["switches"].get("SW-03"))

    def run_with_submit_gate(self, **overrides):
        params = {
            k: self.data[k]
            for k in ("run_id", "incident_id", "section", "trial_section", "required_kw", "now")
        }
        params.update(overrides)
        report = investigate_sources(self.backend_get, self.simulator_get, self.trial, **params)
        if report["draft"] is not None:
            self.submitted.append(report["draft"])
        return report


# ---------------------------------------------------------------------------
# 1. Cross-incident & cross-run mismatch counterexamples
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("where", [
    "context_incident",
    "context_run",
    "event_incident",
    "event_run",
    "trial_run",
    "trial_incident",
    "trial_request_id",
    "trial_state_version",
])
def test_qa_cross_incident_and_run_mismatch_fails_manual_no_submit(where):
    src = SyntheticSources(flood=False)
    if where == "context_incident":
        src.data["context"]["incident_id"] = "INC-WRONG"
    elif where == "context_run":
        src.data["context"]["run_id"] = "RUN-WRONG"
    elif where == "event_incident":
        src.data["incident"]["items"][0]["incident_id"] = "INC-WRONG"
    elif where == "event_run":
        src.data["incident"]["items"][0]["run_id"] = "RUN-WRONG"
    elif where.startswith("trial_"):
        field = where.removeprefix("trial_")
        bad_val = 999 if field == "state_version" else "MISMATCH-VAL"
        src.on_trial = lambda req: dict(mock_trials(req), **{field: bad_val})

    report = src.run_with_submit_gate()
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None
    assert src.submitted == []
    if not where.startswith("trial_"):
        assert src.trial_calls == 0


# ---------------------------------------------------------------------------
# 2. Snapshot drift counterexamples (pre-trial vs post-trial context)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mutation", [
    "state_version_bump",
    "switch_sw03_flipped",
    "switch_sw04_closed",
    "blocked_device_added",
    "water_m_rose",
    "spare_capacity_dropped",
    "post_read_timeout",
])
def test_qa_snapshot_drift_after_trial_fails_manual_no_submit(mutation):
    src = SyntheticSources(flood=False)

    def sim_with_drift(call_no, ctx):
        if call_no == 2:
            if mutation == "state_version_bump":
                ctx["state_version"] += 1
            elif mutation == "switch_sw03_flipped":
                ctx["switches"]["SW-03"] = "OPEN"
            elif mutation == "switch_sw04_closed":
                ctx["switches"]["SW-04"] = "CLOSED"
            elif mutation == "blocked_device_added":
                ctx["blocked_devices"] = ["SW-03"]
            elif mutation == "water_m_rose":
                ctx["water_m"] = 0.85
            elif mutation == "spare_capacity_dropped":
                ctx["spare_capacity_kw"] = 40
            elif mutation == "post_read_timeout":
                raise TimeoutError("private-sim-timeout")
        return ctx

    src.on_sim = sim_with_drift
    report = src.run_with_submit_gate()
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None
    assert src.submitted == []
    assert src.sim_calls == 2
    assert "private-sim-timeout" not in json.dumps(report, ensure_ascii=False)


def test_qa_snapshot_drift_during_flood_also_downgrades_to_manual():
    src = SyntheticSources(flood=True)

    def sim_drift(call_no, ctx):
        if call_no == 2:
            ctx["state_version"] += 1
        return ctx

    src.on_sim = sim_drift
    report = src.run_with_submit_gate()
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None
    assert src.submitted == []


def test_qa_snapshot_observed_at_restamp_only_still_succeeds():
    src = SyntheticSources(flood=False)

    def sim_restamp(call_no, ctx):
        if call_no == 2:
            ctx["observed_at"] = "2027-01-04T02:30:04Z"
        return ctx

    src.on_sim = sim_restamp
    report = src.run_with_submit_gate()
    assert report["outcome"] == "REVIEW"
    assert report["draft"]["recommended_id"] == "P1"
    # Validate against real Phase 3 Submission Pydantic schema
    Submission(**report["draft"])


# ---------------------------------------------------------------------------
# 3. Invalid trial response counterexamples
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tamper", [
    "empty_plans",
    "too_many_plans",
    "dup_plan_id",
    "dup_trial_id",
    "extra_top_key",
    "failed_with_steps",
    "failed_with_check",
    "load_over_100",
    "load_none_when_passed",
    "load_bool",
    "load_nan",
    "voltage_low",
    "voltage_high",
    "voltage_inverted",
    "wrong_check_meter",
    "zero_restoration_passed",
    "redundant_step",
    "wrong_step_order",
    "missing_sw02_close",
    "blank_reason",
    "reason_too_long",
    "uses_blocked_switch",
])
def test_qa_invalid_trial_results_fail_manual_no_submit(tamper):
    src = SyntheticSources(flood=(tamper == "uses_blocked_switch"))

    def bad_trial(req):
        res = mock_trials(req, sw03=src.data["context"]["switches"].get("SW-03"))
        p1 = res["plans"][0]
        if tamper == "empty_plans":
            res["plans"] = []
        elif tamper == "too_many_plans":
            res["plans"] = [dict(p1, plan_id=f"P{i}", trial_id=f"T{i}") for i in range(65)]
        elif tamper == "dup_plan_id":
            res["plans"][1]["plan_id"] = p1["plan_id"]
        elif tamper == "dup_trial_id":
            res["plans"][1]["trial_id"] = p1["trial_id"]
        elif tamper == "extra_top_key":
            res["unexpected"] = True
        elif tamper == "failed_with_steps":
            res["plans"][1]["steps"] = [{"device_id": "SW-03", "target": "OPEN"}]
        elif tamper == "failed_with_check":
            res["plans"][1]["check"] = {"device_id": "MT-01", "min_voltage_v": 209, "max_voltage_v": 231}
        elif tamper == "load_over_100":
            p1["peak_load_pct"] = 100.01
        elif tamper == "load_none_when_passed":
            p1["peak_load_pct"] = None
        elif tamper == "load_bool":
            p1["peak_load_pct"] = True
        elif tamper == "load_nan":
            p1["peak_load_pct"] = float("nan")
        elif tamper == "voltage_low":
            p1["check"]["min_voltage_v"] = 208.9
        elif tamper == "voltage_high":
            p1["check"]["max_voltage_v"] = 231.1
        elif tamper == "voltage_inverted":
            p1["check"]["min_voltage_v"] = 225
            p1["check"]["max_voltage_v"] = 215
        elif tamper == "wrong_check_meter":
            p1["check"]["device_id"] = "WL-01"
        elif tamper == "zero_restoration_passed":
            p1["restored_users"] = 0
            p1["critical_sites"] = 0
        elif tamper == "redundant_step":
            p1["steps"].insert(0, {"device_id": "SW-04", "target": "OPEN"})
        elif tamper == "wrong_step_order":
            p1["steps"].reverse()
        elif tamper == "missing_sw02_close":
            p1["steps"] = [{"device_id": "SW-03", "target": "OPEN"}]
        elif tamper == "blank_reason":
            p1["reason"] = "   \t\n  "
        elif tamper == "reason_too_long":
            p1["reason"] = "x" * 2001
        elif tamper == "uses_blocked_switch":
            # Flood case where rogue trial still returns passed=True with SW-03
            dry_req = deepcopy(req)
            dry_req["excluded_devices"] = []
            rogue = mock_trials(dry_req)
            rogue["request_id"] = req["request_id"]
            return rogue
        return res

    src.on_trial = bad_trial
    report = src.run_with_submit_gate()
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None
    assert src.submitted == []


# ---------------------------------------------------------------------------
# 4. Timeout & service failure counterexamples (no secret leakage)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("failure_point", [
    "backend_timeout",
    "backend_error",
    "sim_first_timeout",
    "trial_timeout",
    "trial_backend_error",
])
def test_qa_timeouts_and_service_errors_fail_manual_without_leak(failure_point):
    src = SyntheticSources(flood=False)
    marker = "QA-SECRET-MARKER-9981"

    if failure_point == "backend_timeout":
        src.on_backend = lambda p, q: (_ for _ in ()).throw(TimeoutError(marker))
    elif failure_point == "backend_error":
        src.on_backend = lambda p, q: (_ for _ in ()).throw(BackendError(marker))
    elif failure_point == "sim_first_timeout":
        src.on_sim = lambda n, ctx: (_ for _ in ()).throw(TimeoutError(marker))
    elif failure_point == "trial_timeout":
        src.on_trial = lambda req: (_ for _ in ()).throw(TimeoutError(marker))
    elif failure_point == "trial_backend_error":
        src.on_trial = lambda req: (_ for _ in ()).throw(BackendError(marker))

    report = src.run_with_submit_gate()
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None
    assert src.submitted == []
    serialized = json.dumps(report, ensure_ascii=False) + explanation_prompt(report)
    assert marker not in serialized


# ---------------------------------------------------------------------------
# 5. High-water counterexamples (>= 0.80 m & receding water persistence)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("level,expected_outcome,expected_rec", [
    (0.799, "REVIEW", "P1"),
    (0.80, "NO_FEASIBLE_PLAN", None),
    (0.85, "NO_FEASIBLE_PLAN", None),
])
def test_qa_high_water_boundary(level, expected_outcome, expected_rec):
    src = SyntheticSources(flood=False)
    src.data["context"]["water_m"] = level
    src.data["context"]["blocked_devices"] = []
    src.data["incident"]["items"][1]["measurements"]["water_m"] = level
    src.data["statuses"]["items"][1]["last_measurement"]["water_m"] = level
    if level >= 0.80:
        src.data["incident"]["items"][1]["event_type"] = "HIGH_WATER"
        src.data["incident"]["items"][1]["severity"] = "HIGH"

    report = src.run_with_submit_gate()
    assert report["outcome"] == expected_outcome
    assert report["draft"]["recommended_id"] == expected_rec
    if expected_rec is None:
        assert all(not p["passed"] and not p["steps"] and p["check"] is None for p in report["draft"]["plans"])


def test_qa_receding_water_keeps_sw03_excluded_in_same_incident():
    src = SyntheticSources(flood=False)
    # Current water is 0.45 m and blocked_devices is [], but an earlier event hit 0.80 m
    prior_flood = deepcopy(src.data["incident"]["items"][1])
    prior_flood.update(
        event_id="EV-EARLY-FLOOD",
        event_type="HIGH_WATER",
        severity="HIGH",
        occurred_at="2027-01-04T02:29:59Z",
        measurements={"water_m": 0.80},
    )
    src.data["incident"]["items"].append(prior_flood)
    src.data["incident"]["total"] += 1

    report = src.run_with_submit_gate()
    assert report["outcome"] == "NO_FEASIBLE_PLAN"
    assert report["draft"]["recommended_id"] is None
    assert all(not p["steps"] and p["check"] is None for p in report["draft"]["plans"])


def test_qa_high_water_on_wrong_device_rejected():
    src = SyntheticSources(flood=False)
    bad_water = deepcopy(src.data["incident"]["items"][0])
    bad_water.update(event_id="EV-BAD-WATER", event_type="HIGH_WATER", measurements={"voltage_v": 165.0})
    src.data["incident"]["items"].append(bad_water)
    src.data["incident"]["total"] += 1

    report = src.run_with_submit_gate()
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None
    assert src.submitted == []


# ---------------------------------------------------------------------------
# 6. SW-04 is custom S2 ONLY counterexamples
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("case", [
    "missing_sw04_device",
    "sw04_wrong_location",
    "sw04_wrong_kind",
    "sw04_missing_from_switches",
    "sw04_closed_without_open_step",
    "section_s3",
    "trial_section_mismatch",
])
def test_qa_sw04_custom_s2_only_counterexamples(case):
    src = SyntheticSources(flood=False)
    overrides = {}
    if case == "missing_sw04_device":
        src.data["devices"]["items"] = [d for d in src.data["devices"]["items"] if d["device_id"] != "SW-04"]
        src.data["devices"]["total"] = len(src.data["devices"]["items"])
    elif case == "sw04_wrong_location":
        for d in src.data["devices"]["items"]:
            if d["device_id"] == "SW-04":
                d["location"] = "B2"
    elif case == "sw04_wrong_kind":
        for d in src.data["devices"]["items"]:
            if d["device_id"] == "SW-04":
                d["kind"] = "meter"
    elif case == "sw04_missing_from_switches":
        del src.data["context"]["switches"]["SW-04"]
    elif case == "sw04_closed_without_open_step":
        src.data["context"]["switches"]["SW-04"] = "CLOSED"
    elif case == "section_s3":
        overrides = dict(section="S3", trial_section="S3")
    elif case == "trial_section_mismatch":
        overrides = dict(section="S2", trial_section="S1")

    report = src.run_with_submit_gate(**overrides)
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None
    assert src.submitted == []
    if case != "sw04_closed_without_open_step":
        assert src.trial_calls == 0


def test_qa_sw04_closed_with_explicit_isolation_step_accepted():
    src = SyntheticSources(flood=False)
    src.data["context"]["switches"]["SW-04"] = "CLOSED"

    def two_boundary_trial(req):
        res = mock_trials(req, sw03="CLOSED")
        res["plans"][0]["steps"] = [
            {"device_id": "SW-03", "target": "OPEN"},
            {"device_id": "SW-04", "target": "OPEN"},
            {"device_id": "SW-02", "target": "CLOSED"},
        ]
        return res

    src.on_trial = two_boundary_trial
    report = src.run_with_submit_gate()
    assert report["outcome"] == "REVIEW"
    assert report["draft"]["recommended_id"] == "P1"


# ---------------------------------------------------------------------------
# 7. Real loopback HTTP backend + simulator_session integration (A05 & A06)
# ---------------------------------------------------------------------------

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
def loopback_env():
    now = [datetime.fromisoformat(demo_inputs()["now"]).timestamp()]
    secret = secrets.token_urlsafe(32)
    state = {
        "contexts": {},
        "waveforms": {},
        "calls": [],
        "context_mode": "ok",
        "trial_mode": "ok",
    }

    sim_app = FastAPI()

    @sim_app.get("/api/v1/runs/{run_id}/context")
    def get_ctx(run_id: str):
        state["calls"].append(("GET", f"/api/v1/runs/{run_id}/context"))
        mode = state["context_mode"]
        if mode == "timeout":
            time.sleep(0.2)
        elif mode == "redirect":
            return JSONResponse(status_code=307, headers={"location": "/other"}, content={})
        elif mode == "list_json":
            return JSONResponse(status_code=200, content=["not-an-object"])
        ctx = state["contexts"].get(run_id)
        if ctx is None:
            raise HTTPException(404, "UNKNOWN_RUN")
        return deepcopy(ctx)

    @sim_app.get("/api/v1/runs/{run_id}/waveforms/{wf_ref}")
    def get_wf(run_id: str, wf_ref: str):
        state["calls"].append(("GET", f"/api/v1/runs/{run_id}/waveforms/{wf_ref}"))
        wf = state["waveforms"].get((run_id, wf_ref))
        if wf is None:
            raise HTTPException(404, "UNKNOWN_WAVEFORM")
        return deepcopy(wf)

    @sim_app.post("/api/v1/trials")
    def post_trial(req: dict):
        state["calls"].append(("POST", "/api/v1/trials"))
        mode = state["trial_mode"]
        if mode == "conflict_409":
            raise HTTPException(409, "REQUEST_CONFLICT")
        if mode == "timeout":
            time.sleep(0.2)
        if mode == "switch_drift":
            state["contexts"][req["run_id"]]["switches"]["SW-03"] = "OPEN"
        ctx = state["contexts"].get(req["run_id"])
        return mock_trials(req, sw03=ctx["switches"].get("SW-03") if ctx else None)

    with TemporaryDirectory() as folder:
        db = Store(f"sqlite:///{folder}/qa_a05_a06.db", lambda: now[0])
        be_srv, be_thr, be_sock, be_port = _start_server(make_app(db, mqtt_enabled=False))
        sim_srv, sim_thr, sim_sock, sim_port = _start_server(sim_app)
        try:
            with db.tx() as c:
                create_account(c, "qa_agent", "agent", secret)

            dry_ctx, dry_events = mock_case(False)
            dry_reg = dict(example("register"), run_id=dry_ctx["run_id"],
                           devices=demo_inputs(False)["devices"]["items"])
            _seed_run(db, dry_reg, dry_events)
            state["contexts"][dry_ctx["run_id"]] = deepcopy(dry_ctx)

            # Standard RAIN-002 (5 devices, NO SW-04)
            _seed_run(db, example("register"), [example("event"), example("water")])
            state["contexts"]["RAIN-002"] = example("agent-context")

            # Valid model-request waveform example
            wf = example("model-request")
            state["waveforms"][(wf["run_id"], wf["waveform_ref"])] = wf

            yield be_port, sim_port, secret, db, now, state
        finally:
            _stop_server(sim_srv, sim_thr, sim_sock)
            _stop_server(be_srv, be_thr, be_sock)


@pytest.fixture(autouse=True)
def _reset_loopback_state(request):
    if "loopback_env" not in request.fixturenames:
        return
    _, _, _, _, now, state = request.getfixturevalue("loopback_env")
    now[0] = datetime.fromisoformat(demo_inputs()["now"]).timestamp()
    state["calls"].clear()
    state["context_mode"] = "ok"
    state["trial_mode"] = "ok"
    dry_ctx, _ = mock_case(False)
    state["contexts"][dry_ctx["run_id"]] = deepcopy(dry_ctx)
    state["contexts"]["RAIN-002"] = example("agent-context")


def test_qa_loopback_rain002_no_sw04_manual_and_zero_drafts(loopback_env):
    be_port, sim_port, secret, db, _, state = loopback_env
    with agent_session("qa_agent", secret, port=be_port) as backend_get, \
            simulator_session(port=sim_port) as sim:
        report = investigate_sources(
            backend_get, sim.get, sim.trial,
            run_id="RAIN-002", incident_id="INC-02",
            section="S2", trial_section="S2", required_kw=60, now=demo_inputs()["now"],
        )
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None
    assert all(path != "/api/v1/trials" for _, path in state["calls"])
    with db.tx() as c:
        assert c.scalar(select(func.count()).select_from(drafts)) == 0
        assert c.scalar(select(func.count()).select_from(sessions)) == 0


@pytest.mark.parametrize("trial_mode", ["conflict_409", "timeout", "switch_drift"])
def test_qa_loopback_trial_409_timeout_and_switch_drift_no_submit(loopback_env, trial_mode):
    be_port, sim_port, secret, db, _, state = loopback_env
    state["trial_mode"] = trial_mode
    data = demo_inputs(False)
    with agent_session("qa_agent", secret, port=be_port) as backend_get, \
            simulator_session(port=sim_port, timeout=0.08, retries=2, backoff=0.01) as sim:
        report = investigate_sources(
            backend_get, sim.get, sim.trial,
            run_id=data["run_id"], incident_id=data["incident_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None
    # POST /trials must NEVER retry blindly
    assert sum(1 for m, p in state["calls"] if m == "POST" and p == "/api/v1/trials") == 1
    with db.tx() as c:
        assert c.scalar(select(func.count()).select_from(drafts)) == 0
        assert c.scalar(select(func.count()).select_from(sessions)) == 0


def test_qa_loopback_context_timeout_exhausts_retries_and_returns_manual(loopback_env):
    be_port, sim_port, secret, db, _, state = loopback_env
    state["context_mode"] = "timeout"
    data = demo_inputs(False)
    with agent_session("qa_agent", secret, port=be_port) as backend_get, \
            simulator_session(port=sim_port, timeout=0.05, retries=2, backoff=0.01) as sim:
        report = investigate_sources(
            backend_get, sim.get, sim.trial,
            run_id=data["run_id"], incident_id=data["incident_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None
    # 1 initial attempt + 2 retries = 3 GETs, 0 POST /trials
    assert sum(1 for m, _ in state["calls"] if m == "GET") == 3
    assert all(m != "POST" for m, _ in state["calls"])
    with db.tx() as c:
        assert c.scalar(select(func.count()).select_from(drafts)) == 0


def test_qa_loopback_offline_meter_and_paused_run_fail_manual(loopback_env):
    be_port, sim_port, secret, db, now, state = loopback_env
    data = demo_inputs(False)

    # Advance server clock past 3 missed heartbeats (interval=5s -> >15s => OFFLINE)
    now[0] += 20
    with agent_session("qa_agent", secret, port=be_port) as backend_get, \
            simulator_session(port=sim_port) as sim:
        report = investigate_sources(
            backend_get, sim.get, sim.trial,
            run_id=data["run_id"], incident_id=data["incident_id"],
            section="S2", trial_section="S2", required_kw=60, now=data["now"],
        )
    assert report["outcome"] == "MANUAL"
    assert report["draft"] is None
    assert all(m != "POST" for m, _ in state["calls"])
    with db.tx() as c:
        assert c.scalar(select(func.count()).select_from(drafts)) == 0


def test_qa_simulator_client_validation_and_waveform_edges(loopback_env):
    _, sim_port, _, _, _, state = loopback_env

    # Invalid session parameters (including backoff validation added in 0e1be1ce)
    for kwargs in (
        dict(port=0),
        dict(port=True),
        dict(timeout=0),
        dict(timeout=float("nan")),
        dict(retries=3),
        dict(retries=-1),
        dict(backoff=-0.01),
        dict(backoff=float("nan")),
        dict(backoff=float("inf")),
        dict(backoff=True),
        dict(backoff="0.05"),
    ):
        with pytest.raises(SimulatorError):
            with simulator_session(**kwargs):
                pytest.fail(f"invalid simulator_session args accepted: {kwargs}")

    # backoff=0 is valid boundary
    with simulator_session(port=sim_port, backoff=0) as sim0:
        assert sim0.get_context("RAIN-002")["run_id"] == "RAIN-002"

    # Valid waveform fetch via get_waveform and .get()
    wf = example("model-request")
    with simulator_session(port=sim_port) as sim:
        got = sim.get_waveform(wf["run_id"], wf["waveform_ref"])
        assert got == wf
        got_via_path = sim.get(f"/api/v1/runs/{wf['run_id']}/waveforms/{wf['waveform_ref']}")
        assert got_via_path == wf

        # Redirect and non-object JSON rejected
        state["context_mode"] = "redirect"
        with pytest.raises(SimulatorError, match="307"):
            sim.get_context("RAIN-002")

        state["context_mode"] = "list_json"
        with pytest.raises(SimulatorError, match="JSON 物件"):
            sim.get_context("RAIN-002")

    # Closed client raises SimulatorError
    with pytest.raises(SimulatorError, match="關閉"):
        sim.get_context("RAIN-002")


def test_qa_simulator_oserror_retries_get_and_never_retries_post(monkeypatch):
    """Re-verify simulator.py 0e1be1ce OSError handling: GET retries, POST /trials never retries."""
    calls = []

    def boom(request):
        calls.append((request.method, request.url.path))
        raise OSError("QA-SECRET-SIM-OSERROR")

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(boom), **kw),
    )

    with simulator_session(port=8003, retries=2, backoff=0) as sim:
        with pytest.raises(SimulatorError) as e_get:
            sim.get_context("RAIN-002")
        assert e_get.value.status_code is None
        assert "QA-SECRET-SIM-OSERROR" not in str(e_get.value)
        assert len(calls) == 3  # 1 initial + 2 retries for GET

        calls.clear()
        req = example("trial-request")
        with pytest.raises(SimulatorError) as e_post:
            sim.trial(req)
        assert e_post.value.status_code is None
        assert "QA-SECRET-SIM-OSERROR" not in str(e_post.value)
        assert calls == [("POST", "/api/v1/trials")]  # No blind retry on POST
