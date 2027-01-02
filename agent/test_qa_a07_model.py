"""Independent QA contract tests for A07 (waveform fault-classification model).

Covers CONTRACT.md Phase 3 rules 1 & 2:
- 0.60 confidence threshold boundaries
- tie / near-tie -> UNKNOWN
- probability sum tolerance (1e-6) and invalid probability values/labels
- waveform / event / model-result identity mismatches
- missing/URL/invalid waveform_ref skipping model
- simulator & model timeouts, HTTP errors, redirects, non-JSON, no blind POST retry,
  no probability fabrication, and no error-body leakage.

Uses only local loopback 127.0.0.1 random ports and synthetic data.
"""
import json
import socket
import threading
import time
from copy import deepcopy

import pytest
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

from agent.main import example
from agent.model import (
    ModelError,
    classify_event_waveform,
    expected_cause,
    model_session,
    validate_model_result,
)
from agent.simulator import simulator_session


# ---------------------------------------------------------------------------
# 1. Pure contract boundary tests: 0.60 threshold, ties, probability sum
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("probs,exp_cause,exp_conf", [
    ({"TREE": 0.60, "ANIMAL": 0.20, "NORMAL": 0.20}, "TREE", 0.60),
    ({"TREE": 0.40, "ANIMAL": 0.60, "NORMAL": 0.00}, "ANIMAL", 0.60),
    ({"TREE": 0.20, "ANIMAL": 0.20, "NORMAL": 0.60}, "NORMAL", 0.60),
    ({"TREE": 0.599999, "ANIMAL": 0.200001, "NORMAL": 0.20}, "UNKNOWN", 0.599999),
    ({"TREE": 0.50, "ANIMAL": 0.50, "NORMAL": 0.00}, "UNKNOWN", 0.50),
    ({"TREE": 0.00, "ANIMAL": 0.50, "NORMAL": 0.50}, "UNKNOWN", 0.50),
    ({"TREE": 0.333333, "ANIMAL": 0.333333, "NORMAL": 0.333334}, "UNKNOWN", 0.333334),
    ({"TREE": 0.5000004, "ANIMAL": 0.4999996, "NORMAL": 0.0}, "UNKNOWN", 0.5000004),
    ({"TREE": 0.60, "ANIMAL": 0.20, "NORMAL": 0.2000005}, "TREE", 0.60),
    ({"TREE": 0.60, "ANIMAL": 0.20, "NORMAL": 0.1999995}, "TREE", 0.60),
])
def test_qa_a07_threshold_tie_and_sum_tolerance_boundaries(probs, exp_cause, exp_conf):
    cause, conf = expected_cause(probs)
    assert cause == exp_cause
    assert abs(conf - exp_conf) <= 1e-6

    req = example("model-request")
    res = dict(example("model-result"), probabilities=probs, cause=exp_cause, confidence=exp_conf)
    assert validate_model_result(res, req) == res


@pytest.mark.parametrize("bad_probs", [
    {"TREE": 0.60, "ANIMAL": 0.20, "NORMAL": 0.200002},   # sum > 1 + 1e-6
    {"TREE": 0.60, "ANIMAL": 0.20, "NORMAL": 0.199998},   # sum < 1 - 1e-6
    {"TREE": -0.10, "ANIMAL": 0.60, "NORMAL": 0.50},      # negative value even if sum == 1
    {"TREE": 1.10, "ANIMAL": -0.05, "NORMAL": -0.05},     # > 1.0
    {"TREE": True, "ANIMAL": False, "NORMAL": False},     # bools sum to 1 in Python
    {"TREE": float("nan"), "ANIMAL": 0.5, "NORMAL": 0.5},
    {"TREE": float("inf"), "ANIMAL": 0.0, "NORMAL": 0.0},
    {"TREE": "0.6", "ANIMAL": 0.2, "NORMAL": 0.2},
    {"TREE": 0.7, "ANIMAL": 0.3},                         # missing NORMAL
    {"TREE": 0.5, "ANIMAL": 0.3, "NORMAL": 0.2, "FLOOD": 0.0},  # extra label
    [],
])
def test_qa_a07_invalid_probabilities_rejected(bad_probs):
    with pytest.raises(ModelError):
        expected_cause(bad_probs)


