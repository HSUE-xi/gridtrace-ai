"""六區段 11.4 kV 雙饋線 OpenDSS 配電網模擬引擎（Phase 1 核心介面）。

本模組提供可被 Phase 2（故障定位）、Phase 3（隔離復電試算）與 Phase 4（FastAPI 服務）
直接複用之電網操作與量測 API，並確保：
1. 所有電網拓樸與故障類別皆由 configs/ 動態載入，不寫死於主程式。
2. 所有位置識別統一使用 site_id、asset_id。
3. snapshot_state() / restore_state() 完整保存與還原 OpenDSS 開關啟停、故障與負載倍率，
   杜絕復電試算造成狀態汙染。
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
    DEFAULT_GRID_CONFIG_REL,
    load_fault_catalog,
    load_grid_config,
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

_PHASE_LABELS = {1: "A", 2: "B", 3: "C"}
_ENERGIZED_PU_EPSILON = 1e-3
_CURRENT_ZERO_EPSILON = 1e-6
_INSTANCE_COUNTER = count(1)


class SixSectionGrid:
    """六區段 11.4 kV 雙饋線（F1: S1-S3, F2: S4-S6, 常開聯絡開關 SW_TIE）模擬電網。"""

    def __init__(
        self,
        grid_config_path: str | Path = DEFAULT_GRID_CONFIG_REL,
        fault_types_path: str | Path = DEFAULT_FAULT_TYPES_REL,
    ) -> None:
        self._grid_config_path = Path(grid_config_path)
        self._fault_types_path = Path(fault_types_path)

        self._config: dict[str, Any] = load_grid_config(self._grid_config_path)
        self._fault_catalog: FaultCatalog = load_fault_catalog(self._fault_types_path)
        self._site_id: str = str(self._config["site_id"])
        self._dss_model_name: str = f"six_section_11kv_{next(_INSTANCE_COUNTER)}"

        self._switches_by_id: dict[str, dict[str, Any]] = {
            sw["asset_id"]: sw for sw in self._config["switches"]
        }
        self._sections_by_id: dict[str, dict[str, Any]] = {
            sec["asset_id"]: sec for sec in self._config["sections"]
        }
        self._lines_by_id: dict[str, dict[str, Any]] = {
            sec["line_asset_id"]: sec for sec in self._config["sections"]
        }
        self._ordered_buses: list[str] = self._collect_ordered_buses()

        self._switch_states: dict[str, bool] = {}
        self._active_faults: list[ActiveFaultSpec] = []
        self._load_scale: float = 1.0
        self._rated_current_overrides: dict[str, float] = {}
        self._needs_rebuild: bool = True

        self.reset_to_baseline()

    # ------------------------------------------------------------------
    # 基本查詢與拓樸規格
    # ------------------------------------------------------------------

    @property
    def site_id(self) -> str:
        """回傳電網場域識別碼 site_id。"""
        return self._site_id

    def get_fault_catalog(self) -> FaultCatalog:
        """回傳由 configs/fault_types.json 載入之故障類別目錄複本。"""
        return self._fault_catalog.model_copy(deep=True)

    def get_topology_spec(self) -> dict[str, Any]:
        """回傳完整拓樸與限值設定（深複本），供定位與復電模組讀取。"""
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
        """回傳所有開關 asset_id 列表。"""
        return [sw["asset_id"] for sw in self._config["switches"]]

    def get_section_ids(self) -> list[str]:
        """回傳所有區段 asset_id 列表。"""
        return [sec["asset_id"] for sec in self._config["sections"]]

    def get_active_faults(self) -> list[ActiveFaultSpec]:
        """回傳目前注入中之故障清單複本。"""
        return [fault.model_copy(deep=True) for fault in self._active_faults]

    def get_load_scale(self) -> float:
        """回傳目前全域負載倍率。"""
        return self._load_scale

    def get_rated_current_overrides(self) -> dict[str, float]:
        """回傳目前額定電流覆寫對照表複本。"""
        return dict(self._rated_current_overrides)

    # ------------------------------------------------------------------
    # 基準重置、開關控制與限額覆寫
    # ------------------------------------------------------------------

    def reset_to_baseline(self) -> None:
        """重置電網至設定檔預設正常狀態（無故障、聯絡開關常開、負載倍率 1.0）。"""
        def _do() -> None:
            self._switch_states = {
                sw["asset_id"]: bool(sw["normally_closed"]) for sw in self._config["switches"]
            }
            self._active_faults = []
            self._load_scale = 1.0
            self._rated_current_overrides = {}
            self._rebuild_opendss_model()

        run_on_opendss_thread(_do)

    def get_switch_states(self) -> dict[str, bool]:
        """從 OpenDSS 引擎即時讀取所有開關狀態（True=閉合，False=開啟）。"""
        def _do() -> dict[str, bool]:
            dss = get_dss()
            self._ensure_model_loaded()
            states: dict[str, bool] = {}
            for sw_id in self._switches_by_id:
                dss.Circuit.SetActiveElement(f"Line.{sw_id}")
                is_enabled = bool(dss.CktElement.Enabled())
                term1_open = bool(dss.CktElement.IsOpen(1, 0))
                term2_open = bool(dss.CktElement.IsOpen(2, 0))
                states[sw_id] = is_enabled and (not term1_open) and (not term2_open)
            self._switch_states = dict(states)
            return states

        return run_on_opendss_thread(_do)

    def set_switch_state(self, switch_id: str, closed: bool) -> None:
        """切換指定開關之閉合／開啟狀態並同步至 OpenDSS。"""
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
        """設定全域負載倍率（供高負載正常測試或復電超限驗證使用）。"""
        if not math.isfinite(scale) or scale <= 0:
            raise ValueError(f"負載倍率必須為大於 0 的有限數值，收到：{scale}")

        def _do() -> None:
            prev_scale = self._load_scale
            try:
                self._load_scale = float(scale)
                self._needs_rebuild = True
                self._rebuild_opendss_model()
            except Exception:
                self._load_scale = prev_scale
                self._needs_rebuild = True
                raise

        run_on_opendss_thread(_do)

    def set_rated_current_override(self, asset_id: str, rated_current_a: float) -> None:
        """暫時覆寫特定開關、線路或區段之額定電流（安培），用於降額安全試算。"""
        valid_ids = (
            set(self._switches_by_id)
            | set(self._sections_by_id)
            | set(self._lines_by_id)
        )
        if asset_id not in valid_ids:
            raise KeyError(f"找不到設備 '{asset_id}'，無法覆寫額定電流。")
        if not math.isfinite(rated_current_a) or rated_current_a <= 0:
            raise ValueError(f"額定電流必須為大於 0 的有限數值，收到：{rated_current_a}")

        def _do() -> None:
            prev_overrides = dict(self._rated_current_overrides)
            try:
                self._rated_current_overrides[asset_id] = float(rated_current_a)
                self._needs_rebuild = True
                self._rebuild_opendss_model()
            except Exception:
                self._rated_current_overrides = prev_overrides
                self._needs_rebuild = True
                raise

        run_on_opendss_thread(_do)

    def clear_rated_current_overrides(self) -> None:
        """清除所有額定電流覆寫並恢復設定檔原始額定值。"""
        def _do() -> None:
            if self._rated_current_overrides:
                prev_overrides = dict(self._rated_current_overrides)
                try:
                    self._rated_current_overrides.clear()
                    self._needs_rebuild = True
                    self._rebuild_opendss_model()
                except Exception:
                    self._rated_current_overrides = prev_overrides
                    self._needs_rebuild = True
                    raise

        run_on_opendss_thread(_do)

    # ------------------------------------------------------------------
    # 狀態快照與還原（防狀態汙染鐵律）
    # ------------------------------------------------------------------

    def snapshot_state(self) -> GridStateSnapshot:
        """擷取目前 OpenDSS 電網完整狀態快照（含每個開關狀態、故障、負載倍率與額定電流覆寫）。"""
        def _do() -> GridStateSnapshot:
            live_switches = self.get_switch_states()
            return GridStateSnapshot(
                site_id=self._site_id,
                switch_states=dict(live_switches),
                active_faults=[fault.model_copy(deep=True) for fault in self._active_faults],
                load_scale=self._load_scale,
                rated_current_overrides=dict(self._rated_current_overrides),
            )

        return run_on_opendss_thread(_do)

    def restore_state(self, snapshot: GridStateSnapshot) -> None:
        """完整還原 OpenDSS 電網至指定快照狀態並驗證開關狀態完全一致。"""
        if snapshot.site_id != self._site_id:
            raise ValueError(
                f"快照 site_id 不符：預期 '{self._site_id}'，收到 '{snapshot.site_id}'"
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
            prev_scale = self._load_scale
            prev_overrides = dict(self._rated_current_overrides)
            try:
                self._switch_states = dict(expected_switches)
                self._active_faults = [
                    fault.model_copy(deep=True) for fault in snapshot.active_faults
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
                self._load_scale = prev_scale
                self._rated_current_overrides = prev_overrides
                self._needs_rebuild = True
                raise

        run_on_opendss_thread(_do)

    # ------------------------------------------------------------------
    # 故障注入與清除
    # ------------------------------------------------------------------

    def apply_fault(
        self,
        section_id: str,
        fault_type: str | None = None,
        r_ohm: float | None = None,
        phases: int | None = None,
        clear_existing: bool = True,
    ) -> None:
        """對指定區段注入故障（故障類型與預設參數由 configs/fault_types.json 動態讀取）。"""
        if section_id not in self._sections_by_id:
            available = ", ".join(self._sections_by_id.keys())
            raise KeyError(f"找不到區段 '{section_id}'，可用區段：[{available}]")

        resolved_type = fault_type or self._fault_catalog.default_fault_type
        fault_spec = self._fault_catalog.get_by_code(resolved_type)

        resolved_r = (
            float(r_ohm)
            if r_ohm is not None
            else float(fault_spec.default_params.get("r_ohm", 0.1))
        )
        if not math.isfinite(resolved_r) or resolved_r <= 0:
            raise ValueError(f"故障電阻 r_ohm 必須為大於 0 的有限數值，收到：{resolved_r}")

        resolved_phases = (
            int(phases)
            if phases is not None
            else int(fault_spec.default_params.get("phases", 3))
        )
        if resolved_phases not in (1, 2, 3):
            raise ValueError(f"故障相數 phases 必須為 1、2 或 3，收到：{resolved_phases}")

        section = self._sections_by_id[section_id]
        fault_bus = str(section.get("fault_bus") or section["bus2"])

        new_fault = ActiveFaultSpec(
            fault_asset_id=section_id,
            bus_name=fault_bus,
            fault_type=resolved_type,
            phases=resolved_phases,
            r_ohm=resolved_r,
        )
        def _do() -> None:
            prev_faults = list(self._active_faults)
            try:
                if clear_existing:
                    self._active_faults = [new_fault]
                else:
                    self._active_faults.append(new_fault)

                self._rebuild_opendss_model()
            except Exception:
                self._active_faults = prev_faults
                self._needs_rebuild = True
                raise

        run_on_opendss_thread(_do)

    def clear_faults(self) -> None:
        """清除所有注入故障並重建乾淨 OpenDSS 電路（保留目前開關與負載倍率）。"""
        def _do() -> None:
            if self._active_faults:
                prev_faults = list(self._active_faults)
                try:
                    self._active_faults = []
                    self._rebuild_opendss_model()
                except Exception:
                    self._active_faults = prev_faults
                    self._needs_rebuild = True
                    raise

        run_on_opendss_thread(_do)

    # ------------------------------------------------------------------
    # 潮流求解與量測快照輸出
    # ------------------------------------------------------------------

    def solve_and_measure(self) -> TelemetrySnapshot:
        """執行 OpenDSS 潮流求解並回傳結構化 TelemetrySnapshot 量測快照。"""
        return run_on_opendss_thread(self._solve_and_measure_on_thread)

    def _solve_and_measure_on_thread(self) -> TelemetrySnapshot:
        dss = get_dss()
        self._ensure_model_loaded()
        dss.Solution.Solve()
        converged = bool(dss.Solution.Converged())

        limits = self._config["limits"]
        v_min_limit = float(limits["voltage_min_pu"])
        v_max_limit = float(limits["voltage_max_pu"])
        loading_limit = float(limits["max_loading_pct"])

        # 1. 讀取所有節點逐相電壓標么值
        bus_phase_voltages_pu: dict[str, dict[str, float]] = {}
        bus_voltages_pu: dict[str, float] = {}
        energized_phase_voltages: list[float] = []
        anomalies: list[str] = []

        if not converged:
            anomalies.append("OpenDSS 潮流計算未收斂。")

        for bus_name in self._ordered_buses:
            dss.Circuit.SetActiveBus(bus_name)
            nodes = list(dss.Bus.Nodes())
            pu_mag_ang = list(dss.Bus.puVmagAngle())
            phase_map: dict[str, float] = {}
            for idx, node_num in enumerate(nodes):
                if 2 * idx < len(pu_mag_ang):
                    label = _PHASE_LABELS.get(int(node_num), f"P{node_num}")
                    v_pu = round(float(pu_mag_ang[2 * idx]), 6)
                    phase_map[label] = v_pu
            bus_phase_voltages_pu[bus_name] = phase_map

            if phase_map:
                max_phase = max(phase_map.values())
                min_phase = min(phase_map.values())
                if max_phase <= _ENERGIZED_PU_EPSILON:
                    bus_voltages_pu[bus_name] = 0.0
                else:
                    bus_voltages_pu[bus_name] = round(min_phase, 6)
                    for phase_label, v_val in phase_map.items():
                        energized_phase_voltages.append(v_val)
                        if v_val < v_min_limit:
                            anomalies.append(
                                f"節點 {bus_name} ({phase_label}相) 電壓過低：{v_val:.4f} pu (< {v_min_limit:.2f} pu)"
                            )
                        elif v_val > v_max_limit:
                            anomalies.append(
                                f"節點 {bus_name} ({phase_label}相) 電壓過高：{v_val:.4f} pu (> {v_max_limit:.2f} pu)"
                            )
            else:
                bus_voltages_pu[bus_name] = 0.0

        # 2. 讀取所有開關狀態與三相電流
        switch_states = self.get_switch_states()
        switch_currents_a: dict[str, float] = {}
        switch_phase_currents_a: dict[str, dict[str, float]] = {}
        switch_measurements: dict[str, SwitchMeasurement] = {}
        max_loading_pct = 0.0

        for sw in self._config["switches"]:
            sw_id = sw["asset_id"]
            is_closed = switch_states[sw_id]
            rated_a = self._get_effective_switch_rating(sw)
            phase_currents = self._read_line_phase_currents(sw_id, is_closed=is_closed)
            max_i = max(phase_currents.values()) if phase_currents else 0.0
            loading_pct = round((max_i / rated_a) * 100.0, 2) if rated_a > 0 else 0.0
            max_loading_pct = max(max_loading_pct, loading_pct)

            if loading_pct > loading_limit:
                anomalies.append(
                    f"開關 {sw_id} 負載率超限：{loading_pct:.2f}% (> {loading_limit:.1f}%, {max_i:.2f} A / {rated_a:.1f} A)"
                )

            switch_currents_a[sw_id] = round(max_i, 3)
            switch_phase_currents_a[sw_id] = phase_currents
            switch_measurements[sw_id] = SwitchMeasurement(
                asset_id=sw_id,
                closed=is_closed,
                phase_currents_a=phase_currents,
                max_current_a=round(max_i, 3),
                rated_current_a=rated_a,
                loading_pct=loading_pct,
            )

        # 3. 讀取所有區段線路電流與負載率
        line_loading_pct: dict[str, float] = {}
        line_measurements: dict[str, LineMeasurement] = {}

        for sec in self._config["sections"]:
            line_id = sec["line_asset_id"]
            sec_id = sec["asset_id"]
            rated_a = self._get_effective_line_rating(sec)
            phase_currents = self._read_line_phase_currents(line_id, is_closed=True)
            max_i = max(phase_currents.values()) if phase_currents else 0.0
            loading_pct = round((max_i / rated_a) * 100.0, 2) if rated_a > 0 else 0.0
            max_loading_pct = max(max_loading_pct, loading_pct)

            if loading_pct > loading_limit:
                anomalies.append(
                    f"線路 {line_id} ({sec_id}) 負載率超限：{loading_pct:.2f}% (> {loading_limit:.1f}%, {max_i:.2f} A / {rated_a:.1f} A)"
                )

            line_loading_pct[line_id] = loading_pct
            line_measurements[line_id] = LineMeasurement(
                asset_id=line_id,
                section_id=sec_id,
                max_current_a=round(max_i, 3),
                rated_current_a=rated_a,
                loading_pct=loading_pct,
            )

        primary_fault = self._active_faults[0] if self._active_faults else None
        min_v = round(min(energized_phase_voltages), 6) if energized_phase_voltages else None
        max_v = round(max(energized_phase_voltages), 6) if energized_phase_voltages else None

        return TelemetrySnapshot(
            site_id=self._site_id,
            timestamp_utc=datetime.now(timezone.utc).isoformat(),
            converged=converged,
            is_simulated=True,
            fault_asset_id=primary_fault.fault_asset_id if primary_fault else None,
            fault_type=primary_fault.fault_type if primary_fault else None,
            active_faults=[f.model_copy(deep=True) for f in self._active_faults],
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
            max_loading_pct=round(max_loading_pct, 2),
            anomalies=anomalies,
        )

    # ------------------------------------------------------------------
    # 內部 OpenDSS 建模與量測輔助函式
    # ------------------------------------------------------------------

    def _collect_ordered_buses(self) -> list[str]:
        """依拓樸順序收集所有不重複節點名稱。"""
        buses: list[str] = []

        def _add(bus_name: str) -> None:
            normalized = str(bus_name).lower()
            if normalized not in buses:
                buses.append(normalized)

        _add(self._config["source"]["bus"])
        for sw in self._config["switches"]:
            _add(sw["bus1"])
            _add(sw["bus2"])
        for sec in self._config["sections"]:
            _add(sec["bus1"])
            _add(sec["bus2"])
            if sec.get("fault_bus"):
                _add(sec["fault_bus"])
        return buses

    def _get_effective_switch_rating(self, sw_spec: dict[str, Any]) -> float:
        sw_id = sw_spec["asset_id"]
        if sw_id in self._rated_current_overrides:
            return self._rated_current_overrides[sw_id]
        return float(sw_spec["rated_current_a"])

    def _get_effective_line_rating(self, sec_spec: dict[str, Any]) -> float:
        line_id = sec_spec["line_asset_id"]
        sec_id = sec_spec["asset_id"]
        if line_id in self._rated_current_overrides:
            return self._rated_current_overrides[line_id]
        if sec_id in self._rated_current_overrides:
            return self._rated_current_overrides[sec_id]
        return float(sec_spec["rated_current_a"])

    def _ensure_model_loaded(self) -> None:
        """確保全域 OpenDSS 引擎目前載入的是本六區段模型，避免跨模組測試互相覆蓋。"""
        dss = get_dss()
        active_name = (dss.Circuit.Name() or "").strip().lower()
        if self._needs_rebuild or active_name != self._dss_model_name:
            self._rebuild_opendss_model()

    def _run_dss(self, command: str) -> None:
        """執行單筆 OpenDSS 指令，若回傳錯誤立即拋出例外避免靜默失真。"""
        dss = get_dss()
        dss.Text.Command(command)
        err = dss.Error.Description()
        if err:
            raise RuntimeError(f"OpenDSS 指令執行失敗 [{command}]：{err}")

    def _apply_switch_command(self, switch_id: str, closed: bool) -> None:
        """對 OpenDSS 開關元件設定啟用並同步開啟／閉合兩端端子。"""
        self._run_dss(f"Edit Line.{switch_id} enabled=yes")
        if closed:
            self._run_dss(f"Close Line.{switch_id} term=1")
            self._run_dss(f"Close Line.{switch_id} term=2")
        else:
            self._run_dss(f"Open Line.{switch_id} term=1")
            self._run_dss(f"Open Line.{switch_id} term=2")

    def _rebuild_opendss_model(self) -> None:
        """依據目前設定、開關狀態、負載倍率與故障清單重建乾淨的 OpenDSS 模型。"""
        base_kv = float(self._config["base_kv"])
        freq_hz = float(self._config.get("frequency_hz", 60.0))
        src = self._config["source"]

        self._run_dss("Clear")
        self._run_dss(f"Set DefaultBaseFrequency={freq_hz}")
        self._run_dss(
            f"New Circuit.{self._dss_model_name} "
            f"basekv={base_kv} pu={float(src['pu'])} phases=3 "
            f"bus1={src['bus']} mvasc3={float(src['mvasc3'])} mvasc1={float(src['mvasc1'])}"
        )

        # 建立所有區段開關與常開聯絡開關（以極低阻抗無電容 Switch Line 模擬）
        for sw in self._config["switches"]:
            sw_id = sw["asset_id"]
            rated_a = self._get_effective_switch_rating(sw)
            self._run_dss(
                f"New Line.{sw_id} phases=3 bus1={sw['bus1']} bus2={sw['bus2']} "
                f"switch=y r1=0.001 x1=0.001 r0=0.001 x0=0.001 c1=0 c0=0 "
                f"normamps={rated_a} emergamps={rated_a * 1.2:.2f}"
            )

        # 建立所有區段線路與區段負載
        for sec in self._config["sections"]:
            line_id = sec["line_asset_id"]
            rated_a = self._get_effective_line_rating(sec)
            self._run_dss(
                f"New Line.{line_id} phases=3 bus1={sec['bus1']} bus2={sec['bus2']} "
                f"length={float(sec['length_km'])} units=km "
                f"r1={float(sec['r1_ohm_per_km'])} x1={float(sec['x1_ohm_per_km'])} "
                f"r0={float(sec['r0_ohm_per_km'])} x0={float(sec['x0_ohm_per_km'])} "
                f"c1=0 c0=0 normamps={rated_a} emergamps={rated_a * 1.2:.2f}"
            )
            load = sec.get("load")
            if load:
                scaled_kw = float(load["kw"]) * self._load_scale
                scaled_kvar = float(load["kvar"]) * self._load_scale
                self._run_dss(
                    f"New Load.{load['asset_id']} phases={int(load.get('phases', 3))} "
                    f"bus1={load['bus']} kv={base_kv} kw={scaled_kw:.4f} kvar={scaled_kvar:.4f} "
                    f"model=1 vminpu=0.80 vmaxpu=1.20"
                )

        # 套用目前全部開關狀態（明確設定每顆開關 enabled + Open/Close）
        for sw in self._config["switches"]:
            sw_id = sw["asset_id"]
            is_closed = bool(self._switch_states.get(sw_id, sw["normally_closed"]))
            self._apply_switch_command(sw_id, is_closed)

        # 套用目前全部注入故障（依 fault_types.json 支援相間短路 Bus2 與對地短路）
        for idx, fault in enumerate(self._active_faults):
            self._run_dss(self._format_fault_command(f"FAULT_{idx}", fault))

        self._run_dss(f"Set Voltagebases=[{base_kv}]")
        self._run_dss("Calcvoltagebases")
        self._needs_rebuild = False

    def _format_fault_command(self, fault_name: str, fault: ActiveFaultSpec) -> str:
        """依故障類別之 fault_mode 產生 OpenDSS Fault 指令（W7：區分相間跨接與對地短路）。"""
        fault_mode = ""
        try:
            spec = self._fault_catalog.get_by_code(fault.fault_type)
            fault_mode = str(spec.default_params.get("fault_mode", ""))
        except KeyError:
            fault_mode = ""

        if fault.phases == 2 and fault_mode == "line_to_line":
            return (
                f"New Fault.{fault_name} phases=1 "
                f"bus1={fault.bus_name}.1 bus2={fault.bus_name}.2 r={fault.r_ohm}"
            )
        bus_conn = self._format_fault_bus(fault.bus_name, fault.phases)
        return f"New Fault.{fault_name} phases={fault.phases} bus1={bus_conn} r={fault.r_ohm}"

    @staticmethod
    def _format_fault_bus(bus_name: str, phases: int) -> str:
        """依故障相數組裝 OpenDSS 節點相別接線字串。"""
        if phases == 1:
            return f"{bus_name}.1"
        if phases == 2:
            return f"{bus_name}.1.2"
        return f"{bus_name}.1.2.3"

    @staticmethod
    def _read_line_phase_currents(line_id: str, is_closed: bool) -> dict[str, float]:
        """讀取指定 Line 元件（開關或線路）第一端點之 A/B/C 相電流大小（安培）。"""
        if not is_closed:
            return {"A": 0.0, "B": 0.0, "C": 0.0}

        dss = get_dss()
        dss.Circuit.SetActiveElement(f"Line.{line_id}")
        n_phases = int(dss.CktElement.NumPhases())
        currents_mag_ang = list(dss.CktElement.CurrentsMagAng())

        phase_currents: dict[str, float] = {}
        for phase_idx in range(n_phases):
            label = _PHASE_LABELS.get(phase_idx + 1, f"P{phase_idx + 1}")
            raw_mag = float(currents_mag_ang[2 * phase_idx]) if 2 * phase_idx < len(currents_mag_ang) else 0.0
            phase_currents[label] = 0.0 if raw_mag < _CURRENT_ZERO_EPSILON else round(raw_mag, 3)
        return phase_currents
