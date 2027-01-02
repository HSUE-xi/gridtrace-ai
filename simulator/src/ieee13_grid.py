"""IEEE 13-Node Test Feeder 標準配電網 OpenDSS 模擬引擎（Phase 5）。

本模組載入官方標準 EPRI / OpenDSS IEEE 13-Node Test Feeder（``data/ieee13/IEEE13Nodeckt.dss``），
並以統一的 ``site_id``、``asset_id`` 與 ``TelemetrySnapshot`` 介面輸出結構化量測快照，
供共用定位引擎（``src/locator.py``）跨拓樸驗證。

設計原則：
1. 保留官方 ``IEEE13Nodeckt.dss`` 原文不修改，所有路徑經 ``resolve_project_path`` 相對解析。
2. 正確處理單相（611、652）、兩相（645、646、684）與低壓三相（634, 0.48 kV）節點，
   注入故障時依實際存在相別自動裁切並紀錄，避免建立不存在相別導致 OpenDSS 異常。
3. 依據 OpenDSS 元件端子實際節點順序（例如 ``632.3.2``）精準對應 A/B/C 相電流。
"""

from __future__ import annotations

import math
from copy import deepcopy
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
from typing import Any

from src.config_loader import (
    DEFAULT_FAULT_TYPES_REL,
    load_fault_catalog,
    load_grid_config,
    resolve_project_path,
)
from src.opendss_runtime import get_dss, run_on_opendss_thread
from src.schemas import (
    ActiveFaultSpec,
    FaultCatalog,
    GridStateSnapshot,
    LineMeasurement,
    SwitchMeasurement,
    TelemetrySnapshot,
)

DEFAULT_IEEE13_CONFIG_REL = Path("configs") / "ieee13_config.json"

_PHASE_LABELS = {1: "A", 2: "B", 3: "C"}
_ENERGIZED_PU_EPSILON = 1e-3
_CURRENT_ZERO_EPSILON = 1e-6
_IEEE13_INSTANCE_COUNTER = count(1)
_ACTIVE_IEEE13_INSTANCE_ID: int | None = None


def _extract_bus_nodes(bus_spec: str, fallback_phases: list[int]) -> list[int]:
    """從 OpenDSS bus 字串（例如 '632.3.2'）解析實際節點相別順序。"""
    parts = bus_spec.split(".")
    if len(parts) <= 1:
        return list(fallback_phases)
    nodes: list[int] = []
    for token in parts[1:]:
        if token.isdigit():
            phase = int(token)
            if phase in (1, 2, 3):
                nodes.append(phase)
    return nodes if nodes else list(fallback_phases)