@pytest.mark.parametrize("probs,wrong_cause,wrong_conf", [
    ({"TREE": 0.60, "ANIMAL": 0.20, "NORMAL": 0.20}, "UNKNOWN", 0.60),   # >=0.60 unique must not be UNKNOWN
    ({"TREE": 0.60, "ANIMAL": 0.20, "NORMAL": 0.20}, "ANIMAL", 0.60),    # wrong winner
    ({"TREE": 0.599999, "ANIMAL": 0.200001, "NORMAL": 0.20}, "TREE", 0.599999),  # below 0.60
    ({"TREE": 0.50, "ANIMAL": 0.50, "NORMAL": 0.0}, "TREE", 0.50),       # tie claiming label
    ({"TREE": 0.70, "ANIMAL": 0.20, "NORMAL": 0.10}, "TREE", 0.69),      # confidence != max
    ({"TREE": 0.70, "ANIMAL": 0.20, "NORMAL": 0.10}, "TREE", True),      # bool confidence
    ({"TREE": 0.70, "ANIMAL": 0.20, "NORMAL": 0.10}, "TREE", float("nan")),
])
def test_qa_a07_inconsistent_cause_or_confidence_rejected(probs, wrong_cause, wrong_conf):
    req = example("model-request")
    bad = dict(example("model-result"), probabilities=probs, cause=wrong_cause, confidence=wrong_conf)
    with pytest.raises(ModelError):
        validate_model_result(bad, req)


# ---------------------------------------------------------------------------
# 2. Waveform / event / model-result mismatch & skip counterexamples
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("field,expected_status", [
    ("run_id", "WAVEFORM_UNAVAILABLE"),
    ("waveform_ref", "WAVEFORM_UNAVAILABLE"),
    ("incident_id", "WAVEFORM_MISMATCH"),
    ("source_id", "WAVEFORM_MISMATCH"),
    ("event_id", "WAVEFORM_MISMATCH"),
])
def test_qa_a07_waveform_event_mismatch_skips_model_and_records_unknown(field, expected_status):
    ev = example("event")
    wf = example("model-request")
    wf[field] = "MISMATCH-VAL"
    predict_called = []

    res = classify_event_waveform(
        ev,
        lambda rid, ref: deepcopy(wf),
        lambda payload: predict_called.append(payload),
    )
    assert res["status"] == expected_status
    assert res["cause"] == "UNKNOWN"
    assert res["probabilities"] is None
    assert res["confidence"] is None
    assert res["model_version"] is None
    assert predict_called == []


@pytest.mark.parametrize("field", ["run_id", "incident_id", "source_id", "event_id", "waveform_ref"])
def test_qa_a07_model_result_identity_mismatch_records_unknown_without_probs(field):
    ev = example("event")
    wf = example("model-request")
    bad_result = example("model-result")
    bad_result[field] = "WRONG-ID"

    res = classify_event_waveform(ev, lambda rid, ref: deepcopy(wf), lambda _: deepcopy(bad_result))
    assert res["status"] == "MODEL_UNAVAILABLE"
    assert res["cause"] == "UNKNOWN"
    assert res["probabilities"] is None
    assert res["confidence"] is None


@pytest.mark.parametrize("bad_ref", [
    "http://127.0.0.1/w",
    "https://example.com/w",
    ".",
    "..",
    "",
    "WAVE/02",
    "W" * 81,
    12345,
])
def test_qa_a07_invalid_waveform_ref_skips_simulator_and_model(bad_ref):
    ev = dict(example("event"), waveform_ref=bad_ref)
    res = classify_event_waveform(
        ev,
        lambda rid, ref: pytest.fail("simulator must not be called for invalid waveform_ref"),
        lambda payload: pytest.fail("model must not be called for invalid waveform_ref"),
    )
    assert res["status"] == "INVALID_REF"
    assert res["cause"] == "UNKNOWN"
    assert res["probabilities"] is None
    assert res["confidence"] is None


