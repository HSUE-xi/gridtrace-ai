"""GridTrace AI v0.2 契約適配層（將 v0.2 HTTP/MQTT 規格橋接至 OpenDSS 核心引擎）。

設計原則：
1. 所有裝置對應、門檻與合成波形皆從 `configs/v02_mapping.json` 讀取，不寫死於主程式。
2. `POST /api/v1/trials` 透過 `RestorationPlanner` 呼叫真實 OpenDSS 潮流試算，
   並以 `try...finally` 完整還原狀態，試算絕不改動 `state_version` 與開關狀態。
3. 嚴格實作防重與衝突偵測：`run_id + request_id` 同內容回原結果、異內容回 409；
   `command_id` 全域唯一防重，重複指令直接回傳原結果且不重複操作開關。
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import TypeAdapter, ValidationError

from src.config_loader import load_json_config
from src.mqtt_publisher import derive_rain_event_ids
from src.opendss_runtime import run_on_opendss_thread
from src.restoration import RestorationPlanner
from src.schemas import RestorationPlan, SwitchAction
from src.six_section_grid import SixSectionGrid
from src.v02_schemas import (
    AgentContextResponse,
    ExecutionVerificationResponse,
    SafeId,
    SimulatorCommand,
    SimulatorQuery,
    SimulatorReply,
    TrialCheck,
    TrialPlanResult,
    TrialRequest,
    TrialResult,
    TrialStep,
    VerificationMeasurement,
    WaveformResponse,
    format_utc_rfc3339,
)

DEFAULT_V02_MAPPING_REL = Path("configs/v02_mapping.json")
_SAFE_ID_ADAPTER = TypeAdapter(SafeId)


def _validate_safe_id(value: str, field_name: str) -> str:
    try:
        return _SAFE_ID_ADAPTER.validate_python(value)
    except ValidationError as exc:
        raise HTTPException(422, f"路徑參數 {field_name} 格式不合法。") from exc


def _make_trial_id(request_id: str, index: int) -> str:
    """產生嚴格 <= 80 字元且穩定可重現的 trial_id。"""
    candidate = f"T-{request_id}-{index}"
    if len(candidate) <= 80:
        return candidate
    digest = hashlib.sha256(f"{request_id}:{index}".encode("utf-8")).hexdigest()[:10]
    suffix = f"-{digest}-{index}"
    max_prefix = 80 - 2 - len(suffix)
    return f"T-{request_id[:max_prefix]}{suffix}"


def _parse_rfc3339(ts: str) -> datetime:
    if not isinstance(ts, str) or not ts:
        raise ValueError("時間欄位必須為非空 RFC 3339 字串。")
    parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"時間欄位必須包含時區（RFC 3339）：{ts!r}")
    return parsed.astimezone(timezone.utc)


def _bool_to_switch_literal(closed: bool) -> str:
    return "CLOSED" if closed else "OPEN"


def rank_plans_v1(plans: list[TrialPlanResult]) -> list[TrialPlanResult]:
    """依 CONTRACT.md 固定排序 v1 排列方案。

    合格方案優先，依序比較：
    1. critical_sites 降序
    2. restored_users 降序
    3. len(steps) 升序
    4. plan_id 字典序升序
    不合格方案置於合格方案之後，依 plan_id 字典序排列。
    """

    def _sort_key(plan: TrialPlanResult) -> tuple[int, int, int, int, str]:
        if plan.passed:
            return (0, -plan.critical_sites, -plan.restored_users, len(plan.steps), plan.plan_id)
        return (1, 0, 0, 0, plan.plan_id)

    return sorted(plans, key=_sort_key)


class V02ContractAdapter:
    """維護單一模擬實例的 v0.2 狀態版本、防重快取與指令紀錄。"""

    def __init__(
        self,
        grid: SixSectionGrid,
        planner: RestorationPlanner,
        lock: Lock,
        activate_grid: Callable[[], None],
        save_state: Callable[[], None],
        invalidate_engine: Callable[[], None] | None = None,
        mapping_path: str | Path = DEFAULT_V02_MAPPING_REL,
    ) -> None:
        self._grid = grid
        self._planner = planner
        self._lock = lock
        self._activate_grid = activate_grid
        self._save_state = save_state
        self._invalidate_engine = invalidate_engine or (lambda: None)
        self._mapping: dict[str, Any] = load_json_config(mapping_path)

        self._state_version: int = int(self._mapping.get("initial_state_version", 1))
        self._trial_cache: dict[tuple[str, str], tuple[str, TrialResult]] = {}
        self._command_cache: dict[str, tuple[str, SimulatorReply]] = {}
        self._execution_last_completed: dict[tuple[str, str], datetime] = {}

        # 建立邏輯設備 ID <-> 內部 OpenDSS 資產 ID 雙向索引
        self._device_to_asset: dict[str, dict[str, Any]] = self._mapping["device_to_asset"]
        self._asset_to_device: dict[str, str] = {
            meta["asset_id"]: dev_id for dev_id, meta in self._device_to_asset.items()
        }
        self._switch_devices: list[str] = [
            dev_id for dev_id, meta in self._device_to_asset.items() if meta["kind"] == "switch"
        ]

    @property
    def state_version(self) -> int:
        return self._state_version

    def bump_state_version(self) -> int:
        """在呼叫端已持鎖並成功保存電網快照後遞增 state_version。"""
        self._state_version += 1
        return self._state_version

    def set_state_version(self, version: int) -> None:
        """於保存失敗回滾或重啟載入時設定 state_version。"""
        self._state_version = int(version)

    def export_persistent_state(self) -> dict[str, Any]:
        """匯出可供磁碟持久化之 v0.2 版本、指令防重、試算防重與執行時間紀錄。"""
        return {
            "state_version": int(self._state_version),
            "command_cache": {
                cmd_id: {"sig": sig, "reply": reply.model_dump(mode="json")}
                for cmd_id, (sig, reply) in self._command_cache.items()
            },
            "trial_cache": [
                {
                    "run_id": run_id,
                    "request_id": req_id,
                    "sig": sig,
                    "result": result.model_dump(mode="json"),
                }
                for (run_id, req_id), (sig, result) in self._trial_cache.items()
            ],
            "execution_last_completed": [
                {
                    "run_id": run_id,
                    "execution_id": exec_id,
                    "completed_at": format_utc_rfc3339(dt),
                }
                for (run_id, exec_id), dt in self._execution_last_completed.items()
            ],
        }

    def load_persistent_state(self, data: dict[str, Any]) -> None:
        """從持久化資料嚴格驗證並還原 state_version、防重快取與執行紀錄（B4）。"""
        if not isinstance(data, dict):
            raise ValueError("v0.2 持久化狀態格式無效。")

        required_keys = ("state_version", "command_cache", "trial_cache", "execution_last_completed")
        missing = [k for k in required_keys if k not in data]
        if missing:
            raise ValueError(f"v0.2 持久化狀態缺少必要欄位：{missing}")

        raw_version = data["state_version"]
        if isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 1:
            raise ValueError(f"v0.2 持久化 state_version 無效：{raw_version!r}")

        raw_commands = data["command_cache"]
        raw_trials = data["trial_cache"]
        raw_execs = data["execution_last_completed"]
        if not isinstance(raw_commands, dict):
            raise ValueError("v0.2 持久化 command_cache 必須為物件。")
        if not isinstance(raw_trials, list):
            raise ValueError("v0.2 持久化 trial_cache 必須為陣列。")
        if not isinstance(raw_execs, list):
            raise ValueError("v0.2 持久化 execution_last_completed 必須為陣列。")

        restored_commands: dict[str, tuple[str, SimulatorReply]] = {}
        for cmd_id, entry in raw_commands.items():
            if not isinstance(cmd_id, str) or not cmd_id or not isinstance(entry, dict):
                raise ValueError(f"command_cache 項目格式無效：{cmd_id!r}")
            sig = entry.get("sig")
            if not isinstance(sig, str) or not sig:
                raise ValueError(f"command_cache[{cmd_id!r}] 缺少有效 sig。")
            reply = SimulatorReply.model_validate(entry.get("reply"))
            if reply.command_id != cmd_id:
                raise ValueError(f"command_cache 鍵 {cmd_id!r} 與 reply.command_id {reply.command_id!r} 不符。")
            _parse_rfc3339(reply.completed_at)
            restored_commands[cmd_id] = (sig, reply)

        restored_trials: dict[tuple[str, str], tuple[str, TrialResult]] = {}
        for item in raw_trials:
            if not isinstance(item, dict):
                raise ValueError("trial_cache 項目必須為物件。")
            run_id = item.get("run_id")
            req_id = item.get("request_id")
            sig = item.get("sig")
            if (
                not isinstance(run_id, str)
                or not run_id
                or not isinstance(req_id, str)
                or not req_id
                or not isinstance(sig, str)
                or not sig
            ):
                raise ValueError("trial_cache 項目缺少有效的 run_id/request_id/sig。")
            result = TrialResult.model_validate(item.get("result"))
            if result.run_id != run_id or result.request_id != req_id:
                raise ValueError("trial_cache 鍵與 result.run_id/request_id 不符。")
            trial_key = (run_id, req_id)
            if trial_key in restored_trials:
                raise ValueError(f"trial_cache 包含重複鍵：{trial_key!r}")
            restored_trials[trial_key] = (sig, result)

        restored_execs: dict[tuple[str, str], datetime] = {}
        for item in raw_execs:
            if not isinstance(item, dict):
                raise ValueError("execution_last_completed 項目必須為物件。")
            run_id = item.get("run_id")
            exec_id = item.get("execution_id")
            completed_at = item.get("completed_at")
            if (
                not isinstance(run_id, str)
                or not run_id
                or not isinstance(exec_id, str)
                or not exec_id
                or not isinstance(completed_at, str)
                or not completed_at
            ):
                raise ValueError("execution_last_completed 項目缺少必要欄位。")
            exec_key = (run_id, exec_id)
            if exec_key in restored_execs:
                raise ValueError(f"execution_last_completed 包含重複鍵：{exec_key!r}")
            restored_execs[exec_key] = _parse_rfc3339(completed_at)

        # 全部驗證通過後才一次性覆寫記憶體狀態
        self._state_version = raw_version
        self._command_cache = restored_commands
        self._trial_cache = restored_trials
        self._execution_last_completed = restored_execs

    def _trace_energized_switches_for_sections(
        self,
        switch_states: dict[str, bool],
        target_sections: list[str],
    ) -> tuple[set[str], set[str]]:
        """對候選步驟套用後的開關狀態執行 BFS，回傳 (已受電區段集合, 這些區段供電路徑經過之開關集合)。"""
        topology = self._grid.get_topology_spec()
        switches_by_id = {str(sw["asset_id"]): sw for sw in topology["switches"]}
        sections_by_id = {str(sec["asset_id"]): sec for sec in topology["sections"]}

        sw_sections: dict[str, set[str]] = {sw_id: set() for sw_id in switches_by_id}
        sec_switches: dict[str, set[str]] = {sec_id: set() for sec_id in sections_by_id}

        for sw_id, sw in switches_by_id.items():
            if not bool(switch_states.get(sw_id, False)):
                continue
            for field in ("upstream_section_id", "downstream_section_id"):
                val = sw.get(field)
                if val and str(val) in sections_by_id:
                    s_id = str(val)
                    sw_sections[sw_id].add(s_id)
                    sec_switches[s_id].add(sw_id)
            for val in sw.get("connected_sections", []):
                if str(val) in sections_by_id:
                    s_id = str(val)
                    sw_sections[sw_id].add(s_id)
                    sec_switches[s_id].add(sw_id)

        # 以 BFS 記錄到達每個區段的路徑開關
        visited_sections: dict[str, set[str]] = {}
        queue: deque[tuple[str, set[str]]] = deque()
        for sw_id, sw in switches_by_id.items():
            if bool(sw.get("is_feeder_head", False)) and bool(switch_states.get(sw_id, False)):
                queue.append((sw_id, {sw_id}))

        visited_switches: set[str] = {item[0] for item in queue}
        while queue:
            curr_sw, path_switches = queue.popleft()
            for sec_id in sorted(sw_sections.get(curr_sw, set())):
                if sec_id not in visited_sections:
                    visited_sections[sec_id] = set(path_switches)
                    for next_sw in sorted(sec_switches.get(sec_id, set())):
                        if next_sw in visited_switches:
                            continue
                        visited_switches.add(next_sw)
                        queue.append((next_sw, path_switches | {next_sw}))

        energized: set[str] = set()
        used_switches: set[str] = set()
        for sec_id in target_sections:
            if sec_id in visited_sections:
                energized.add(sec_id)
                used_switches |= visited_sections[sec_id]
        return energized, used_switches

    def _resolve_switch_asset_id(self, device_id: str) -> str:
        """僅接受 v02_mapping.json 內已映射之 switch 裝置並轉為內部開關 asset_id。"""
        meta = self._device_to_asset.get(device_id)
        if meta is None:
            raise HTTPException(404, f"找不到已映射之開關設備 {device_id}。")
        if meta.get("kind") != "switch":
            raise HTTPException(422, f"設備 {device_id} 不是開關設備。")
        asset_id = str(meta["asset_id"])
        if asset_id not in self._grid.get_switch_ids():
            raise HTTPException(404, f"找不到開關設備 {device_id} 對應之電網資產 {asset_id}。")
        return asset_id

    def _device_label(self, asset_id: str) -> str:
        return self._asset_to_device.get(asset_id, asset_id)

    def _read_v02_switches(self) -> dict[str, str]:
        states = self._grid.get_switch_states()
        return {
            dev_id: _bool_to_switch_literal(states[self._device_to_asset[dev_id]["asset_id"]])
            for dev_id in self._switch_devices
            if self._device_to_asset[dev_id]["asset_id"] in states
        }

    def get_context(self, run_id: str) -> AgentContextResponse:
        """取得目前模擬電網上下文（對應 GET /api/v1/runs/{run_id}/context）。"""
        ctx = self._mapping["default_context"]
        water_threshold = float(self._mapping.get("default_water_threshold_m", 0.8))
        water_m = float(ctx["water_m"])
        blocked: list[str] = []
        if water_m >= water_threshold:
            # 依預設情境：水位達門檻即排除與水位計同區段的 SW-03
            water_dev = ctx["water_device_id"]
            water_loc = self._device_to_asset.get(water_dev, {}).get("location")
            for dev_id in self._switch_devices:
                if self._device_to_asset[dev_id].get("location") == water_loc:
                    blocked.append(dev_id)

        with self._lock:
            def _read_ctx() -> tuple[dict[str, str], int, str]:
                self._activate_grid()
                self._grid.solve_and_measure()
                return self._read_v02_switches(), self._state_version, format_utc_rfc3339()

            switches, current_version, observed_at = run_on_opendss_thread(_read_ctx)

        return AgentContextResponse(
            run_id=run_id,
            incident_id=ctx["incident_id"],
            state_version=current_version,
            observed_at=observed_at,
            rain_mm_h=float(ctx["rain_mm_h"]),
            water_m=water_m,
            water_device_id=ctx["water_device_id"],
            blocked_devices=blocked,
            switches=switches,
            spare_capacity_kw=float(ctx["spare_capacity_kw"]),
        )

    def get_waveform(self, run_id: str, waveform_ref: str) -> WaveformResponse:
        """取得合成瞬時波形（對應 GET /api/v1/runs/{run_id}/waveforms/{waveform_ref}）。"""
        wf = self._mapping.get("waveforms", {}).get(waveform_ref)
        if wf is None:
            raise HTTPException(404, f"找不到波形識別碼 {waveform_ref}。")
        default_run_id = str(self._mapping.get("default_run_id", "RAIN-002"))
        if run_id == default_run_id:
            event_id = wf["event_id"]
        elif waveform_ref == "WAVE-02":
            event_id = derive_rain_event_ids(run_id)[0]
        else:
            event_id = wf["event_id"]
        return WaveformResponse(
            run_id=run_id,
            incident_id=wf["incident_id"],
            source_id=wf["source_id"],
            event_id=event_id,
            waveform_ref=waveform_ref,
            sample_rate_hz=int(wf["sample_rate_hz"]),
            voltage_v=[float(v) for v in wf["voltage_v"]],
            current_a=[float(a) for a in wf["current_a"]],
        )

    def run_trial(self, request: TrialRequest) -> TrialResult:
        """執行復電方案 OpenDSS 試算（對應 POST /api/v1/trials）。

        保證：
        - `run_id + request_id` 同內容回原結果；同鍵異內容回 409。
        - 試算結束後完整還原電網開關／故障／倍率／額定狀態，且不改變 `state_version`。
        - 經過 `excluded_devices` 的方案標記 `passed=False`、`steps=[]`、`check=None`。
        """
        cache_key = (request.run_id, request.request_id)
        payload_sig = json.dumps(request.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)

        with self._lock:
            return run_on_opendss_thread(self._run_trial_locked, request, cache_key, payload_sig)

    def _run_trial_locked(
        self,
        request: TrialRequest,
        cache_key: tuple[str, str],
        payload_sig: str,
    ) -> TrialResult:
        cached = self._trial_cache.get(cache_key)
        if cached is not None:
            prev_sig, prev_result = cached
            if prev_sig != payload_sig:
                raise HTTPException(
                    409,
                    f"防重鍵 ({request.run_id}, {request.request_id}) 已存在但請求內容不同。",
                )
            return prev_result

        # 先處理防重快取（同鍵同內容回原結果，同鍵異內容回 409），
        # 再對新請求比對 state_version（過期版本回 409）
        if request.state_version != self._state_version:
            raise HTTPException(
                409,
                f"狀態版本已過期：請求版本 {request.state_version} != 目前版本 {self._state_version}。",
            )

        self._activate_grid()
        current_switches = self._grid.get_switch_states()
        excluded_set = set(request.excluded_devices)
        # B2：服務端主動檢查 evidence 中水位是否達門檻，絕不單靠呼叫端記得填 excluded_devices
        water_threshold = float(self._mapping.get("default_water_threshold_m", 0.8))
        ctx = self._mapping["default_context"]
        water_dev = ctx["water_device_id"]
        water_loc = self._device_to_asset.get(water_dev, {}).get("location")
        water_evidences = [
            float(ev.measurements.water_m)
            for ev in request.evidence
            if ev.measurements.water_m is not None
        ]
        # B5：若呼叫端未提供水位證據，一律沿用同版 context 的水位狀態作為安全底線，避免漏填繞過淹水禁令
        if water_evidences:
            high_water_triggered = any(w >= water_threshold for w in water_evidences)
        else:
            high_water_triggered = float(ctx.get("water_m", 0.0)) >= water_threshold
        if high_water_triggered and water_loc is not None:
            for dev_id in self._switch_devices:
                if self._device_to_asset[dev_id].get("location") == water_loc:
                    excluded_set.add(dev_id)

        # 也將邏輯設備 ID 對應的內部開關名稱加入排除比對集合
        excluded_internal = {
            self._device_to_asset[dev_id]["asset_id"]
            for dev_id in excluded_set
            if dev_id in self._device_to_asset
        }
        excluded_all = excluded_set | excluded_internal

        fault_section = self._mapping.get("default_fault_section", "S1")
        sec_meta = self._mapping.get("section_metrics", {}).get(
            fault_section,
            {"restored_users": 0, "critical_sites": 0, "meter_device_id": "MT-01"},
        )
        meter_dev_id = sec_meta["meter_device_id"]
        min_v = float(self._mapping.get("voltage_check_min_v", 209.0))
        max_v = float(self._mapping.get("voltage_check_max_v", 231.0))

        # 產生候選方案：P1 = 實際對 fault_section 的 OpenDSS 隔離與轉供方案；
        # 若有排除開關裝置（含水位自動排除），另建一個經過排除開關的對照候選 P2，清楚呈現排除理由。
        raw_plans = self._planner.generate_plans(fault_section)
        base_plan = raw_plans[0]
        candidate_plans: list[tuple[str, str, RestorationPlan]] = [
            ("P1", _make_trial_id(request.request_id, 1), base_plan)
        ]
        blocked_switch_devs: list[str] = []
        for dev_id in [*request.excluded_devices, *sorted(excluded_set)]:
            if dev_id in blocked_switch_devs:
                continue
            meta = self._device_to_asset.get(dev_id)
            if meta is not None and meta.get("kind") == "switch":
                blocked_switch_devs.append(dev_id)

        if blocked_switch_devs:
            blocked_dev = blocked_switch_devs[0]
            blocked_asset = str(self._device_to_asset[blocked_dev]["asset_id"])
            if blocked_asset in self._grid.get_switch_ids():
                alt_actions = [
                    *base_plan.all_actions,
                    SwitchAction(asset_id=blocked_asset, closed=True, reason=f"測試經過禁用裝置 {blocked_dev}"),
                ]
                alt_plan = RestorationPlan(
                    plan_id="P2",
                    site_id=self._grid.site_id,
                    fault_asset_id=fault_section,
                    description=f"經過禁用裝置 {blocked_dev} 之備選路徑",
                    isolation_actions=list(base_plan.isolation_actions),
                    restoration_actions=list(base_plan.restoration_actions),
                    all_actions=alt_actions,
                    isolated_assets=list(base_plan.isolated_assets),
                    restored_assets=list(base_plan.restored_assets),
                )
                candidate_plans.append(("P2", _make_trial_id(request.request_id, 2), alt_plan))

        evaluated: list[TrialPlanResult] = []
        for plan_id, trial_id, plan in candidate_plans:
            # 1. 檢查所有動作步驟是否皆為已註冊 v0.2 裝置 ID
            unregistered_steps = [
                act.asset_id for act in plan.all_actions if act.asset_id not in self._asset_to_device
            ]
            if unregistered_steps:
                evaluated.append(
                    TrialPlanResult(
                        plan_id=plan_id,
                        trial_id=trial_id,
                        passed=False,
                        steps=[],
                        reason=f"方案包含未註冊之開關步驟：{', '.join(unregistered_steps)}",
                        restored_users=0,
                        critical_sites=0,
                        peak_load_pct=None,
                        check=None,
                    )
                )
                continue

            # 2. 檢查直接動作步驟是否命中禁用清單
            hit_excluded: set[str] = {
                self._device_label(act.asset_id)
                for act in plan.all_actions
                if act.asset_id in excluded_all or self._device_label(act.asset_id) in excluded_set
            }

            # 3. 套用候選步驟後，從電源端驗證每個宣稱復電區段的實際供電路徑是否經過已閉合的禁用開關
            post_switches = dict(current_switches)
            for act in plan.all_actions:
                post_switches[act.asset_id] = bool(act.closed)
            _, path_switches = self._trace_energized_switches_for_sections(
                post_switches, list(plan.restored_assets)
            )
            for p_sw in path_switches:
                label = self._device_label(p_sw)
                if p_sw in excluded_all or label in excluded_set:
                    hit_excluded.add(label)

            if hit_excluded:
                evaluated.append(
                    TrialPlanResult(
                        plan_id=plan_id,
                        trial_id=trial_id,
                        passed=False,
                        steps=[],
                        reason=f"路徑經過禁用的 {', '.join(sorted(hit_excluded))}",
                        restored_users=0,
                        critical_sites=0,
                        peak_load_pct=None,
                        check=None,
                    )
                )
                continue

            # 呼叫真實 OpenDSS 試算（內建 snapshot/restore 防狀態汙染）
            try:
                sim_res = self._planner.evaluate_plan(plan, ensure_fault_applied=True)
            except Exception:
                self._invalidate_engine()
                raise
            if not sim_res.state_restored:
                self._invalidate_engine()
                raise HTTPException(500, "試算完成後電網狀態還原驗證失敗。")

            if sim_res.is_safe:
                steps: list[TrialStep] = []
                running_switches = dict(current_switches)
                for act in plan.all_actions:
                    target_closed = bool(act.closed)
                    if running_switches.get(act.asset_id) is target_closed:
                        continue
                    steps.append(
                        TrialStep(
                            device_id=self._device_label(act.asset_id),
                            target="CLOSED" if target_closed else "OPEN",
                        )
                    )
                    running_switches[act.asset_id] = target_closed
                has_restored = len(plan.restored_assets) > 0
                evaluated.append(
                    TrialPlanResult(
                        plan_id=plan_id,
                        trial_id=trial_id,
                        passed=True,
                        steps=steps,
                        reason=(
                            "OpenDSS 潮流試算通過（電壓 0.95–1.05 pu、負載率 <= 100%），避開禁用裝置"
                            if has_restored
                            else "末端故障區段已完成隔離且無轉供區段，維持聯絡開關開啟"
                        ),
                        restored_users=int(sec_meta["restored_users"]) if has_restored else 0,
                        critical_sites=int(sec_meta["critical_sites"]) if has_restored else 0,
                        peak_load_pct=round(float(sim_res.max_loading_pct), 2),
                        check=(
                            TrialCheck(
                                device_id=meter_dev_id,
                                min_voltage_v=min_v,
                                max_voltage_v=max_v,
                            )
                            if has_restored
                            else None
                        ),
                    )
                )
            else:
                reason_text = "；".join(sim_res.violations[:3]) or "OpenDSS 潮流試算未通過安全限制"
                raw_loading = float(sim_res.max_loading_pct)
                safe_peak_load = (
                    round(raw_loading, 2)
                    if math.isfinite(raw_loading) and raw_loading >= 0.0
                    else None
                )
                evaluated.append(
                    TrialPlanResult(
                        plan_id=plan_id,
                        trial_id=trial_id,
                        passed=False,
                        steps=[],
                        reason=reason_text,
                        restored_users=0,
                        critical_sites=0,
                        peak_load_pct=safe_peak_load,
                        check=None,
                    )
                )

        ranked = rank_plans_v1(evaluated)
        result = TrialResult(
            run_id=request.run_id,
            incident_id=request.incident_id,
            request_id=request.request_id,
            state_version=self._state_version,
            plans=ranked,
        )
        self._trial_cache[cache_key] = (payload_sig, result)
        try:
            self._save_state()
        except Exception:
            self._trial_cache.pop(cache_key, None)
            raise
        return result

    def execute_command(self, command: SimulatorCommand) -> SimulatorReply:
        """執行單步開關指令（對應 MQTT commands -> replies，並提供 HTTP 測試端點）。"""
        payload_sig = json.dumps(command.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
        with self._lock:
            return run_on_opendss_thread(self._execute_command_locked, command, payload_sig)

    def _execute_command_locked(
        self,
        command: SimulatorCommand,
        payload_sig: str,
    ) -> SimulatorReply:
        cached = self._command_cache.get(command.command_id)
        if cached is not None:
            prev_sig, prev_reply = cached
            if prev_sig != payload_sig:
                raise HTTPException(
                    409,
                    f"指令 ID {command.command_id} 已存在但內容不同。",
                )
            return prev_reply

        asset_id = self._resolve_switch_asset_id(command.device_id)
        self._activate_grid()
        previous = self._grid.snapshot_state()
        target_closed = command.target == "CLOSED"

        prev_version = self._state_version
        exec_key = (command.run_id, command.execution_id)
        had_prev_exec = exec_key in self._execution_last_completed
        prev_dt = self._execution_last_completed.get(exec_key)

        try:
            self._grid.set_switch_state(asset_id, target_closed)
            telemetry = self._grid.solve_and_measure()
            if not telemetry.converged:
                raise HTTPException(503, "OpenDSS 潮流未收斂，無法確認開關操作結果，已還原狀態。")
            actual_closed = telemetry.switch_states[asset_id]
            actual_literal = _bool_to_switch_literal(actual_closed)
            status = "SUCCEEDED" if actual_literal == command.target else "FAILED"

            completed_dt = datetime.now(timezone.utc)
            if prev_dt is not None and completed_dt < prev_dt:
                completed_dt = prev_dt

            reply = SimulatorReply(
                run_id=command.run_id,
                execution_id=command.execution_id,
                command_id=command.command_id,
                step=command.step,
                device_id=command.device_id,
                target=command.target,
                status=status,
                actual=actual_literal,
                completed_at=format_utc_rfc3339(completed_dt),
            )

            if status == "SUCCEEDED":
                self._state_version = prev_version + 1
                self._execution_last_completed[exec_key] = completed_dt
                self._command_cache[command.command_id] = (payload_sig, reply)
                # 同步保存記憶體快照與可選磁碟狀態；若失敗則完整回滾版本、快取與電網狀態
                self._save_state()
            else:
                self._grid.restore_state(previous)
                self._command_cache[command.command_id] = (payload_sig, reply)
                self._save_state()
        except Exception:
            self._state_version = prev_version
            self._command_cache.pop(command.command_id, None)
            if had_prev_exec and prev_dt is not None:
                self._execution_last_completed[exec_key] = prev_dt
            else:
                self._execution_last_completed.pop(exec_key, None)
            try:
                self._grid.restore_state(previous)
            except Exception:
                self._invalidate_engine()
                raise
            raise

        return reply

    def query_command(self, query: SimulatorQuery) -> SimulatorReply:
        """查詢原指令執行結果（對應 MQTT queries -> replies）。"""
        with self._lock:
            cached = self._command_cache.get(query.command_id)
            if cached is None:
                raise HTTPException(404, f"找不到指令紀錄 {query.command_id}（UNKNOWN）。")
            _, reply = cached
            if reply.run_id != query.run_id or reply.execution_id != query.execution_id:
                raise HTTPException(409, f"指令 {query.command_id} 的 run_id 或 execution_id 不符。")
            return reply

    def verify_execution(self, run_id: str, execution_id: str) -> ExecutionVerificationResponse:
        """重讀全新 OpenDSS 快照確認復電（未知執行回 404，未收斂回 503，不捏造未來時間）。"""
        with self._lock:
            return run_on_opendss_thread(self._verify_execution_locked, run_id, execution_id)

    def _verify_execution_locked(
        self,
        run_id: str,
        execution_id: str,
    ) -> ExecutionVerificationResponse:
        last_done = self._execution_last_completed.get((run_id, execution_id))
        if last_done is None:
            raise HTTPException(
                404,
                f"找不到執行紀錄 ({run_id}, {execution_id})，無法提供復電驗證快照。",
            )

        self._activate_grid()
        telemetry = self._grid.solve_and_measure()
        if not telemetry.converged:
            raise HTTPException(503, "OpenDSS 潮流未收斂，無法提供可信復電驗證快照。")
        switches = self._read_v02_switches()

        # B5：檢核全網負載率不可過載或為非有限值，避免驗證快照掩蓋過載
        max_loading_limit = float(
            self._grid.get_topology_spec().get("limits", {}).get("max_loading_pct", 100.0)
        )
        if not math.isfinite(float(telemetry.max_loading_pct)) or float(telemetry.max_loading_pct) > max_loading_limit:
            raise HTTPException(
                503,
                f"電網設備負載率異常或過載（{telemetry.max_loading_pct} % > {max_loading_limit} %），無法確認復電安全。",
            )

        # 將 OpenDSS 標么值 (pu) 換算為 v0.2 範例約定之低壓側等效伏特值（基準 220 V）
        nominal_v = float(self._mapping.get("nominal_low_voltage_v", 220.0))
        min_v_limit = float(self._mapping.get("voltage_check_min_v", 209.0))
        max_v_limit = float(self._mapping.get("voltage_check_max_v", 231.0))
        meter_devices = [
            dev_id for dev_id, meta in self._device_to_asset.items() if meta["kind"] == "meter"
        ]
        measurements: list[VerificationMeasurement] = []
        for dev_id in meter_devices:
            bus_name = self._device_to_asset[dev_id]["asset_id"]
            phase_map = telemetry.bus_phase_voltages_pu.get(bus_name)
            if not phase_map or any(
                not math.isfinite(float(v)) or float(v) <= 1e-3 for v in phase_map.values()
            ):
                raise HTTPException(503, f"電表節點 {dev_id} ({bus_name}) 存在缺相或非有限電壓量測。")
            if len(phase_map) < 3 or not {"A", "B", "C"}.issubset(set(phase_map.keys())):
                raise HTTPException(503, f"電表節點 {dev_id} ({bus_name}) 相別量測不完整（缺少 A/B/C 相）。")
            # B9：逐相檢查上下限（含過壓），避免 min_phase 掩蓋單相過壓（例如 220/220/240 V）
            for phase_label, p_pu in phase_map.items():
                p_v = float(p_pu) * nominal_v
                if p_v < min_v_limit or p_v > max_v_limit:
                    raise HTTPException(
                        503,
                        f"電表節點 {dev_id} ({bus_name}) {phase_label}相電壓越限："
                        f"{p_v:.2f} V（允許範圍 {min_v_limit:.1f}–{max_v_limit:.1f} V）。",
                    )
            pu = telemetry.bus_voltages_pu.get(bus_name)
            if pu is None or not math.isfinite(float(pu)):
                raise HTTPException(503, f"電表節點 {dev_id} ({bus_name}) 缺少有效電壓量測。")
            measurements.append(
                VerificationMeasurement(
                    device_id=dev_id,
                    voltage_v=round(float(pu) * nominal_v, 2),
                )
            )

        now_dt = datetime.now(timezone.utc)
        if now_dt <= last_done:
            raise HTTPException(503, "驗證觀測時間未晚於最後一步完成時間，請稍後重試。")

        return ExecutionVerificationResponse(
            run_id=run_id,
            execution_id=execution_id,
            observed_at=format_utc_rfc3339(now_dt),
            switches=switches,
            measurements=measurements,
        )


def build_v02_router(
    adapter: V02ContractAdapter,
    *,
    control_auth_dependency: Callable[..., Any],
) -> APIRouter:
    """建立掛載於 `/api/v1` 之 v0.2 契約路由器（W1：強制要求傳入控制端點授權依賴）。"""
    if control_auth_dependency is None:
        raise ValueError("build_v02_router 必須提供 control_auth_dependency 以保護開關控制端點。")
    router = APIRouter(prefix="/api/v1", tags=["gridtrace-v0.2"])
    control_deps = [Depends(control_auth_dependency)]

    @router.get("/runs/{run_id}/context", response_model=AgentContextResponse)
    def v02_get_context(run_id: str) -> AgentContextResponse:
        return adapter.get_context(_validate_safe_id(run_id, "run_id"))

    @router.get("/runs/{run_id}/waveforms/{waveform_ref}", response_model=WaveformResponse)
    def v02_get_waveform(run_id: str, waveform_ref: str) -> WaveformResponse:
        return adapter.get_waveform(
            _validate_safe_id(run_id, "run_id"),
            _validate_safe_id(waveform_ref, "waveform_ref"),
        )

    @router.post("/trials", response_model=TrialResult)
    def v02_run_trial(request: TrialRequest) -> TrialResult:
        return adapter.run_trial(request)

    @router.post("/commands", response_model=SimulatorReply, dependencies=control_deps)
    def v02_execute_command(command: SimulatorCommand) -> SimulatorReply:
        return adapter.execute_command(command)

    @router.post("/queries", response_model=SimulatorReply, dependencies=control_deps)
    def v02_query_command(query: SimulatorQuery) -> SimulatorReply:
        return adapter.query_command(query)

    @router.get(
        "/runs/{run_id}/executions/{execution_id}/verification",
        response_model=ExecutionVerificationResponse,
    )
    def v02_verify_execution(run_id: str, execution_id: str) -> ExecutionVerificationResponse:
        return adapter.verify_execution(
            _validate_safe_id(run_id, "run_id"),
            _validate_safe_id(execution_id, "execution_id"),
        )

    return router
