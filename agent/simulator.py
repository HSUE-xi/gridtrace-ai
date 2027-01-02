"""Local HTTP adapter for the v0.2 simulator service (context, trials, waveforms).

Distinct from the backend service (default port 8000): the simulator defaults to
127.0.0.1:8003, uses /api/v1 paths, and never fabricates devices or state.
"""
import re
import time
from contextlib import contextmanager
from datetime import datetime
from math import isfinite

import httpx

from .network import resolve_base_url

ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
CONTEXT_PATH_RE = re.compile(r"^/api/v1/runs/([A-Za-z0-9_.-]{1,80})/context$")
WAVEFORM_PATH_RE = re.compile(
    r"^/api/v1/runs/([A-Za-z0-9_.-]{1,80})/waveforms/([A-Za-z0-9_.-]{1,80})$"
)
CONTEXT_KEYS = frozenset({
    "run_id",
    "incident_id",
    "state_version",
    "observed_at",
    "rain_mm_h",
    "water_m",
    "water_device_id",
    "blocked_devices",
    "switches",
    "spare_capacity_kw",
})
TRIAL_REQUEST_KEYS = frozenset({
    "run_id",
    "incident_id",
    "request_id",
    "state_version",
    "excluded_devices",
    "evidence",
})
TRIAL_RESULT_KEYS = frozenset({
    "run_id",
    "incident_id",
    "request_id",
    "state_version",
    "plans",
})
WAVEFORM_KEYS = frozenset({
    "run_id",
    "incident_id",
    "source_id",
    "event_id",
    "waveform_ref",
    "sample_rate_hz",
    "voltage_v",
    "current_a",
})