@pytest.mark.parametrize("bad_field", ["run_id", "incident_id", "source_id", "event_id"])
def test_qa_a07_invalid_event_id_skips_simulator_and_model(bad_field):
    ev = dict(example("event"), **{bad_field: ".."})
    res = classify_event_waveform(
        ev,
        lambda rid, ref: pytest.fail("simulator must not be called"),
        lambda payload: pytest.fail("model must not be called"),
    )
    assert res["status"] == "INVALID_EVENT"
    assert res["cause"] == "UNKNOWN"
    assert res["probabilities"] is None


@pytest.mark.parametrize("wf_fault", [
    "unequal_lengths",
    "empty_arrays",
    "zero_sample_rate",
    "bool_sample",
    "nan_sample",
    "extra_key",
])
def test_qa_a07_malformed_waveform_skips_model_and_records_unknown(wf_fault):
    ev = example("event")
    wf = example("model-request")
    if wf_fault == "unequal_lengths":
        wf["current_a"] = wf["current_a"][:-1]
    elif wf_fault == "empty_arrays":
        wf["voltage_v"] = []
        wf["current_a"] = []
    elif wf_fault == "zero_sample_rate":
        wf["sample_rate_hz"] = 0
    elif wf_fault == "bool_sample":
        wf["voltage_v"][0] = True
    elif wf_fault == "nan_sample":
        wf["current_a"][0] = float("nan")
    elif wf_fault == "extra_key":
        wf["extra"] = 1

    res = classify_event_waveform(
        ev,
        lambda rid, ref: deepcopy(wf),
        lambda payload: pytest.fail("model must not be called for malformed waveform"),
    )
    assert res["status"] == "WAVEFORM_UNAVAILABLE"
    assert res["cause"] == "UNKNOWN"
    assert res["probabilities"] is None
    assert res["confidence"] is None


# ---------------------------------------------------------------------------
# 3. Real loopback HTTP tests (127.0.0.1 random ports): timeout, errors, session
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


@pytest.fixture(scope="module")
def qa_a07_servers():
    state = {
        "wf_mode": "ok",
        "wf_calls": 0,
        "model_mode": "ok",
        "model_calls": 0,
    }
    sim_app = FastAPI()
    model_app = FastAPI()

    @sim_app.get("/api/v1/runs/{run_id}/waveforms/{wf_ref}")
    def get_wf(run_id: str, wf_ref: str):
        state["wf_calls"] += 1
        if state["wf_mode"] == "timeout":
            time.sleep(0.2)
        elif state["wf_mode"] == "404":
            raise HTTPException(404, "QA-SECRET-WF-404")
        return example("model-request")

    @model_app.post("/api/v1/predict")
    def post_predict(req: dict):
        state["model_calls"] += 1
        mode = state["model_mode"]
        if mode == "timeout":
            time.sleep(0.2)
        elif mode == "500":
            raise HTTPException(500, "QA-SECRET-MODEL-500")
        elif mode == "redirect":
            return JSONResponse(status_code=307, headers={"location": "/elsewhere"}, content={})
        elif mode == "non_json":
            return JSONResponse(status_code=200, content=["not-an-object"])
        elif mode == "extra_key":
            res = example("model-result")
            res["extra"] = "bad"
            return res
        elif mode == "blank_version":
            res = example("model-result")
            res["model_version"] = "   "
            return res
        elif mode == "exact_060":
            res = example("model-result")
            res["probabilities"] = {"TREE": 0.60, "ANIMAL": 0.20, "NORMAL": 0.20}
            res["cause"] = "TREE"
            res["confidence"] = 0.60
            return res
        elif mode == "below_060":
            res = example("model-result")
            res["probabilities"] = {"TREE": 0.599999, "ANIMAL": 0.200001, "NORMAL": 0.20}
            res["cause"] = "UNKNOWN"
            res["confidence"] = 0.599999
            return res
        return example("model-result")

    sim_srv, sim_thr, sim_sock, sim_port = _start_server(sim_app)
    mdl_srv, mdl_thr, mdl_sock, mdl_port = _start_server(model_app)
    try:
        yield sim_port, mdl_port, state
    finally:
        _stop_server(mdl_srv, mdl_thr, mdl_sock)
        _stop_server(sim_srv, sim_thr, sim_sock)


