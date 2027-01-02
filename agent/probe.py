"""A16: Container-ready read-only integration probe (python -B -m agent.probe).

Reads the dedicated Agent password as a single line from stdin (never via CLI
args, env files, or echoed to output), authenticates to backend via existing
read-only agent_session, queries the incident/events/devices, reads simulator
context and waveform, calls the model service, verifies cross-service identity
bindings, and prints a de-identified structured JSON summary with explicit exit
codes. Never submits drafts, approves, issues commands, or reads examples/.
"""
import argparse
import json
import sys

from .backend import BackendError, agent_session
from .main import read_page, run_path
from .model import ModelError, classify_event_waveform, model_session
from .network import resolve_base_url, resolve_network_mode
from .query import read_incident
from .simulator import SimulatorError, simulator_session

EXIT_OK = 0
EXIT_INPUT_ERROR = 2
EXIT_BACKEND_ERROR = 3
EXIT_SIMULATOR_ERROR = 4
EXIT_MODEL_ERROR = 5


def read_password_stdin(stream=None):
    """Read a single-line password from non-interactive stdin without echoing."""
    src = sys.stdin if stream is None else stream
    try:
        is_tty = bool(src.isatty())
    except (AttributeError, OSError, ValueError):
        is_tty = False
    if is_tty:
        raise ValueError("禁止於互動終端機直接明文輸入密碼，請透過非互動 stdin 管線傳入")
    try:
        line = src.readline()
    except OSError:
        raise ValueError("無法從標準輸入讀取密碼") from None
    if not line:
        raise ValueError("標準輸入未提供密碼")
    password = line.rstrip("\r\n")
    if not password or not password.strip():
        raise ValueError("標準輸入密碼不可為空")
    return password


def _error_summary(exit_code, stage, message, *, run_id, incident_id, mode=None):
    return {
        "status": "error",
        "exit_code": exit_code,
        "stage": stage,
        "error": message,
        "read_only": True,
        "draft_submitted": False,
        "commands_issued": False,
        "network_mode": mode,
        "scope": {"run_id": run_id, "incident_id": incident_id},
    }