class SimulatorError(ValueError):
    """A simulator HTTP request or payload failed validation. Omits raw bodies."""

    def __init__(self, message, *, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def _valid_id(value, label="識別碼"):
    if not isinstance(value, str) or value in (".", "..") or not ID_RE.fullmatch(value):
        raise SimulatorError(f"模擬器{label}無效")
    return value


def _non_neg_number(value, label):
    if type(value) not in (int, float) or not isfinite(value) or value < 0:
        raise SimulatorError(f"模擬器{label}數值無效")
    return value


def _finite_number(value, label):
    if type(value) not in (int, float) or not isfinite(value):
        raise SimulatorError(f"模擬器{label}數值無效")
    return value


def _aware_time(value):
    if not isinstance(value, str):
        raise SimulatorError("模擬器時間格式無效")
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        raise SimulatorError("模擬器時間格式無效") from None
    if stamp.tzinfo is None:
        raise SimulatorError("模擬器時間須含時區")
    return value


def validate_context(data, *, expected_run_id=None, expected_incident_id=None):
    """Validate an agent-context JSON payload without fabricating any fields."""
    if not isinstance(data, dict) or data.keys() != CONTEXT_KEYS:
        raise SimulatorError("模擬器快照欄位與契約不符")
    run_id = _valid_id(data["run_id"], "批次編號")
    incident_id = _valid_id(data["incident_id"], "事故編號")
    if expected_run_id is not None and run_id != expected_run_id:
        raise SimulatorError("模擬器快照批次與查詢不符")
    if expected_incident_id is not None and incident_id != expected_incident_id:
        raise SimulatorError("模擬器快照事故與查詢不符")
    if type(data["state_version"]) is not int or data["state_version"] < 0:
        raise SimulatorError("模擬器快照版本無效")
    _aware_time(data["observed_at"])
    _non_neg_number(data["rain_mm_h"], "雨量")
    _non_neg_number(data["water_m"], "水位")
    _valid_id(data["water_device_id"], "水位計編號")
    _non_neg_number(data["spare_capacity_kw"], "供電餘裕")

    blocked = data["blocked_devices"]
    if not isinstance(blocked, list) or any(not isinstance(d, str) for d in blocked):
        raise SimulatorError("模擬器禁用設備清單無效")
    for dev in blocked:
        _valid_id(dev, "禁用設備編號")

    switches = data["switches"]
    if not isinstance(switches, dict) or not switches:
        raise SimulatorError("模擬器開關狀態無效")
    for dev, state in switches.items():
        _valid_id(dev, "開關編號")
        if state not in ("OPEN", "CLOSED"):
            raise SimulatorError("模擬器開關狀態僅允許 OPEN 或 CLOSED")
    return data


def validate_trial_request(request):
    """Validate a trial-request payload before POST /api/v1/trials."""
    if not isinstance(request, dict) or request.keys() != TRIAL_REQUEST_KEYS:
        raise SimulatorError("試算請求欄位與契約不符")
    _valid_id(request["run_id"], "批次編號")
    _valid_id(request["incident_id"], "事故編號")
    _valid_id(request["request_id"], "試算請求編號")
    if type(request["state_version"]) is not int or request["state_version"] < 0:
        raise SimulatorError("試算請求快照版本無效")
    excluded = request["excluded_devices"]
    if not isinstance(excluded, list):
        raise SimulatorError("試算排除清單無效")
    for dev in excluded:
        _valid_id(dev, "排除設備編號")
    evidence = request["evidence"]
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 256:
        raise SimulatorError("試算證據清單無效")
    return request


def validate_trial_result(data, request):
    """Validate a trial-result JSON payload against its trial-request."""
    if not isinstance(data, dict) or data.keys() != TRIAL_RESULT_KEYS:
        raise SimulatorError("試算回應欄位與契約不符")
    if type(data["state_version"]) is not int or data["state_version"] < 0:
        raise SimulatorError("試算回應版本無效")
    for key in ("run_id", "incident_id", "request_id", "state_version"):
        if data[key] != request[key]:
            raise SimulatorError("試算回應與請求範圍或版本不符")
    plans = data["plans"]
    if not isinstance(plans, list) or not 1 <= len(plans) <= 64:
        raise SimulatorError("試算方案清單無效")
    return data


def validate_waveform(data, *, expected_run_id=None, expected_waveform_ref=None):
    """Validate a model-request waveform payload returned by the simulator."""
    if not isinstance(data, dict) or data.keys() != WAVEFORM_KEYS:
        raise SimulatorError("模擬器波形欄位與契約不符")
    run_id = _valid_id(data["run_id"], "批次編號")
    _valid_id(data["incident_id"], "事故編號")
    _valid_id(data["source_id"], "來源編號")
    _valid_id(data["event_id"], "事件編號")
    waveform_ref = _valid_id(data["waveform_ref"], "波形識別碼")
    if expected_run_id is not None and run_id != expected_run_id:
        raise SimulatorError("模擬器波形批次不符")
    if expected_waveform_ref is not None and waveform_ref != expected_waveform_ref:
        raise SimulatorError("模擬器波形識別碼不符")
    sr = data["sample_rate_hz"]
    if type(sr) not in (int, float) or not isfinite(sr) or sr <= 0:
        raise SimulatorError("模擬器取樣率無效")
    voltage = data["voltage_v"]
    current = data["current_a"]
    if (not isinstance(voltage, list) or not isinstance(current, list)
            or not voltage or len(voltage) != len(current)):
        raise SimulatorError("模擬器波形陣列長度無效")
    for v in voltage:
        _finite_number(v, "電壓波形")
    for a in current:
        _finite_number(a, "電流波形")
    return data


class SimulatorClient:
    """Loopback HTTP client for the v0.2 simulator service.

    GET requests retry up to `retries` times on timeout/transport errors with
    backoff per CONTRACT.md. POST /trials never retries blindly.
    """

    def __init__(self, client, *, retries=2, backoff=0.05):
        self._client = client
        self._retries = retries
        self._backoff = backoff

    def _request_json(self, method, path, *, allow_retry=False, **kwargs):
        if self._client.is_closed:
            raise SimulatorError("模擬器連線已關閉")
        attempts = (self._retries + 1) if allow_retry else 1
        last_error = None
        for attempt in range(attempts):
            try:
                response = self._client.request(method, path, **kwargs)
            except httpx.TimeoutException:
                last_error = SimulatorError("模擬器請求逾時")
                if attempt + 1 < attempts:
                    time.sleep(self._backoff * (2 ** attempt))
                    continue
                raise last_error from None
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError):
                last_error = SimulatorError("無法完成本機模擬器請求")
                if attempt + 1 < attempts:
                    time.sleep(self._backoff * (2 ** attempt))
                    continue
                raise last_error from None
            if response.status_code != 200:
                raise SimulatorError(
                    f"模擬器回應 HTTP {response.status_code}",
                    status_code=response.status_code,
                )
            try:
                data = response.json()
            except (ValueError, RecursionError):
                raise SimulatorError("模擬器回應不是有效 JSON") from None
            if not isinstance(data, dict):
                raise SimulatorError("模擬器回應須為 JSON 物件")
            return data
        raise last_error  # pragma: no cover

    def get(self, path):
        """Compatible with investigate_sources(..., simulator_get=sim.get)."""
        if not isinstance(path, str):
            raise SimulatorError("模擬器查詢路徑無效")
        ctx_match = CONTEXT_PATH_RE.fullmatch(path)
        if ctx_match:
            run_id = _valid_id(ctx_match.group(1), "批次編號")
            data = self._request_json("GET", path, allow_retry=True)
            return validate_context(data, expected_run_id=run_id)
        wf_match = WAVEFORM_PATH_RE.fullmatch(path)
        if wf_match:
            run_id = _valid_id(wf_match.group(1), "批次編號")
            wf_ref = _valid_id(wf_match.group(2), "波形識別碼")
            data = self._request_json("GET", path, allow_retry=True)
            return validate_waveform(data, expected_run_id=run_id, expected_waveform_ref=wf_ref)
        raise SimulatorError("模擬器查詢路徑無效")

    def get_context(self, run_id, *, incident_id=None):
        """Fetch and validate GET /api/v1/runs/{run_id}/context."""
        run_id = _valid_id(run_id, "批次編號")
        if incident_id is not None:
            incident_id = _valid_id(incident_id, "事故編號")
        data = self._request_json("GET", f"/api/v1/runs/{run_id}/context", allow_retry=True)
        return validate_context(data, expected_run_id=run_id, expected_incident_id=incident_id)

    def get_waveform(self, run_id, waveform_ref):
        """Fetch and validate GET /api/v1/runs/{run_id}/waveforms/{waveform_ref}."""
        run_id = _valid_id(run_id, "批次編號")
        waveform_ref = _valid_id(waveform_ref, "波形識別碼")
        data = self._request_json(
            "GET", f"/api/v1/runs/{run_id}/waveforms/{waveform_ref}", allow_retry=True
        )
        return validate_waveform(data, expected_run_id=run_id, expected_waveform_ref=waveform_ref)

    def trial(self, request):
        """Compatible with investigate_sources(..., trial=sim.trial). No blind retry."""
        validate_trial_request(request)
        data = self._request_json("POST", "/api/v1/trials", allow_retry=False, json=request)
        return validate_trial_result(data, request)


@contextmanager
def simulator_session(*, port=8003, timeout=5.0, retries=2, backoff=0.05, mode=None):
    """Yield a SimulatorClient bound strictly to local 127.0.0.1 or explicit compose simulator:8003."""
    base_url = resolve_base_url("simulator", mode=mode, port=port, error_cls=SimulatorError)
    if type(timeout) not in (int, float) or not isfinite(timeout) or timeout <= 0:
        raise SimulatorError("模擬器逾時設定無效")
    if type(retries) is not int or not 0 <= retries <= 2:
        raise SimulatorError("模擬器重試次數須為 0 到 2")
    if type(backoff) not in (int, float) or not isfinite(backoff) or backoff < 0:
        raise SimulatorError("模擬器退避時間無效")
    with httpx.Client(
        base_url=base_url,
        timeout=timeout,
        trust_env=False,
        follow_redirects=False,
    ) as client:
        yield SimulatorClient(client, retries=retries, backoff=backoff)
