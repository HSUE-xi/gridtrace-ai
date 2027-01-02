"""A07: local waveform + model /predict HTTP interface tests.

Uses local loopback HTTP stubs on 127.0.0.1 random ports. Local synthetic test
doubles only; not cross-team acceptance.
"""
import socket
import threading
import time
from copy import deepcopy

import pytest
import uvicorn
from fastapi import FastAPI, HTTPException

from agent.main import example
from agent.model import (
    ModelError,
    classify_event_waveform,
    mock_predict,
    model_session,
    validate_model_result,
)
from agent.simulator import simulator_session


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
def servers():
    state = {"waveform": example("model-request"), "model_mode": "ok", "model_calls": 0}
    sim_app = FastAPI()
    model_app = FastAPI()

    @sim_app.get("/api/v1/runs/{run_id}/waveforms/{waveform_ref}")
    def get_wf(run_id: str, waveform_ref: str):
        wf = state["waveform"]
        if wf is None or wf["run_id"] != run_id or wf["waveform_ref"] != waveform_ref:
            raise HTTPException(404, "UNKNOWN_WAVEFORM")
        return deepcopy(wf)

    @model_app.post("/api/v1/predict")
    def predict(req: dict):
        state["model_calls"] += 1
        mode = state["model_mode"]
        if mode == "timeout":
            time.sleep(0.25)
        elif mode == "500":
            raise HTTPException(500, "private-model-crash")
        elif mode == "low":
            return example("model-result")
        elif mode == "high_tree":
            res = example("model-result")
            res["probabilities"] = {"TREE": 0.72, "ANIMAL": 0.18, "NORMAL": 0.10}
            res["cause"] = "TREE"
            res["confidence"] = 0.72
            return res
        elif mode == "tie":
            res = example("model-result")
            res["probabilities"] = {"TREE": 0.50, "ANIMAL": 0.50, "NORMAL": 0.0}
            res["cause"] = "UNKNOWN"
            res["confidence"] = 0.50
            return res
        elif mode == "bad_sum":
            res = example("model-result")
            res["probabilities"] = {"TREE": 0.50, "ANIMAL": 0.50, "NORMAL": 0.10}
            return res
        elif mode == "bad_cause":
            res = example("model-result")
            res["probabilities"] = {"TREE": 0.45, "ANIMAL": 0.30, "NORMAL": 0.25}
            res["cause"] = "TREE"
            res["confidence"] = 0.45
            return res
        elif mode == "wrong_event":
            res = example("model-result")
            res["event_id"] = "EV-OTHER"
            return res
        return mock_predict(req)

    sim_srv, sim_thr, sim_sock, sim_port = _start_server(sim_app)
    mdl_srv, mdl_thr, mdl_sock, mdl_port = _start_server(model_app)
    try:
        yield sim_port, mdl_port, state
    finally:
        _stop_server(mdl_srv, mdl_thr, mdl_sock)
        _stop_server(sim_srv, sim_thr, sim_sock)


@pytest.fixture(autouse=True)
def reset_state(servers):
    _, _, state = servers
    state["waveform"] = example("model-request")
    state["model_mode"] = "ok"
    state["model_calls"] = 0


def test_a07_low_confidence_example_returns_unknown(servers):
    sim_port, mdl_port, state = servers
    state["model_mode"] = "low"
    ev = example("event")
    with simulator_session(port=sim_port) as sim, model_session(port=mdl_port) as mdl:
        res = classify_event_waveform(ev, sim.get_waveform, mdl.predict)
    assert res["status"] == "OK"
    assert res["cause"] == "UNKNOWN"
    assert res["confidence"] == 0.42
    assert res["source_id"] == "sim-01"
    assert res["event_id"] == "EV-201"


def test_a07_high_confidence_tree_and_tie(servers):
    sim_port, mdl_port, state = servers
    ev = example("event")
    state["model_mode"] = "high_tree"
    with simulator_session(port=sim_port) as sim, model_session(port=mdl_port) as mdl:
        res = classify_event_waveform(ev, sim.get_waveform, mdl.predict)
    assert res["status"] == "OK"
    assert res["cause"] == "TREE"
    assert res["confidence"] == 0.72

    state["model_mode"] = "tie"
    with simulator_session(port=sim_port) as sim, model_session(port=mdl_port) as mdl:
        res = classify_event_waveform(ev, sim.get_waveform, mdl.predict)
    assert res["status"] == "OK"
    assert res["cause"] == "UNKNOWN"