class IEEE13Grid:
    """標準 IEEE 13-Node Test Feeder OpenDSS 模擬與量測封裝類別。"""

    def __init__(
        self,
        grid_config_path: str | Path = DEFAULT_IEEE13_CONFIG_REL,
        fault_types_path: str | Path = DEFAULT_FAULT_TYPES_REL,
    ) -> None:
        self._grid_config_path = Path(grid_config_path)
        self._fault_types_path = Path(fault_types_path)
        self._instance_id: int = next(_IEEE13_INSTANCE_COUNTER)

        self._config: dict[str, Any] = load_grid_config(self._grid_config_path)
        self._fault_catalog: FaultCatalog = load_fault_catalog(self._fault_types_path)
        self._site_id: str = str(self._config["site_id"])
        self._dss_entry_path: Path = resolve_project_path(
            self._config.get("dss_entry_file", "data/ieee13/IEEE13Nodeckt.dss")
        )
        if not self._dss_entry_path.exists():
            raise FileNotFoundError(f"找不到 IEEE 13-Bus OpenDSS 模型檔：{self._dss_entry_path}")

        self._switches_by_id: dict[str, dict[str, Any]] = {
            sw["asset_id"]: sw for sw in self._config["switches"]
        }
        self._sections_by_id: dict[str, dict[str, Any]] = {
            sec["asset_id"]: sec for sec in self._config["sections"]
        }

        self._switch_states: dict[str, bool] = {}
        self._active_faults: list[ActiveFaultSpec] = []
        self._load_scale: float = 1.0
        self._rated_current_overrides: dict[str, float] = {}
        self._last_fault_metadata: list[dict[str, Any]] = []
        self._fault_metadata_cache: dict[tuple[tuple[Any, ...], ...], list[dict[str, Any]]] = {}
        self._needs_rebuild: bool = True

        self.reset_to_baseline()

    # ------------------------------------------------------------------
    # 基本查詢與拓樸規格
    # ------------------------------------------------------------------

    @property
    def site_id(self) -> str:
        """回傳電網場域識別碼 site_id。"""
        return self._site_id

    @property
    def dss_entry_path(self) -> Path:
        """回傳 IEEE 13-Bus DSS 主檔路徑。"""
        return self._dss_entry_path

    def get_fault_catalog(self) -> FaultCatalog:
        """回傳由 configs/fault_types.json 載入之故障類別目錄複本。"""
        return self._fault_catalog.model_copy(deep=True)

    def get_topology_spec(self) -> dict[str, Any]:
        """回傳完整拓樸與限值設定（深複本），供定位模組讀取。"""
        spec = deepcopy(self._config)
        if self._rated_current_overrides:
            for sw in spec["switches"]:
                if sw["asset_id"] in self._rated_current_overrides:
                    sw["rated_current_a"] = self._rated_current_overrides[sw["asset_id"]]
            for sec in spec["sections"]:
                if sec["line_asset_id"] in self._rated_current_overrides:
                    sec["rated_current_a"] = self._rated_current_overrides[sec["line_asset_id"]]
                elif sec["asset_id"] in self._rated_current_overrides:
                    sec["rated_current_a"] = self._rated_current_overrides[sec["asset_id"]]
        spec["runtime_load_scale"] = self._load_scale
        return spec

    def get_switch_ids(self) -> list[str]:
        """回傳所有監測開關 asset_id 列表。"""
        return [sw["asset_id"] for sw in self._config["switches"]]

    def get_section_ids(self) -> list[str]:
        """回傳所有區段 asset_id 列表。"""
        return [sec["asset_id"] for sec in self._config["sections"]]

    def get_active_faults(self) -> list[ActiveFaultSpec]:
        """回傳目前啟用之故障清單複本。"""
        return [fault.model_copy(deep=True) for fault in self._active_faults]

    def get_last_fault_metadata(self) -> list[dict[str, Any]]:
        """回傳目前啟用故障之相別裁切與實際注入節點細節。"""
        return deepcopy(self._last_fault_metadata)

    # ------------------------------------------------------------------
    # 基準重置、開關控制與快照還原
    # ------------------------------------------------------------------

    def reset_to_baseline(self) -> None:
        """重置為官方標準 IEEE 13-Bus 基準無故障狀態。"""
        def _do() -> None:
            self._switch_states = {
                sw["asset_id"]: bool(sw["normally_closed"]) for sw in self._config["switches"]
            }
            self._active_faults = []
            self._last_fault_metadata = []
            self._load_scale = 1.0
            self._rated_current_overrides = {}
            self._rebuild_opendss_model()

        run_on_opendss_thread(_do)

    def get_switch_states(self) -> dict[str, bool]:
        """讀取所有監測開關（含實體開關與虛擬監測點）狀態。"""
        def _do() -> dict[str, bool]:
            dss = get_dss()
            self._ensure_model_loaded()
            states: dict[str, bool] = {}
            for sw_id, sw in self._switches_by_id.items():
                dss_elem = str(sw["dss_element"])
                dss.Circuit.SetActiveElement(dss_elem)
                is_enabled = bool(dss.CktElement.Enabled())
                term1_open = bool(dss.CktElement.IsOpen(1, 0))
                term2_open = bool(dss.CktElement.IsOpen(2, 0))
                states[sw_id] = is_enabled and (not term1_open) and (not term2_open)
            self._switch_states = dict(states)
            return states

        return run_on_opendss_thread(_do)

    def set_switch_state(self, switch_id: str, closed: bool) -> None:
        """切換指定開關狀態並同步至 OpenDSS 對應元件。"""
        if switch_id not in self._switches_by_id:
            available = ", ".join(self._switches_by_id.keys())
            raise KeyError(f"找不到開關 '{switch_id}'，可用開關：[{available}]")
        target_closed = bool(closed)

        def _do() -> None:
            self._ensure_model_loaded()
            self._apply_switch_command(switch_id, target_closed)
            self._switch_states[switch_id] = target_closed

        run_on_opendss_thread(_do)

    def set_load_scale(self, scale: float) -> None:
        """設定全域負載倍率（透過 OpenDSS LoadMult 調整）。"""
        if not math.isfinite(scale) or scale <= 0:
            raise ValueError(f"負載倍率必須為大於 0 的有限數值，收到：{scale}")

        def _do() -> None:
            dss = get_dss()
            prev_scale = self._load_scale
            try:
                self._load_scale = float(scale)
                self._ensure_model_loaded()
                dss.Solution.LoadMult(self._load_scale)
            except Exception:
                self._load_scale = prev_scale
                self._needs_rebuild = True
                raise

        run_on_opendss_thread(_do)

    def snapshot_state(self) -> GridStateSnapshot:
        """擷取完整可還原狀態快照。"""
        def _do() -> GridStateSnapshot:
            return GridStateSnapshot(
                site_id=self._site_id,
                switch_states=self.get_switch_states(),
                active_faults=self.get_active_faults(),
                load_scale=self._load_scale,
                rated_current_overrides=dict(self._rated_current_overrides),
            )

        return run_on_opendss_thread(_do)

    def restore_state(self, snapshot: GridStateSnapshot) -> None:
        """依快照完整還原 IEEE 13-Bus 狀態（含開關、故障與中繼 metadata），失敗時回滾記憶體狀態。"""
        if snapshot.site_id != self._site_id:
            raise ValueError(
                f"快照場域不符：預期 '{self._site_id}'，收到 '{snapshot.site_id}'"
            )
        unknown_switches = set(snapshot.switch_states) - set(self._switches_by_id)
        if unknown_switches:
            raise ValueError(f"快照包含未知開關：{sorted(unknown_switches)}")

        load_scale = float(snapshot.load_scale)
        if not math.isfinite(load_scale) or load_scale <= 0:
            raise ValueError(f"快照負載倍率必須為大於 0 的有限數值，收到：{snapshot.load_scale}")

        validated_overrides: dict[str, float] = {}
        for asset_id, val in snapshot.rated_current_overrides.items():
            rated_a = float(val)
            if not math.isfinite(rated_a) or rated_a <= 0:
                raise ValueError(
                    f"快照設備 '{asset_id}' 額定電流必須為大於 0 的有限數值，收到：{val}"
                )
            validated_overrides[str(asset_id)] = rated_a

        for fault in snapshot.active_faults:
            if not math.isfinite(float(fault.r_ohm)) or float(fault.r_ohm) <= 0:
                raise ValueError(
                    f"快照故障電阻 r_ohm 必須為大於 0 的有限數值，收到：{fault.r_ohm}"
                )

        expected_switches = {
            sw_id: bool(snapshot.switch_states.get(sw_id, sw["normally_closed"]))
            for sw_id, sw in self._switches_by_id.items()
        }

        def _do() -> None:
            prev_switches = dict(self._switch_states)
            prev_faults = [f.model_copy(deep=True) for f in self._active_faults]
            prev_meta = deepcopy(self._last_fault_metadata)
            prev_scale = self._load_scale
            prev_overrides = dict(self._rated_current_overrides)

            try:
                self._switch_states = dict(expected_switches)
                self._active_faults = [fault.model_copy(deep=True) for fault in snapshot.active_faults]
                cache_key = self._make_fault_cache_key(self._active_faults)
                if cache_key in self._fault_metadata_cache:
                    self._last_fault_metadata = deepcopy(self._fault_metadata_cache[cache_key])
                else:
                    self._last_fault_metadata = [
                        self._build_fault_metadata(fault) for fault in self._active_faults
                    ]
                self._load_scale = load_scale
                self._rated_current_overrides = dict(validated_overrides)
                self._rebuild_opendss_model()

                restored_switches = self.get_switch_states()
                if restored_switches != expected_switches:
                    raise RuntimeError(
                        f"OpenDSS 開關狀態還原不一致：預期 {expected_switches}，實際 {restored_switches}"
                    )
            except Exception:
                self._switch_states = prev_switches
                self._active_faults = prev_faults
                self._last_fault_metadata = prev_meta
                self._load_scale = prev_scale
                self._rated_current_overrides = prev_overrides
                self._needs_rebuild = True
                raise

        run_on_opendss_thread(_do)

    @staticmethod
    def _make_fault_cache_key(
        faults: list[ActiveFaultSpec],
    ) -> tuple[tuple[Any, ...], ...]:
        """建立故障清單之唯一快取鍵，用於 restore_state 精準還原 metadata。"""
        return tuple(
            (f.fault_asset_id, f.bus_name, f.fault_type, f.phases, f.r_ohm)
            for f in faults
        )

    def _build_fault_metadata(self, fault: ActiveFaultSpec) -> dict[str, Any]:
        """由外部構造之 ActiveFaultSpec 重建安全預設的故障中繼紀錄。"""
        sec = self._sections_by_id.get(fault.fault_asset_id, {})
        available_phases = [int(p) for p in sec.get("available_phases", [1, 2, 3])]
        applied_phases = _extract_bus_nodes(fault.bus_name, available_phases[: fault.phases])
        bus_base = fault.bus_name.split(".")[0]
        return {
            "fault_asset_id": fault.fault_asset_id,
            "fault_type": fault.fault_type,
            "fault_bus": bus_base,
            "available_phases": available_phases,
            "requested_phases": fault.phases,
            "applied_phases": applied_phases,
            "applied_phase_labels": [_PHASE_LABELS[p] for p in applied_phases],
            "bus_spec": fault.bus_name,
            "phase_clamped": False,
            "r_ohm": fault.r_ohm,
            "kv_ll": float(sec.get("kv_ll", self._config["base_kv"])),
        }

    # ------------------------------------------------------------------
    # 故障注入（含單相／兩相節點安全裁切）
    # ------------------------------------------------------------------

    def clear_faults(self) -> None:
        """清除所有注入故障並重建乾淨的基準電路。"""
        def _do() -> None:
            prev_faults = list(self._active_faults)
            prev_meta = deepcopy(self._last_fault_metadata)
            try:
                self._active_faults = []
                self._last_fault_metadata = []
                self._rebuild_opendss_model()
            except Exception:
                self._active_faults = prev_faults
                self._last_fault_metadata = prev_meta
                self._needs_rebuild = True
                raise

        run_on_opendss_thread(_do)

    def apply_fault(
        self,
        section_id: str,
        fault_type: str | None = None,
        r_ohm: float | None = None,
        phases: int | None = None,
        clear_existing: bool = True,
        target_phase: int | None = None,
    ) -> dict[str, Any]:
        """在指定區段故障節點注入故障，並自動對齊單／兩相實際相別。

        回傳本次故障注入的中繼紀錄（含請求相數、實際注入相別與是否裁切）。
        """
        if section_id not in self._sections_by_id:
            available = ", ".join(self._sections_by_id.keys())
            raise KeyError(f"找不到區段 '{section_id}'，可用區段：[{available}]")

        resolved_type = fault_type or self._fault_catalog.default_fault_type
        spec = self._fault_catalog.get_by_code(resolved_type)

        resolved_r_ohm = float(
            r_ohm if r_ohm is not None else spec.default_params.get("r_ohm", 0.1)
        )
        if not math.isfinite(resolved_r_ohm) or resolved_r_ohm <= 0:
            raise ValueError(f"故障電阻 r_ohm 必須為大於 0 的有限數值，收到：{resolved_r_ohm}")

        requested_phases = int(
            phases if phases is not None else spec.default_params.get("phases", 3)
        )
        if requested_phases not in (1, 2, 3):
            raise ValueError(f"故障相數 phases 必須為 1、2 或 3，收到：{requested_phases}")

        sec = self._sections_by_id[section_id]
        available_phases: list[int] = [int(p) for p in sec.get("available_phases", [1, 2, 3])]

        if target_phase is not None:
            if target_phase not in available_phases:
                raise ValueError(
                    f"區段 '{section_id}' 節點 {sec['fault_bus']} 不存在第 {target_phase} 相，"
                    f"可用相別為 {available_phases}"
                )
            ordered = [target_phase] + [p for p in available_phases if p != target_phase]
            selected_phases = ordered[: min(requested_phases, len(ordered))]
        else:
            selected_phases = available_phases[: min(requested_phases, len(available_phases))]

        selected_phases_sorted = sorted(selected_phases)
        applied_phase_count = len(selected_phases_sorted)
        phase_clamped = applied_phase_count < requested_phases
        bus_base = str(sec["fault_bus"])
        bus_spec = f"{bus_base}.{'.'.join(str(p) for p in selected_phases_sorted)}"

        fault_record = ActiveFaultSpec(
            fault_asset_id=section_id,
            bus_name=bus_spec,
            fault_type=resolved_type,
            phases=applied_phase_count,
            r_ohm=resolved_r_ohm,
        )
        meta = {
            "fault_asset_id": section_id,
            "fault_type": resolved_type,
            "fault_bus": bus_base,
            "available_phases": list(available_phases),
            "requested_phases": requested_phases,
            "applied_phases": selected_phases_sorted,
            "applied_phase_labels": [_PHASE_LABELS[p] for p in selected_phases_sorted],
            "bus_spec": bus_spec,
            "phase_clamped": phase_clamped,
            "r_ohm": resolved_r_ohm,
            "kv_ll": float(sec.get("kv_ll", self._config["base_kv"])),
        }

        def _do() -> dict[str, Any]:
            prev_faults = list(self._active_faults)
            prev_meta = deepcopy(self._last_fault_metadata)
            try:
                if clear_existing:
                    self._active_faults = [fault_record]
                    self._last_fault_metadata = [meta]
                else:
                    self._active_faults.append(fault_record)
                    self._last_fault_metadata.append(meta)

                self._rebuild_opendss_model()
                cache_key = self._make_fault_cache_key(self._active_faults)
                self._fault_metadata_cache[cache_key] = deepcopy(self._last_fault_metadata)
                return meta
            except Exception:
                self._active_faults = prev_faults
                self._last_fault_metadata = prev_meta
                self._needs_rebuild = True
                raise

        return run_on_opendss_thread(_do)

    # ------------------------------------------------------------------
    # 潮流求解與量測輸出
    # ------------------------------------------------------------------

    def solve_and_measure(self) -> TelemetrySnapshot:
        """執行 OpenDSS 潮流求解並回傳結構化 TelemetrySnapshot。"""
        return run_on_opendss_thread(self._solve_and_measure_on_thread)

    def _solve_and_measure_on_thread(self) -> TelemetrySnapshot:
        dss = get_dss()
        self._ensure_model_loaded()
        dss.Solution.LoadMult(self._load_scale)
        dss.Solution.Solve()
        converged = bool(dss.Solution.Converged())

        bus_voltages_pu, bus_phase_voltages_pu = self._measure_bus_voltages()
        switch_states = self.get_switch_states()
        switch_measurements, switch_currents_a, switch_phase_currents_a = self._measure_switches(
            switch_states
        )
        line_measurements, line_loading_pct = self._measure_lines(switch_measurements)

        energized_voltages = [
            v
            for bus_name, v in bus_voltages_pu.items()
            if bus_phase_voltages_pu.get(bus_name)
            and max(bus_phase_voltages_pu[bus_name].values()) > _ENERGIZED_PU_EPSILON
        ]
        min_v = round(min(energized_voltages), 4) if energized_voltages else None
        max_v = round(max(energized_voltages), 4) if energized_voltages else None

        all_loadings = [m.loading_pct for m in switch_measurements.values()] + [
            m.loading_pct for m in line_measurements.values()
        ]
        max_loading = round(max(all_loadings), 2) if all_loadings else 0.0

        anomalies = self._collect_anomalies(
            converged=converged,
            bus_voltages_pu=bus_voltages_pu,
            switch_measurements=switch_measurements,
            line_measurements=line_measurements,
            bus_phase_voltages_pu=bus_phase_voltages_pu,
        )

        primary_fault = self._active_faults[0] if self._active_faults else None
        return TelemetrySnapshot(
            site_id=self._site_id,
            timestamp_utc=datetime.now(timezone.utc).isoformat(),
            converged=converged,
            is_simulated=True,
            fault_asset_id=primary_fault.fault_asset_id if primary_fault else None,
            fault_type=primary_fault.fault_type if primary_fault else None,
            active_faults=self.get_active_faults(),
            bus_voltages_pu=bus_voltages_pu,
            bus_phase_voltages_pu=bus_phase_voltages_pu,
            switch_states=switch_states,
            switch_currents_a=switch_currents_a,
            switch_phase_currents_a=switch_phase_currents_a,
            switch_measurements=switch_measurements,
            line_loading_pct=line_loading_pct,
            line_measurements=line_measurements,
            min_energized_voltage_pu=min_v,
            max_energized_voltage_pu=max_v,
            max_loading_pct=max_loading,
            anomalies=anomalies,
        )

    # ------------------------------------------------------------------
    # 內部實作
    # ------------------------------------------------------------------

    def _ensure_model_loaded(self) -> None:
        """確認 OpenDSS 全域電路已載入本 IEEE 13-Bus 實例（W3：區分多個 IEEE13Grid 實例）。"""
        dss = get_dss()
        active_name = (dss.Circuit.Name() or "").lower()
        if (
            self._needs_rebuild
            or active_name != "ieee13nodeckt"
            or _ACTIVE_IEEE13_INSTANCE_ID != self._instance_id
        ):
            self._rebuild_opendss_model()

    def _run_dss(self, command: str) -> None:
        """執行單筆 OpenDSS 指令，若回傳錯誤立即拋出例外避免靜默失真。"""
        dss = get_dss()
        dss.Text.Command(command)
        err = dss.Error.Description()
        if err:
            raise RuntimeError(f"OpenDSS 指令執行失敗 [{command}]：{err}")

    def _rebuild_opendss_model(self) -> None:
        """以 Redirect 重建官方 IEEE13Nodeckt.dss（不變動程序 CWD）並套用開關與故障狀態。"""
        global _ACTIVE_IEEE13_INSTANCE_ID
        dss = get_dss()
        if hasattr(dss.Basic, "AllowChangeDir"):
            dss.Basic.AllowChangeDir(False)
        abs_path = str(self._dss_entry_path.resolve())
        self._run_dss("Clear")
        self._run_dss(f'Redirect "{abs_path}"')

        dss.Solution.LoadMult(self._load_scale)

        for sw_id, closed in self._switch_states.items():
            self._apply_switch_command(sw_id, bool(closed))

        for idx, fault in enumerate(self._active_faults, start=1):
            self._run_dss(self._format_fault_command(f"FLT_IEEE13_{idx}", fault))

        self._needs_rebuild = False
        _ACTIVE_IEEE13_INSTANCE_ID = self._instance_id

    def _format_fault_command(self, fault_name: str, fault: ActiveFaultSpec) -> str:
        """依故障類別之 fault_mode 產生 OpenDSS Fault 指令（W7：區分相間跨接與對地短路）。"""
        fault_mode = ""
        try:
            spec = self._fault_catalog.get_by_code(fault.fault_type)
            fault_mode = str(spec.default_params.get("fault_mode", ""))
        except KeyError:
            fault_mode = ""

        if fault.phases == 2 and fault_mode == "line_to_line" and "." in fault.bus_name:
            parts = fault.bus_name.split(".")
            bus_base = parts[0]
            nodes = parts[1:]
            if len(nodes) >= 2:
                return (
                    f"New Fault.{fault_name} phases=1 "
                    f"bus1={bus_base}.{nodes[0]} bus2={bus_base}.{nodes[1]} r={fault.r_ohm}"
                )
        return (
            f"New Fault.{fault_name} "
            f"bus1={fault.bus_name} "
            f"phases={fault.phases} "
            f"r={fault.r_ohm}"
        )

    def _apply_switch_command(self, switch_id: str, closed: bool) -> None:
        """對 OpenDSS 對應的 Line 或 Transformer 元件套用開關啟閉狀態。"""
        dss_elem = str(self._switches_by_id[switch_id]["dss_element"])
        if closed:
            self._run_dss(f"Close {dss_elem} term=1")
        else:
            self._run_dss(f"Open {dss_elem} term=1")

    def _measure_bus_voltages(self) -> tuple[dict[str, float], dict[str, dict[str, float]]]:
        """量測 IEEE 13-Bus 所有節點電壓（標么值 pu）。"""
        dss = get_dss()
        bus_voltages_pu: dict[str, float] = {}
        bus_phase_voltages_pu: dict[str, dict[str, float]] = {}

        for bus_name in dss.Circuit.AllBusNames():
            dss.Circuit.SetActiveBus(bus_name)
            nodes = dss.Bus.Nodes()
            mag_ang = dss.Bus.puVmagAngle()
            phase_map: dict[str, float] = {}
            for i, node in enumerate(nodes):
                if node in _PHASE_LABELS and 2 * i < len(mag_ang):
                    pu_val = float(mag_ang[2 * i])
                    phase_map[_PHASE_LABELS[node]] = round(pu_val, 4)
            bus_phase_voltages_pu[bus_name] = phase_map
            if phase_map:
                max_pu = max(phase_map.values())
                min_pu = min(phase_map.values())
                bus_voltages_pu[bus_name] = 0.0 if max_pu <= _ENERGIZED_PU_EPSILON else round(min_pu, 4)
            else:
                bus_voltages_pu[bus_name] = 0.0

        return bus_voltages_pu, bus_phase_voltages_pu

    def _measure_switches(
        self, switch_states: dict[str, bool]
    ) -> tuple[dict[str, SwitchMeasurement], dict[str, float], dict[str, dict[str, float]]]:
        """量測所有監測開關（Line 或 Transformer 高壓送端）相電流與負載率。"""
        dss = get_dss()
        measurements: dict[str, SwitchMeasurement] = {}
        max_currents: dict[str, float] = {}
        phase_currents_all: dict[str, dict[str, float]] = {}

        for sw_id, sw in self._switches_by_id.items():
            dss_elem = str(sw["dss_element"])
            rated_a = float(self._rated_current_overrides.get(sw_id, sw["rated_current_a"]))
            fallback_phases = [int(p) for p in sw.get("available_phases", [1, 2, 3])]

            dss.Circuit.SetActiveElement(dss_elem)
            bus_names = dss.CktElement.BusNames()
            term1_nodes = _extract_bus_nodes(bus_names[0] if bus_names else "", fallback_phases)
            n_conds_per_term = dss.CktElement.NumConductors()
            mag_ang = dss.CktElement.CurrentsMagAng()

            phase_map: dict[str, float] = {}
            for i, phase_num in enumerate(term1_nodes):
                if i < n_conds_per_term and phase_num in _PHASE_LABELS and 2 * i < len(mag_ang):
                    curr = float(mag_ang[2 * i])
                    if curr < _CURRENT_ZERO_EPSILON:
                        curr = 0.0
                    phase_map[_PHASE_LABELS[phase_num]] = round(curr, 2)

            max_curr = round(max(phase_map.values()), 2) if phase_map else 0.0
            loading_pct = round((max_curr / rated_a) * 100.0, 2) if rated_a > 0 else 0.0

            measurements[sw_id] = SwitchMeasurement(
                asset_id=sw_id,
                closed=bool(switch_states.get(sw_id, True)),
                phase_currents_a=phase_map,
                max_current_a=max_curr,
                rated_current_a=rated_a,
                loading_pct=loading_pct,
            )
            max_currents[sw_id] = max_curr
            phase_currents_all[sw_id] = phase_map

        return measurements, max_currents, phase_currents_all

    def _measure_lines(
        self, switch_measurements: dict[str, SwitchMeasurement]
    ) -> tuple[dict[str, LineMeasurement], dict[str, float]]:
        """依各區段對應送端監測點彙整線路負載率。"""
        line_measurements: dict[str, LineMeasurement] = {}
        line_loading_pct: dict[str, float] = {}

        for sec in self._config["sections"]:
            sec_id = str(sec["asset_id"])
            line_id = str(sec["line_asset_id"])
            up_sw_id = str(sec["upstream_switch_id"])
            sw_m = switch_measurements[up_sw_id]
            rated_a = float(
                self._rated_current_overrides.get(
                    line_id, self._rated_current_overrides.get(sec_id, sec["rated_current_a"])
                )
            )
            loading = round((sw_m.max_current_a / rated_a) * 100.0, 2) if rated_a > 0 else 0.0
            line_measurements[line_id] = LineMeasurement(
                asset_id=line_id,
                section_id=sec_id,
                max_current_a=sw_m.max_current_a,
                rated_current_a=rated_a,
                loading_pct=loading,
            )
            line_loading_pct[line_id] = loading

        return line_measurements, line_loading_pct

    def _collect_anomalies(
        self,
        converged: bool,
        bus_voltages_pu: dict[str, float],
        switch_measurements: dict[str, SwitchMeasurement],
        line_measurements: dict[str, LineMeasurement],
        bus_phase_voltages_pu: dict[str, dict[str, float]] | None = None,
    ) -> list[str]:
        """整理潮流不收斂、電壓越限或開關／線路過載異常訊息。"""
        anomalies: list[str] = []
        limits = self._config["limits"]
        v_min = float(limits["voltage_min_pu"])
        v_max = float(limits["voltage_max_pu"])
        max_load = float(limits["max_loading_pct"])

        if not converged:
            anomalies.append("OpenDSS 潮流未收斂")

        for bus_name, pu in bus_voltages_pu.items():
            if bus_phase_voltages_pu is not None:
                phase_map = bus_phase_voltages_pu.get(bus_name) or {}
                is_deenergized = (not phase_map) or max(phase_map.values()) <= _ENERGIZED_PU_EPSILON
            else:
                is_deenergized = pu <= _ENERGIZED_PU_EPSILON

            if is_deenergized:
                anomalies.append(f"節點 {bus_name} 失電 (0.0 pu)")
            elif pu < v_min:
                anomalies.append(f"節點 {bus_name} 電壓過低 ({pu:.4f} pu < {v_min:.2f} pu)")
            elif pu > v_max:
                anomalies.append(f"節點 {bus_name} 電壓過高 ({pu:.4f} pu > {v_max:.2f} pu)")

        for sw_id, m in switch_measurements.items():
            if m.loading_pct > max_load:
                anomalies.append(
                    f"監測開關 {sw_id} 過載 ({m.loading_pct:.2f}% > {max_load:.1f}%)"
                )

        for line_id, lm in line_measurements.items():
            if lm.loading_pct > max_load:
                anomalies.append(
                    f"區段線路 {line_id} 過載 ({lm.loading_pct:.2f}% > {max_load:.1f}%)"
                )

        return anomalies
