"""故障隔離與聯絡開關轉供復電試算模組（Phase 3 核心模組）。

本模組依據拓樸設定檔自動產生「隔離故障區段＋閉合常開聯絡開關借電」之候選復電方案，
並透過 OpenDSS 進行潮流安全檢核（電壓範圍與線路／開關負載率）。

【防狀態汙染鐵律】：
所有試算皆透過 ``snapshot_state()`` + ``try ... finally: restore_state(snapshot)`` 包覆，
無論試算通過、超限遭擋下或中途拋出例外，皆保證 100% 還原試算前之開關狀態、故障狀態、
負載倍率與額定電流覆寫。
"""

from __future__ import annotations

import math
from collections import deque
from typing import Any, Callable, Protocol

from src.opendss_runtime import run_on_opendss_thread
from src.schemas import (
    GridStateSnapshot,
    PlanEvaluateRequest,
    PlanEvaluationResult,
    RestorationPlan,
    SwitchAction,
    TelemetrySnapshot,
)

_ENERGIZED_PU_EPSILON = 1e-3


class SimulationGridProtocol(Protocol):
    """復電試算所需之模擬電網最小介面契約（與 SixSectionGrid 完全相容）。"""

    @property
    def site_id(self) -> str: ...

    def get_topology_spec(self) -> dict[str, Any]: ...

    def get_switch_states(self) -> dict[str, bool]: ...

    def set_switch_state(self, switch_id: str, closed: bool) -> None: ...

    def snapshot_state(self) -> GridStateSnapshot: ...

    def restore_state(self, snapshot: GridStateSnapshot) -> None: ...

    def apply_fault(
        self,
        section_id: str,
        fault_type: str | None = None,
        r_ohm: float | None = None,
        phases: int | None = None,
        clear_existing: bool = True,
    ) -> None: ...

    def get_active_faults(self) -> list[Any]: ...

    def get_load_scale(self) -> float: ...

    def set_load_scale(self, scale: float) -> None: ...

    def set_rated_current_override(self, asset_id: str, rated_current_a: float) -> None: ...

    def solve_and_measure(self) -> TelemetrySnapshot: ...