def test_a07_missing_or_url_waveform_skips_model(servers):
    sim_port, mdl_port, state = servers
    water_ev = example("water")
    assert water_ev["waveform_ref"] is None
    with simulator_session(port=sim_port) as sim, model_session(port=mdl_port) as mdl:
        res = classify_event_waveform(water_ev, sim.get_waveform, mdl.predict)
    assert res["status"] == "SKIPPED"
    assert res["cause"] == "UNKNOWN"
    assert res["probabilities"] is None
    assert res["confidence"] is None
    assert state["model_calls"] == 0

    url_ev = dict(example("event"), waveform_ref="http://127.0.0.1/wave")
    with simulator_session(port=sim_port) as sim, model_session(port=mdl_port) as mdl:
        res = classify_event_waveform(url_ev, sim.get_waveform, mdl.predict)
    assert res["status"] == "INVALID_REF"
    assert res["cause"] == "UNKNOWN"
    assert res["probabilities"] is None
    assert state["model_calls"] == 0


def test_a07_waveform_404_and_model_timeout_do_not_fabricate_probabilities(servers):
    sim_port, mdl_port, state = servers
    ev = example("event")
    state["waveform"] = None
    with simulator_session(port=sim_port) as sim, model_session(port=mdl_port) as mdl:
        res = classify_event_waveform(ev, sim.get_waveform, mdl.predict)
    assert res["status"] == "WAVEFORM_UNAVAILABLE"
    assert res["cause"] == "UNKNOWN"
    assert res["probabilities"] is None
    assert res["confidence"] is None
    assert state["model_calls"] == 0

    state["waveform"] = example("model-request")
    state["model_mode"] = "timeout"
    with simulator_session(port=sim_port) as sim, model_session(port=mdl_port, timeout=0.1) as mdl:
        res = classify_event_waveform(ev, sim.get_waveform, mdl.predict)
    assert res["status"] == "MODEL_UNAVAILABLE"
    assert res["cause"] == "UNKNOWN"
    assert res["probabilities"] is None
    assert res["confidence"] is None
    assert state["model_calls"] == 1  # No blind retry on POST


@pytest.mark.parametrize("mode", ["500", "bad_sum", "bad_cause", "wrong_event"])
def test_a07_invalid_model_responses_become_unknown_without_leak(servers, mode):
    sim_port, mdl_port, state = servers
    state["model_mode"] = mode
    ev = example("event")
    with simulator_session(port=sim_port) as sim, model_session(port=mdl_port) as mdl:
        res = classify_event_waveform(ev, sim.get_waveform, mdl.predict)
    assert res["status"] == "MODEL_UNAVAILABLE"
    assert res["cause"] == "UNKNOWN"
    assert res["probabilities"] is None
    assert "private-model-crash" not in res["reason"]


def test_a07_validate_model_result_rejects_tie_claiming_label():
    req = example("model-request")
    bad = example("model-result")
    bad["probabilities"] = {"TREE": 0.50, "ANIMAL": 0.50, "NORMAL": 0.0}
    bad["cause"] = "TREE"
    bad["confidence"] = 0.50
    with pytest.raises(ModelError):
        validate_model_result(bad, req)


@pytest.mark.parametrize("field", ["incident_id", "source_id", "event_id"])
def test_a07_waveform_event_mismatch_returns_unknown_without_calling_model(servers, field):
    sim_port, mdl_port, state = servers
    ev = example("event")
    wf = example("model-request")
    wf[field] = "MISMATCH-VAL"
    state["waveform"] = wf
    with simulator_session(port=sim_port) as sim, model_session(port=mdl_port) as mdl:
        res = classify_event_waveform(ev, sim.get_waveform, mdl.predict)
    assert res["status"] == "WAVEFORM_MISMATCH"
    assert res["cause"] == "UNKNOWN"
    assert res["probabilities"] is None
    assert state["model_calls"] == 0


@pytest.mark.parametrize("fault", ["connect_error", "redirect", "invalid_json"])
def test_a11_model_http_exceptions_translated_without_leak(monkeypatch, fault):
    import httpx

    req = example("model-request")

    def respond(request):
        if fault == "connect_error":
            raise httpx.ConnectError("private-model-host")
        if fault == "redirect":
            return httpx.Response(307, headers={"location": "/private-redirect"})
        return httpx.Response(200, content=b"private-non-json")

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(respond), **kw),
    )
    with model_session(port=8002) as mdl:
        with pytest.raises(ModelError) as exc:
            mdl.predict(req)
    assert "private" not in str(exc.value)