def run_probe(
    *,
    username,
    password,
    run_id="RAIN-002",
    incident_id="INC-02",
    mode=None,
    backend_port=8000,
    simulator_port=8003,
    model_port=8002,
    timeout=5.0,
):
    """Execute the read-only integration probe across backend, simulator, and model."""
    try:
        base = run_path(run_id, incident_id)
        if not isinstance(username, str) or not username.strip():
            raise ValueError("Agent 帳號無效")
        if not isinstance(password, str) or not password.strip():
            raise ValueError("Agent 密碼無效")
        resolved_mode = resolve_network_mode(mode, error_cls=ValueError)
        targets = {
            "backend": resolve_base_url("backend", mode=resolved_mode, port=backend_port, error_cls=ValueError),
            "simulator": resolve_base_url("simulator", mode=resolved_mode, port=simulator_port, error_cls=ValueError),
            "model": resolve_base_url("model", mode=resolved_mode, port=model_port, error_cls=ValueError),
        }
    except ValueError as exc:
        return EXIT_INPUT_ERROR, _error_summary(
            EXIT_INPUT_ERROR, "input", str(exc), run_id=run_id, incident_id=incident_id
        )

    # 1. Backend read-only login, incident/events, devices, and connectivity summary
    try:
        with agent_session(username, password, port=backend_port, mode=resolved_mode) as get:
            incident = read_incident(get, run_id, incident_id)
            devices_page = read_page(get, f"{base}/devices")
            connectivity = get(f"{base}/connectivity-summary")
    except BackendError as exc:
        return EXIT_BACKEND_ERROR, _error_summary(
            EXIT_BACKEND_ERROR, "backend", str(exc),
            run_id=run_id, incident_id=incident_id, mode=resolved_mode,
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return EXIT_BACKEND_ERROR, _error_summary(
            EXIT_BACKEND_ERROR, "backend", "後端事故、設備或連線摘要資料不一致",
            run_id=run_id, incident_id=incident_id, mode=resolved_mode,
        )

    events = incident["events"]
    device_ids = sorted({d["device_id"] for d in devices_page["items"] if isinstance(d, dict) and "device_id" in d})
    all_verified = all(row.get("device_verified") is True for row in events)

    # 2. Simulator context + waveform fetch + Model prediction & identity verification
    model_summaries = []
    skipped_waveforms = []
    try:
        with simulator_session(port=simulator_port, timeout=timeout, mode=resolved_mode) as sim:
            ctx = sim.get_context(run_id, incident_id=incident_id)
            with model_session(port=model_port, timeout=timeout, mode=resolved_mode) as mdl:
                waveform_events = [e for e in events if e.get("waveform_ref") is not None]
                for ev in events:
                    if ev.get("waveform_ref") is None:
                        skipped_waveforms.append({
                            "source_id": ev.get("source_id"),
                            "event_id": ev.get("event_id"),
                            "status": "SKIPPED",
                        })
                if not waveform_events:
                    return EXIT_SIMULATOR_ERROR, _error_summary(
                        EXIT_SIMULATOR_ERROR, "simulator", "事故事件未包含任何波形參考，無法執行模型探測",
                        run_id=run_id, incident_id=incident_id, mode=resolved_mode,
                    )
                for ev in waveform_events:
                    res = classify_event_waveform(ev, sim.get_waveform, mdl.predict)
                    if res["status"] in ("WAVEFORM_UNAVAILABLE", "WAVEFORM_MISMATCH", "INVALID_REF"):
                        return EXIT_SIMULATOR_ERROR, _error_summary(
                            EXIT_SIMULATOR_ERROR, "simulator", res["reason"],
                            run_id=run_id, incident_id=incident_id, mode=resolved_mode,
                        )
                    if res["status"] != "OK":
                        return EXIT_MODEL_ERROR, _error_summary(
                            EXIT_MODEL_ERROR, "model", res["reason"],
                            run_id=run_id, incident_id=incident_id, mode=resolved_mode,
                        )
                    ver = res.get("model_version") or ""
                    model_summaries.append({
                        "source_id": res["source_id"],
                        "event_id": res["event_id"],
                        "waveform_ref": res["waveform_ref"],
                        "model_version": ver,
                        "cause": res["cause"],
                        "confidence": res["confidence"],
                        "status": res["status"],
                        "identity_verified": (
                            res["run_id"] == run_id
                            and res["incident_id"] == incident_id
                            and res["source_id"] == ev["source_id"]
                            and res["event_id"] == ev["event_id"]
                            and res["waveform_ref"] == ev["waveform_ref"]
                        ),
                        "is_mock": ("mock" in ver.lower() or "stub" in ver.lower()),
                    })
    except SimulatorError as exc:
        return EXIT_SIMULATOR_ERROR, _error_summary(
            EXIT_SIMULATOR_ERROR, "simulator", str(exc),
            run_id=run_id, incident_id=incident_id, mode=resolved_mode,
        )
    except ModelError as exc:
        return EXIT_MODEL_ERROR, _error_summary(
            EXIT_MODEL_ERROR, "model", str(exc),
            run_id=run_id, incident_id=incident_id, mode=resolved_mode,
        )

    switch_ids = sorted(ctx["switches"].keys())
    has_sw04_device = "SW-04" in device_ids
    has_sw04_switch = "SW-04" in switch_ids
    sw04_aligned = has_sw04_device and has_sw04_switch

    limitations = [
        "本探測為唯讀整合檢查，不產生或提交草稿、不核准且不下達任何設備指令。",
    ]
    if any(m["is_mock"] for m in model_summaries):
        limitations.append(
            "模型服務回傳 mock/stub 結果（如固定 RAIN-002 mock），僅供契約與連線探測，非正式訓練模型。"
        )
    if not sw04_aligned:
        limitations.append(
            "目前批次設備註冊或模擬器快照未含自訂 S2 邊界開關 SW-04，與自訂 S2 情境（需 SW-04）不一致，不補造設備。"
        )

    summary = {
        "status": "ok",
        "exit_code": EXIT_OK,
        "read_only": True,
        "draft_submitted": False,
        "commands_issued": False,
        "network_mode": resolved_mode,
        "targets": targets,
        "scope": {"run_id": run_id, "incident_id": incident_id},
        "backend": {
            "event_count": incident["event_count"],
            "event_ids": [e["event_id"] for e in events],
            "all_devices_verified": all_verified,
            "registered_device_count": devices_page["total"],
            "registered_device_ids": device_ids,
            "phase": connectivity.get("phase"),
            "source_down": connectivity.get("source_down"),
        },
        "simulator": {
            "state_version": ctx["state_version"],
            "observed_at": ctx["observed_at"],
            "water_device_id": ctx["water_device_id"],
            "water_m": ctx["water_m"],
            "switch_ids": switch_ids,
            "blocked_devices": sorted(ctx["blocked_devices"]),
        },
        "model": model_summaries,
        "skipped_waveforms": skipped_waveforms,
        "sw04_registered": has_sw04_device,
        "sw04_in_context": has_sw04_switch,
        "limitations": limitations,
    }
    return EXIT_OK, summary


def main(argv=None, stdin=None):
    parser = argparse.ArgumentParser(
        description="唯讀整合探測：由 stdin 單行讀取專用 Agent 密碼，查驗 backend/simulator/model 契約，不提交草稿或發指令。"
    )
    parser.add_argument("--username", default="agent")
    parser.add_argument("--run-id", default="RAIN-002")
    parser.add_argument("--incident-id", default="INC-02")
    parser.add_argument("--mode", default=None, help="local 或 compose；預設讀取 GRIDTRACE_NETWORK_MODE")
    parser.add_argument("--backend-port", type=int, default=8000)
    parser.add_argument("--simulator-port", type=int, default=8003)
    parser.add_argument("--model-port", type=int, default=8002)
    parser.add_argument("--timeout", type=float, default=5.0)
    args = parser.parse_args(argv)

    try:
        password = read_password_stdin(stdin)
    except ValueError as exc:
        out = _error_summary(
            EXIT_INPUT_ERROR, "input", str(exc),
            run_id=args.run_id, incident_id=args.incident_id,
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return EXIT_INPUT_ERROR

    code, summary = run_probe(
        username=args.username,
        password=password,
        run_id=args.run_id,
        incident_id=args.incident_id,
        mode=args.mode,
        backend_port=args.backend_port,
        simulator_port=args.simulator_port,
        model_port=args.model_port,
        timeout=args.timeout,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
