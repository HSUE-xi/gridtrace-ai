"""A07: Local HTTP adapter for the v0.2 waveform fault-classification model.

Connects only to local 127.0.0.1 (default port 8002, path /api/v1/predict).
When waveform_ref is missing, waveform is not found, or the model times out /
returns invalid data, records UNKNOWN without fabricating probabilities.
"""
import re
from contextlib import contextmanager
from math import isfinite

import httpx

from .network import resolve_base_url
from .simulator import ID_RE, SimulatorError, validate_waveform

LABELS = frozenset({"TREE", "ANIMAL", "NORMAL"})
MODEL_RESULT_KEYS = frozenset({
    "run_id",
    "incident_id",
    "source_id",
    "event_id",
    "waveform_ref",
    "model_version",
    "probabilities",
    "cause",
    "confidence",
})
CONFIDENCE_THRESHOLD = 0.60
PROB_TOLERANCE = 1e-6


class ModelError(ValueError):
    """A model HTTP request or response failed validation. Omits raw bodies."""

    def __init__(self, message, *, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def _valid_id(value, label="識別碼"):
    if not isinstance(value, str) or value in (".", "..") or not ID_RE.fullmatch(value):
        raise ModelError(f"模型{label}無效")
    return value


def expected_cause(probabilities):
    """Compute the contract-defined cause and confidence from TREE/ANIMAL/NORMAL."""
    if not isinstance(probabilities, dict) or probabilities.keys() != LABELS:
        raise ModelError("模型機率類別須剛好為 TREE、ANIMAL、NORMAL")
    values = {}
    for label, prob in probabilities.items():
        if type(prob) not in (int, float) or not isfinite(prob) or not 0.0 <= prob <= 1.0:
            raise ModelError("模型機率數值無效")
        values[label] = float(prob)
    total = sum(values.values())
    if abs(total - 1.0) > PROB_TOLERANCE:
        raise ModelError("模型機率總和須為 1")
    top = max(values.values())
    winners = [k for k, v in values.items() if abs(v - top) <= PROB_TOLERANCE]
    if top < CONFIDENCE_THRESHOLD or len(winners) != 1:
        return "UNKNOWN", top
    return winners[0], top


def validate_model_result(data, request):
    """Validate a model-result JSON payload against its model-request."""
    if not isinstance(data, dict) or data.keys() != MODEL_RESULT_KEYS:
        raise ModelError("模型回應欄位與契約不符")
    for key in ("run_id", "incident_id", "source_id", "event_id", "waveform_ref"):
        if data[key] != request[key]:
            raise ModelError("模型回應與原始來源或事件識別碼不符")
    version = data["model_version"]
    if not isinstance(version, str) or not version.strip() or len(version) > 80:
        raise ModelError("模型版本格式無效")
    cause, top = expected_cause(data["probabilities"])
    conf = data["confidence"]
    if type(conf) not in (int, float) or not isfinite(conf) or abs(float(conf) - top) > PROB_TOLERANCE:
        raise ModelError("模型信心值與最高機率不符")
    if data["cause"] != cause:
        raise ModelError("模型判因與門檻或同分規則不符")
    return data


def mock_predict(request):
    """Local synthetic model stub only (NOT cross-team acceptance).

    Mirrors examples/v0.2/model-result.json low-confidence UNKNOWN behavior by
    default when current peak is moderate; high synthetic current returns TREE.
    """
    validate_waveform(request)
    peak_i = max(abs(x) for x in request["current_a"])
    if peak_i >= 100:
        probs = {"TREE": 0.75, "ANIMAL": 0.15, "NORMAL": 0.10}
    else:
        probs = {"TREE": 0.37, "ANIMAL": 0.21, "NORMAL": 0.42}
    cause, conf = expected_cause(probs)
    return {
        "run_id": request["run_id"],
        "incident_id": request["incident_id"],
        "source_id": request["source_id"],
        "event_id": request["event_id"],
        "waveform_ref": request["waveform_ref"],
        "model_version": "local-synthetic-stub-01",
        "probabilities": probs,
        "cause": cause,
        "confidence": conf,
    }


class ModelClient:
    """Loopback HTTP client for POST /api/v1/predict. No blind retry on POST."""

    def __init__(self, client):
        self._client = client

    def predict(self, request):
        if self._client.is_closed:
            raise ModelError("模型連線已關閉")
        try:
            validate_waveform(request)
        except SimulatorError as exc:
            raise ModelError(str(exc)) from None
        try:
            response = self._client.request("POST", "/api/v1/predict", json=request)
        except httpx.TimeoutException:
            raise ModelError("模型預測請求逾時") from None
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError):
            raise ModelError("無法完成本機模型請求") from None
        if response.status_code != 200:
            raise ModelError(
                f"模型回應 HTTP {response.status_code}",
                status_code=response.status_code,
            )
        try:
            data = response.json()
        except (ValueError, RecursionError):
            raise ModelError("模型回應不是有效 JSON") from None
        return validate_model_result(data, request)