@pytest.fixture(autouse=True)
def _reset_a07_state(request):
    if "qa_a07_servers" not in request.fixturenames:
        return
    _, _, state = request.getfixturevalue("qa_a07_servers")
    state["wf_mode"] = "ok"
    state["wf_calls"] = 0
    state["model_mode"] = "ok"
    state["model_calls"] = 0


def test_qa_a07_loopback_threshold_060_and_below(qa_a07_servers):
    sim_port, mdl_port, state = qa_a07_servers
    ev = example("event")
    with simulator_session(port=sim_port) as sim, model_session(port=mdl_port) as mdl:
        state["model_mode"] = "exact_060"
        r1 = classify_event_waveform(ev, sim.get_waveform, mdl.predict)
        assert r1["status"] == "OK"
        assert r1["cause"] == "TREE"
        assert r1["confidence"] == 0.60

        state["model_mode"] = "below_060"
        r2 = classify_event_waveform(ev, sim.get_waveform, mdl.predict)
        assert r2["status"] == "OK"
        assert r2["cause"] == "UNKNOWN"
        assert r2["confidence"] == 0.599999


def test_qa_a07_loopback_simulator_waveform_timeout_skips_model(qa_a07_servers):
    sim_port, mdl_port, state = qa_a07_servers
    state["wf_mode"] = "timeout"
    ev = example("event")
    with simulator_session(port=sim_port, timeout=0.05, retries=1, backoff=0.01) as sim, \
            model_session(port=mdl_port, timeout=0.5) as mdl:
        res = classify_event_waveform(ev, sim.get_waveform, mdl.predict)
    assert res["status"] == "WAVEFORM_UNAVAILABLE"
    assert res["cause"] == "UNKNOWN"
    assert res["probabilities"] is None
    assert res["confidence"] is None
    assert state["wf_calls"] == 2  # 1 initial + 1 retry for GET
    assert state["model_calls"] == 0


@pytest.mark.parametrize("mode", ["timeout", "500", "redirect", "non_json", "extra_key", "blank_version"])
def test_qa_a07_loopback_model_failures_no_blind_retry_and_no_leak(qa_a07_servers, mode):
    sim_port, mdl_port, state = qa_a07_servers
    state["model_mode"] = mode
    ev = example("event")
    with simulator_session(port=sim_port) as sim, model_session(port=mdl_port, timeout=0.08) as mdl:
        res = classify_event_waveform(ev, sim.get_waveform, mdl.predict)
    assert res["status"] == "MODEL_UNAVAILABLE"
    assert res["cause"] == "UNKNOWN"
    assert res["probabilities"] is None
    assert res["confidence"] is None
    assert state["model_calls"] == 1  # POST /predict must NEVER retry blindly
    assert "QA-SECRET-MODEL-500" not in json.dumps(res, ensure_ascii=False)


def test_qa_a07_model_session_guardrails(qa_a07_servers):
    _, mdl_port, _ = qa_a07_servers
    for kwargs in (
        dict(port=0),
        dict(port=65536),
        dict(port=True),
        dict(timeout=0),
        dict(timeout=-1),
        dict(timeout=float("nan")),
        dict(timeout=True),
    ):
        with pytest.raises(ModelError):
            with model_session(**kwargs):
                pytest.fail(f"invalid model_session args accepted: {kwargs}")

    with model_session(port=mdl_port) as mdl:
        pass
    with pytest.raises(ModelError, match="關閉"):
        mdl.predict(example("model-request"))