class RestorationPlanner:
    """配電網故障隔離與轉供復電方案產生及 OpenDSS 安全試算器。"""

    def __init__(self, grid: SimulationGridProtocol) -> None:
        self._grid = grid

    def generate_plans(self, fault_asset_id: str) -> list[RestorationPlan]:
        """針對指定故障區段自動產生「兩端隔離＋聯絡開關轉供」候選復電方案。"""
        topology = self._grid.get_topology_spec()
        site_id = str(topology["site_id"])
        switches_by_id = {str(sw["asset_id"]): sw for sw in topology["switches"]}
        sections_by_id = {str(sec["asset_id"]): sec for sec in topology["sections"]}

        if fault_asset_id not in sections_by_id:
            available = ", ".join(sections_by_id.keys())
            raise KeyError(f"找不到故障區段 '{fault_asset_id}'，可用區段：[{available}]")

        fault_sec = sections_by_id[fault_asset_id]
        fault_feeder_id = str(fault_sec.get("feeder_id", ""))

        # 1. 產生隔離故障區段前後開關的操作步驟
        isolation_actions: list[SwitchAction] = []
        seen_action_ids: set[str] = set()

        upstream_sw_id = fault_sec.get("upstream_switch_id")
        if upstream_sw_id and str(upstream_sw_id) in switches_by_id:
            sw_id = str(upstream_sw_id)
            isolation_actions.append(
                SwitchAction(
                    asset_id=sw_id,
                    closed=False,
                    reason=f"切斷故障區段 {fault_asset_id} 上游開關以隔離故障電源。",
                )
            )
            seen_action_ids.add(sw_id)

        non_tie_downstream_switches: list[str] = []
        for raw_d_sw in fault_sec.get("downstream_switch_ids", []):
            d_sw_id = str(raw_d_sw)
            if d_sw_id not in switches_by_id or d_sw_id in seen_action_ids:
                continue
            d_sw = switches_by_id[d_sw_id]
            if bool(d_sw.get("is_tie", False)):
                isolation_actions.append(
                    SwitchAction(
                        asset_id=d_sw_id,
                        closed=False,
                        reason=f"故障區段 {fault_asset_id} 緊鄰聯絡開關，維持 {d_sw_id} 開啟以避免轉供至故障區段。",
                    )
                )
            else:
                non_tie_downstream_switches.append(d_sw_id)
                isolation_actions.append(
                    SwitchAction(
                        asset_id=d_sw_id,
                        closed=False,
                        reason=f"切斷故障區段 {fault_asset_id} 下游開關以完成雙端隔離，預留聯絡轉供路徑。",
                    )
                )
            seen_action_ids.add(d_sw_id)

        # 2. 找出位於故障區段下游、因隔離而失電之健康區段清單
        unserved_downstream_sections = self._collect_downstream_sections(
            start_switch_ids=non_tie_downstream_switches,
            switches_by_id=switches_by_id,
            sections_by_id=sections_by_id,
            exclude_sections={fault_asset_id},
        )

        # 3. 尋找可由其他健康饋線轉供至失電區段的常開聯絡開關
        usable_ties: list[dict[str, Any]] = []
        if unserved_downstream_sections:
            unserved_set = set(unserved_downstream_sections)
            for sw in topology["switches"]:
                if not bool(sw.get("is_tie", False)):
                    continue
                connected = [str(s) for s in sw.get("connected_sections", [])]
                if not connected:
                    connected = [
                        str(s)
                        for s in (sw.get("upstream_section_id"), sw.get("downstream_section_id"))
                        if s
                    ]
                touches_unserved = any(sec_id in unserved_set for sec_id in connected)
                touches_fault = fault_asset_id in connected
                donor_sections = [
                    sec_id
                    for sec_id in connected
                    if sec_id not in unserved_set
                    and sec_id != fault_asset_id
                    and sec_id in sections_by_id
                    and str(sections_by_id[sec_id].get("feeder_id", "")) != fault_feeder_id
                ]
                if touches_unserved and (not touches_fault) and donor_sections:
                    usable_ties.append({"switch": sw, "donor_sections": donor_sections})

        # 4. 組裝候選復電方案
        plans: list[RestorationPlan] = []
        if usable_ties:
            for idx, tie_info in enumerate(usable_ties, start=1):
                tie_sw = tie_info["switch"]
                tie_sw_id = str(tie_sw["asset_id"])
                donor_str = ",".join(tie_info["donor_sections"])
                restoration_actions = [
                    SwitchAction(
                        asset_id=tie_sw_id,
                        closed=True,
                        reason=(
                            f"閉合聯絡開關 {tie_sw_id}，由健康鄰近饋線區段（{donor_str}）"
                            f"轉供復電至失電健康區段（{', '.join(unserved_downstream_sections)}）。"
                        ),
                    )
                ]
                plans.append(
                    RestorationPlan(
                        plan_id=f"PLAN_{fault_asset_id}_TIE_{tie_sw_id}_{idx}",
                        site_id=site_id,
                        fault_asset_id=fault_asset_id,
                        description=(
                            f"隔離故障區段 {fault_asset_id}，並閉合聯絡開關 {tie_sw_id} "
                            f"轉供復電下游健康區段 {', '.join(unserved_downstream_sections)}。"
                        ),
                        isolation_actions=list(isolation_actions),
                        restoration_actions=restoration_actions,
                        all_actions=list(isolation_actions) + restoration_actions,
                        isolated_assets=[fault_asset_id],
                        restored_assets=list(unserved_downstream_sections),
                    )
                )
        else:
            # 末端區段故障（無下游失電健康區段）或無可用聯絡開關時，提供純隔離方案
            plans.append(
                RestorationPlan(
                    plan_id=f"PLAN_{fault_asset_id}_ISOLATE_ONLY_1",
                    site_id=site_id,
                    fault_asset_id=fault_asset_id,
                    description=(
                        f"隔離末端故障區段 {fault_asset_id}，其上游健康區段維持原饋線供電，"
                        f"無需閉合聯絡開關。"
                    ),
                    isolation_actions=list(isolation_actions),
                    restoration_actions=[],
                    all_actions=list(isolation_actions),
                    isolated_assets=[fault_asset_id],
                    restored_assets=[],
                )
            )

        return plans

    def evaluate_plan(
        self,
        plan: RestorationPlan,
        *,
        load_scale: float | None = None,
        rated_current_overrides: dict[str, float] | None = None,
        voltage_min_pu: float | None = None,
        voltage_max_pu: float | None = None,
        max_loading_limit_pct: float | None = None,
        ensure_fault_applied: bool = True,
        fault_type: str | None = None,
        _post_action_hook: Callable[[], None] | None = None,
    ) -> PlanEvaluationResult:
        """在 OpenDSS 中試算單一復電方案之電壓與負載率安全性，並保證執行緒原子性與完整還原狀態。"""

        def _evaluate_atomic() -> PlanEvaluationResult:
            topology_before = self._grid.get_topology_spec()
            limits = topology_before["limits"]
            v_min_limit = (
                float(voltage_min_pu) if voltage_min_pu is not None else float(limits["voltage_min_pu"])
            )
            v_max_limit = (
                float(voltage_max_pu) if voltage_max_pu is not None else float(limits["voltage_max_pu"])
            )
            loading_limit = (
                float(max_loading_limit_pct)
                if max_loading_limit_pct is not None
                else float(limits["max_loading_pct"])
            )

            for field_name, val in (
                ("voltage_min_pu", v_min_limit),
                ("voltage_max_pu", v_max_limit),
                ("max_loading_limit_pct", loading_limit),
            ):
                if not math.isfinite(val) or val < 0.0:
                    raise ValueError(f"{field_name} 必須為非負有限數值，收到：{val}")
            if v_min_limit > v_max_limit:
                raise ValueError(
                    f"電壓下限 ({v_min_limit}) 不得大於電壓上限 ({v_max_limit})。"
                )

            # 防狀態汙染鐵律：試算前先快照，任何情況下都在 finally 完整還原
            snapshot = self._grid.snapshot_state()
            telemetry: TelemetrySnapshot | None = None
            try:
                if load_scale is not None:
                    self._grid.set_load_scale(float(load_scale))

                if rated_current_overrides:
                    for asset_id, rated_a in rated_current_overrides.items():
                        self._grid.set_rated_current_override(asset_id, float(rated_a))

                # 若試算目標為特定故障區段且目前尚未注入故障，於沙盒試算期間暫時注入以檢驗隔離完整性
                if ensure_fault_applied and plan.fault_asset_id:
                    existing_fault_assets = {f.fault_asset_id for f in self._grid.get_active_faults()}
                    if plan.fault_asset_id not in existing_fault_assets:
                        self._grid.apply_fault(
                            section_id=plan.fault_asset_id,
                            fault_type=fault_type,
                            clear_existing=False,
                        )

                for action in plan.all_actions:
                    self._grid.set_switch_state(action.asset_id, action.closed)

                if _post_action_hook is not None:
                    _post_action_hook()

                telemetry = self._grid.solve_and_measure()
            finally:
                try:
                    self._grid.restore_state(snapshot)
                except Exception as exc:
                    raise RuntimeError(f"復電試算結束後還原電網狀態失敗：{exc}") from exc

            # 驗證還原後四類狀態（開關、故障、負載倍率、額定電流覆寫）與試算前快照完全一致
            restored_snapshot = self._grid.snapshot_state()
            state_restored = (
                restored_snapshot.switch_states == snapshot.switch_states
                and restored_snapshot.active_faults == snapshot.active_faults
                and restored_snapshot.load_scale == snapshot.load_scale
                and restored_snapshot.rated_current_overrides == snapshot.rated_current_overrides
            )

            assert telemetry is not None
            return self._build_evaluation_result(
                plan=plan,
                topology=topology_before,
                telemetry=telemetry,
                v_min_limit=v_min_limit,
                v_max_limit=v_max_limit,
                loading_limit=loading_limit,
                state_restored=state_restored,
            )

        return run_on_opendss_thread(_evaluate_atomic)

    def evaluate_fault_restoration(
        self,
        fault_asset_id: str,
        *,
        load_scale: float | None = None,
        rated_current_overrides: dict[str, float] | None = None,
        voltage_min_pu: float | None = None,
        voltage_max_pu: float | None = None,
        max_loading_limit_pct: float | None = None,
        fault_type: str | None = None,
    ) -> list[PlanEvaluationResult]:
        """針對指定故障區段自動產生全部候選方案並逐一試算，安全方案排於最前。"""
        plans = self.generate_plans(fault_asset_id)
        results = [
            self.evaluate_plan(
                plan,
                load_scale=load_scale,
                rated_current_overrides=rated_current_overrides,
                voltage_min_pu=voltage_min_pu,
                voltage_max_pu=voltage_max_pu,
                max_loading_limit_pct=max_loading_limit_pct,
                fault_type=fault_type,
            )
            for plan in plans
        ]
        results.sort(key=lambda r: (not r.is_safe, r.max_loading_pct, r.plan_id))
        return results

    def evaluate_request(self, request: PlanEvaluateRequest) -> list[PlanEvaluationResult]:
        """供 FastAPI POST /plans/evaluate 直接呼叫之統一試算入口。"""
        topology = self._grid.get_topology_spec()
        site_id = request.site_id or str(topology["site_id"])

        if request.candidate_actions is not None:
            fault_asset = request.fault_asset_id or ""
            isolated = [fault_asset] if fault_asset else []
            custom_plan = RestorationPlan(
                plan_id=f"PLAN_CUSTOM_{fault_asset or 'MANUAL'}",
                site_id=site_id,
                fault_asset_id=fault_asset,
                description="使用者／API 自訂候選開關操作方案試算。",
                isolation_actions=[],
                restoration_actions=[],
                all_actions=list(request.candidate_actions),
                isolated_assets=isolated,
                restored_assets=[],
            )
            return [
                self.evaluate_plan(
                    custom_plan,
                    load_scale=request.load_scale,
                    rated_current_overrides=request.rated_current_overrides,
                    voltage_min_pu=request.voltage_min_pu,
                    voltage_max_pu=request.voltage_max_pu,
                    max_loading_limit_pct=request.max_loading_limit_pct,
                    ensure_fault_applied=bool(fault_asset),
                )
            ]

        if not request.fault_asset_id:
            raise ValueError("PlanEvaluateRequest 必須提供 fault_asset_id 或 candidate_actions。")

        return self.evaluate_fault_restoration(
            fault_asset_id=request.fault_asset_id,
            load_scale=request.load_scale,
            rated_current_overrides=request.rated_current_overrides,
            voltage_min_pu=request.voltage_min_pu,
            voltage_max_pu=request.voltage_max_pu,
            max_loading_limit_pct=request.max_loading_limit_pct,
        )

    # ------------------------------------------------------------------
    # 拓樸輔助與安全檢核邏輯
    # ------------------------------------------------------------------

    @staticmethod
    def _collect_downstream_sections(
        start_switch_ids: list[str],
        switches_by_id: dict[str, dict[str, Any]],
        sections_by_id: dict[str, dict[str, Any]],
        exclude_sections: set[str],
    ) -> list[str]:
        """自指定下游開關起點遍歷同饋線下游之所有健康區段（不含常開聯絡開關跨饋線節點）。"""
        collected: list[str] = []
        visited_sections: set[str] = set(exclude_sections)
        queue: deque[str] = deque(start_switch_ids)

        while queue:
            sw_id = queue.popleft()
            sw = switches_by_id.get(sw_id)
            if sw is None or bool(sw.get("is_tie", False)):
                continue

            sec_id = sw.get("downstream_section_id")
            if sec_id and str(sec_id) in sections_by_id and str(sec_id) not in visited_sections:
                sec_id_str = str(sec_id)
                visited_sections.add(sec_id_str)
                collected.append(sec_id_str)
                sec = sections_by_id[sec_id_str]
                for next_sw_id in sec.get("downstream_switch_ids", []):
                    next_id_str = str(next_sw_id)
                    next_sw = switches_by_id.get(next_id_str)
                    if next_sw is not None and not bool(next_sw.get("is_tie", False)):
                        queue.append(next_id_str)

        return collected

    @staticmethod
    def _build_evaluation_result(
        *,
        plan: RestorationPlan,
        topology: dict[str, Any],
        telemetry: TelemetrySnapshot,
        v_min_limit: float,
        v_max_limit: float,
        loading_limit: float,
        state_restored: bool,
    ) -> PlanEvaluationResult:
        """根據 OpenDSS 試算量測快照檢核所有電壓、隔離完整性與設備負載率規則。"""
        violations: list[str] = []
        if not telemetry.converged:
            violations.append("OpenDSS 復電試算潮流未收斂。")

        if not state_restored:
            violations.append("試算結束後電網狀態還原驗證未通過（偵測到潛在狀態汙染）。")

        sections_by_id = {str(sec["asset_id"]): sec for sec in topology["sections"]}

        isolated_buses: set[str] = set()
        expected_bus_phases: dict[str, tuple[str, ...]] = {}
        phase_num_map = {1: "A", 2: "B", 3: "C"}

        def _extract_expected_phases(spec: dict[str, Any] | None) -> tuple[str, ...]:
            if spec and spec.get("available_phases"):
                labels: list[str] = []
                for p in spec["available_phases"]:
                    if isinstance(p, int):
                        labels.append(phase_num_map.get(p, f"P{p}"))
                    else:
                        labels.append(str(p))
                if labels:
                    return tuple(labels)
            return ("A", "B", "C")

        source_bus = str(topology["source"]["bus"]).lower()
        expected_energized_buses: set[str] = {source_bus}
        expected_bus_phases[source_bus] = _extract_expected_phases(topology.get("source"))
        for sec_id, sec in sections_by_id.items():
            if sec_id in plan.isolated_assets:
                continue
            sec_phases = _extract_expected_phases(sec)
            for key in ("bus1", "bus2", "fault_bus"):
                if sec.get(key):
                    bus_l = str(sec[key]).lower()
                    expected_energized_buses.add(bus_l)
                    existing = expected_bus_phases.get(bus_l)
                    if existing is None:
                        expected_bus_phases[bus_l] = sec_phases
                    else:
                        merged = list(existing)
                        for p in sec_phases:
                            if p not in merged:
                                merged.append(p)
                        expected_bus_phases[bus_l] = tuple(merged)

        # 排除與未隔離健康區段共用的母線，避免共用端點母線被誤判為「隔離未完成」
        for sec_id in plan.isolated_assets:
            sec = sections_by_id.get(sec_id)
            if sec:
                sec_phases = _extract_expected_phases(sec)
                for key in ("bus1", "bus2", "fault_bus"):
                    if sec.get(key):
                        bus_l = str(sec[key]).lower()
                        if bus_l not in expected_energized_buses:
                            isolated_buses.add(bus_l)
                            expected_bus_phases.setdefault(bus_l, sec_phases)

        # 1. 檢核隔離區段確實有量測且已失電、所有預期受電母線皆具完整預期相別量測且無缺相，並落於 [v_min_limit, v_max_limit]
        phase_voltages_lower = {
            str(bus_name).lower(): (bus_name, phase_map)
            for bus_name, phase_map in telemetry.bus_phase_voltages_pu.items()
        }
        missing_expected_buses: set[str] = set()
        for exp_bus in sorted(expected_energized_buses):
            entry = phase_voltages_lower.get(exp_bus)
            if entry is None or not entry[1]:
                missing_expected_buses.add(exp_bus)
                violations.append(
                    f"預期受電節點 {exp_bus} 缺少有效相電壓量測資料，無法確認復電安全。"
                )

        missing_isolated_buses: set[str] = set()
        for iso_bus in sorted(isolated_buses):
            entry = phase_voltages_lower.get(iso_bus)
            if entry is None or not entry[1]:
                missing_isolated_buses.add(iso_bus)
                violations.append(
                    f"故障隔離區段節點 {iso_bus} 缺少電壓量測資料，無法確認已完成隔離失電。"
                )

        energized_healthy_voltages: list[float] = []
        for bus_name, phase_map in telemetry.bus_phase_voltages_pu.items():
            bus_lower = str(bus_name).lower()
            if bus_lower in missing_expected_buses or bus_lower in missing_isolated_buses:
                continue

            if not phase_map:
                violations.append(f"節點 {bus_name} 缺少相電壓資料，復電安全無法確認。")
                continue

            non_finite_phases = [
                p for p, v_val in phase_map.items() if not math.isfinite(float(v_val))
            ]
            if non_finite_phases:
                violations.append(
                    f"節點 {bus_name} 相別（{', '.join(non_finite_phases)}）電壓為非有限值，量測異常。"
                )
                continue

            max_phase_v = max(float(v) for v in phase_map.values())

            if bus_lower in isolated_buses:
                req_iso_phases = expected_bus_phases.get(bus_lower, ("A", "B", "C"))
                missing_iso_keys = [p for p in req_iso_phases if p not in phase_map]
                if missing_iso_keys:
                    violations.append(
                        f"故障隔離區段節點 {bus_name} 缺少預期相別量測鍵（{', '.join(missing_iso_keys)}），無法確認已完全隔離。"
                    )
                if max_phase_v > _ENERGIZED_PU_EPSILON:
                    violations.append(
                        f"故障隔離區段節點 {bus_name} 仍帶電（{max_phase_v:.4f} pu），隔離未完成。"
                    )
                continue

            if max_phase_v <= _ENERGIZED_PU_EPSILON:
                violations.append(
                    f"非故障受電節點 {bus_name} 處於失電狀態（0.0000 pu），復電未成功。"
                )
                continue

            # 檢核預期相別鍵不可缺漏（例如三相母線僅回傳 A/B 兩相而缺 C 相鍵）
            req_phases = expected_bus_phases.get(bus_lower, ("A", "B", "C"))
            missing_phase_keys = [p for p in req_phases if p not in phase_map]
            if missing_phase_keys:
                violations.append(
                    f"受電節點 {bus_name} 缺少預期相別量測鍵（{', '.join(missing_phase_keys)}），無法確認完整復電。"
                )

            for phase_label, v_val in phase_map.items():
                v_f = float(v_val)
                if v_f <= _ENERGIZED_PU_EPSILON:
                    violations.append(
                        f"受電節點 {bus_name} ({phase_label}相) 缺相／失電（{v_f:.4f} pu），復電不完整。"
                    )
                    continue
                energized_healthy_voltages.append(v_f)
                if v_f < v_min_limit:
                    violations.append(
                        f"受電節點 {bus_name} ({phase_label}相) 電壓低於下限：{v_f:.4f} pu < {v_min_limit:.2f} pu"
                    )
                elif v_f > v_max_limit:
                    violations.append(
                        f"受電節點 {bus_name} ({phase_label}相) 電壓高於上限：{v_f:.4f} pu > {v_max_limit:.2f} pu"
                    )

        if not energized_healthy_voltages and not missing_expected_buses:
            violations.append("量測快照未含任何有效受電節點電壓，無法確認復電安全。")

        # 2. 檢核全部開關必測且負載率有限、<= loading_limit
        switch_loading_pct: dict[str, float] = {}
        max_loading_pct = 0.0
        has_valid_loading = False
        expected_switch_ids = [str(sw["asset_id"]) for sw in topology.get("switches", [])]
        for exp_sw_id in expected_switch_ids:
            if exp_sw_id not in telemetry.switch_measurements:
                violations.append(
                    f"開關 {exp_sw_id} 缺少電流與負載率量測資料，無法確認安全。"
                )
        for sw_id, sw_m in telemetry.switch_measurements.items():
            if "loading_pct" not in sw_m.model_fields_set or not math.isfinite(float(sw_m.loading_pct)):
                violations.append(f"開關 {sw_id} 負載率缺失或為非有限值，量測異常。")
                continue
            lp = float(sw_m.loading_pct)
            switch_loading_pct[sw_id] = lp
            max_loading_pct = max(max_loading_pct, lp)
            has_valid_loading = True
            if lp > loading_limit:
                violations.append(
                    f"開關 {sw_id} 負載率超限：{lp:.2f}% > {loading_limit:.1f}% "
                    f"({sw_m.max_current_a:.2f} A / {sw_m.rated_current_a:.1f} A)"
                )

        # 3. 檢核全部區段線路必測且負載率有限、<= loading_limit
        line_loading_pct: dict[str, float] = {}
        expected_line_ids = [
            str(sec["line_asset_id"])
            for sec in topology.get("sections", [])
            if sec.get("line_asset_id")
        ]
        for exp_line_id in expected_line_ids:
            if exp_line_id not in telemetry.line_measurements:
                violations.append(
                    f"線路 {exp_line_id} 缺少電流與負載率量測資料，無法確認安全。"
                )
        for line_id, ln_m in telemetry.line_measurements.items():
            if "loading_pct" not in ln_m.model_fields_set or not math.isfinite(float(ln_m.loading_pct)):
                violations.append(f"線路 {line_id} 負載率缺失或為非有限值，量測異常。")
                continue
            lp = float(ln_m.loading_pct)
            line_loading_pct[line_id] = lp
            max_loading_pct = max(max_loading_pct, lp)
            has_valid_loading = True
            if lp > loading_limit:
                violations.append(
                    f"線路 {line_id} ({ln_m.section_id}) 負載率超限：{lp:.2f}% > {loading_limit:.1f}% "
                    f"({ln_m.max_current_a:.2f} A / {ln_m.rated_current_a:.1f} A)"
                )

        if (expected_switch_ids or expected_line_ids) and not has_valid_loading:
            violations.append("未取得任何有效開關或線路負載率量測，無法確認復電安全。")

        min_v = round(min(energized_healthy_voltages), 6) if energized_healthy_voltages else None
        max_v = round(max(energized_healthy_voltages), 6) if energized_healthy_voltages else None
        is_safe = telemetry.converged and state_restored and (len(violations) == 0)

        return PlanEvaluationResult(
            plan_id=plan.plan_id,
            site_id=plan.site_id,
            fault_asset_id=plan.fault_asset_id,
            is_safe=is_safe,
            converged=telemetry.converged,
            bus_voltages_pu=dict(telemetry.bus_voltages_pu),
            min_voltage_pu=min_v,
            max_voltage_pu=max_v,
            max_loading_pct=round(max_loading_pct, 2),
            line_loading_pct=line_loading_pct,
            switch_loading_pct=switch_loading_pct,
            violations=violations,
            state_restored=state_restored,
            isolated_assets=list(plan.isolated_assets),
            restored_assets=list(plan.restored_assets),
            actions=list(plan.all_actions),
            is_simulated=True,
        )