@contextmanager
def model_session(*, port=8002, timeout=5.0, mode=None):
    """Yield a ModelClient bound strictly to local 127.0.0.1 or explicit compose model:8002."""
    base_url = resolve_base_url("model", mode=mode, port=port, error_cls=ModelError)
    if type(timeout) not in (int, float) or not isfinite(timeout) or timeout <= 0:
        raise ModelError("模型逾時設定無效")
    with httpx.Client(
        base_url=base_url,
        timeout=timeout,
        trust_env=False,
        follow_redirects=False,
    ) as client:
        yield ModelClient(client)


def _unknown_record(event, *, status, reason):
    return {
        "run_id": event.get("run_id"),
        "incident_id": event.get("incident_id"),
        "source_id": event.get("source_id"),
        "event_id": event.get("event_id"),
        "waveform_ref": event.get("waveform_ref"),
        "model_version": None,
        "probabilities": None,
        "cause": "UNKNOWN",
        "confidence": None,
        "status": status,
        "reason": reason,
    }


def classify_event_waveform(event, waveform_get, predict):
    """Fetch waveform from simulator and classify via model.

    Rules per CONTRACT.md:
    - Missing waveform_ref (None) -> skip model, record UNKNOWN without probabilities.
    - Invalid waveform_ref (e.g. URL) / 404 / timeout / invalid model output ->
      record UNKNOWN without fabricating probabilities.
    """
    wf_ref = event.get("waveform_ref")
    if wf_ref is None:
        return _unknown_record(event, status="SKIPPED", reason="事件無波形參考，略過模型判因。")
    if not isinstance(wf_ref, str) or wf_ref in (".", "..") or not ID_RE.fullmatch(wf_ref):
        return _unknown_record(event, status="INVALID_REF", reason="波形識別碼無效，禁止使用網址，記為 UNKNOWN。")

    try:
        run_id = _valid_id(event.get("run_id"), "批次編號")
        incident_id = _valid_id(event.get("incident_id"), "事故編號")
        source_id = _valid_id(event.get("source_id"), "來源編號")
        event_id = _valid_id(event.get("event_id"), "事件編號")
    except ModelError:
        return _unknown_record(event, status="INVALID_EVENT", reason="事件識別碼無效，記為 UNKNOWN。")

    try:
        waveform = waveform_get(run_id, wf_ref)
        validate_waveform(waveform, expected_run_id=run_id, expected_waveform_ref=wf_ref)
    except (SimulatorError, ValueError, KeyError, TypeError, OSError):
        return _unknown_record(event, status="WAVEFORM_UNAVAILABLE", reason="查無波形或讀取逾時，記為 UNKNOWN，不捏造機率。")

    if (waveform["incident_id"] != incident_id
            or waveform["source_id"] != source_id
            or waveform["event_id"] != event_id):
        return _unknown_record(event, status="WAVEFORM_MISMATCH", reason="波形與事件來源或編號不符，記為 UNKNOWN。")

    try:
        result = predict(waveform)
        validate_model_result(result, waveform)
    except (ModelError, ValueError, KeyError, TypeError, OSError):
        return _unknown_record(event, status="MODEL_UNAVAILABLE", reason="模型逾時、異常或回應不符契約，記為 UNKNOWN，不捏造機率。")

    return {
        **result,
        "status": "OK",
        "reason": (
            f"模型判定為 {result['cause']}（信心值 {result['confidence']:.2f}）。"
            if result["cause"] != "UNKNOWN"
            else f"模型最高信心值 {result['confidence']:.2f} 低於門檻或同分，記為 UNKNOWN。"
        ),
    }
