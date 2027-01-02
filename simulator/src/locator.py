"""通用規則式配電網故障定位引擎（Phase 2 核心模組）。

本模組依據拓樸設定檔中的上下游開關與區段拓樸圖進行通用故障定位，
不寫死任何特定電網區段名稱（可同時支援六區段 11.4 kV 電網與 IEEE 13-Bus 等放射狀／分支配電網），
且所有故障類別候選皆從 configs/fault_types.json 動態載入，不寫死故障代碼。
"""

from __future__ import annotations

import math
from collections import deque
from typing import Any

from src.config_loader import DEFAULT_FAULT_TYPES_REL, load_fault_catalog
from src.schemas import FaultCatalog, LocateRequest, LocateResult, TelemetrySnapshot

_SQRT3 = math.sqrt(3.0)


class RuleBasedFaultLocator:
    """基於拓樸上下游開關電流比對之通用規則式故障定位引擎。"""

    def __init__(
        self,
        topology_spec: dict[str, Any],
        fault_catalog: FaultCatalog | None = None,
        fault_threshold_a: float | None = None,
        per_switch_thresholds_a: dict[str, float] | None = None,
        baseline_currents_a: dict[str, float] | None = None,
        use_ratio_threshold: bool = False,
    ) -> None:
        if "switches" not in topology_spec or "sections" not in topology_spec:
            raise ValueError("topology_spec 必須包含 'switches' 與 'sections' 欄位。")

        self._topology = topology_spec
        self._site_id: str = str(topology_spec.get("site_id", "UNKNOWN_SITE"))
        self._is_simulated: bool = bool(topology_spec.get("is_simulated", True))
        self._base_kv: float = float(topology_spec.get("base_kv", 11.4))
        self._limits: dict[str, Any] = dict(topology_spec.get("limits", {}))

        self._fault_catalog: FaultCatalog = (
            fault_catalog if fault_catalog is not None else load_fault_catalog(DEFAULT_FAULT_TYPES_REL)
        )
        self._default_threshold_override_a = (
            float(fault_threshold_a) if fault_threshold_a is not None else None
        )
        self._per_switch_thresholds_a: dict[str, float] = {
            k: float(v) for k, v in (per_switch_thresholds_a or {}).items()
        }
        self._baseline_currents_a: dict[str, float] = {
            k: float(v) for k, v in (baseline_currents_a or {}).items()
        }
        self._use_ratio_threshold: bool = bool(use_ratio_threshold)

        self._switches_by_id: dict[str, dict[str, Any]] = {
            str(sw["asset_id"]): sw for sw in topology_spec["switches"]
        }
        self._sections_by_id: dict[str, dict[str, Any]] = {
            str(sec["asset_id"]): sec for sec in topology_spec["sections"]
        }
        self._switch_order: list[str] = [str(sw["asset_id"]) for sw in topology_spec["switches"]]

    @property
    def site_id(self) -> str:
        """回傳本定位器綁定之場域識別碼 site_id。"""
        return self._site_id

    @property
    def fault_catalog(self) -> FaultCatalog:
        """回傳動態載入之故障類別目錄。"""
        return self._fault_catalog

    def _get_switch_baseline_current_a(self, switch_id: str) -> float | None:
        """取得開關基準電流（依序讀取建構子覆寫、baseline_current_a 與 baseline_max_current_a）。"""
        if switch_id in self._baseline_currents_a:
            return self._baseline_currents_a[switch_id]
        sw = self._switches_by_id.get(switch_id, {})
        for key in ("baseline_current_a", "baseline_max_current_a"):
            val = sw.get(key)
            if val is not None:
                return float(val)
        return None

    def get_switch_threshold_a(
        self,
        switch_id: str,
        override_threshold_a: float | None = None,
    ) -> float:
        """取得指定開關的故障電流觸發門檻（安培）。

        優先序：
        1. 單次定位請求覆寫門檻（override_threshold_a）
        2. 建構子全域覆寫門檻（fault_threshold_a）
        3. 建構子個別開關門檻（per_switch_thresholds_a）
        4. 拓樸設定中該開關專屬 fault_current_threshold_a
        5. 若啟用基準倍率模式（或設定檔未提供全域絕對門檻且具備基準電流）：baseline * ratio_threshold
        6. 拓樸設定全域 limits.fault_current_threshold_a
        7. 後備值：rated_current_a * 1.1（或 220.0 A）
        """
        if override_threshold_a is not None and float(override_threshold_a) > 0:
            return float(override_threshold_a)
        if self._default_threshold_override_a is not None and self._default_threshold_override_a > 0:
            return self._default_threshold_override_a
        if switch_id in self._per_switch_thresholds_a and self._per_switch_thresholds_a[switch_id] > 0:
            return self._per_switch_thresholds_a[switch_id]

        sw = self._switches_by_id.get(switch_id, {})
        if sw.get("fault_current_threshold_a") is not None and float(sw["fault_current_threshold_a"]) > 0:
            return float(sw["fault_current_threshold_a"])

        ratio = float(self._limits.get("fault_current_ratio_threshold", 2.2))
        global_threshold = self._limits.get("fault_current_threshold_a")
        baseline = self._get_switch_baseline_current_a(switch_id)

        if baseline is not None and (
            self._use_ratio_threshold
            or bool(self._limits.get("use_baseline_ratio", False))
            or global_threshold is None
        ):
            min_floor = float(
                sw.get("min_fault_current_a", self._limits.get("min_fault_current_a", 0.0))
            )
            ratio_candidate = max(float(baseline) * ratio, min_floor)
            if ratio_candidate > 0.0:
                return ratio_candidate

        if global_threshold is not None and float(global_threshold) > 0:
            return float(global_threshold)

        rated_a = sw.get("rated_current_a")
        if rated_a is not None and float(rated_a) > 0:
            return float(rated_a) * 1.1
        return 220.0

    def locate(self, request: LocateRequest) -> LocateResult:
        """依據 LocateRequest 執行規則式故障定位並回傳 LocateResult。"""
        site_id = request.site_id or self._site_id
        currents = {str(k): float(v) for k, v in request.switch_currents_a.items()}
        switch_states = (
            {str(k): bool(v) for k, v in request.switch_states.items()}
            if request.switch_states is not None
            else None
        )

        # 防呆：若量測資料未涵蓋任何拓樸已知開關，絕不可誤判為正常，應回報 unresolved
        known_measured_switches = [sw_id for sw_id in self._switch_order if sw_id in currents]
        if not known_measured_switches:
            return LocateResult(
                site_id=site_id,
                is_fault_detected=False,
                suspected_asset_id=None,
                confidence=0.0,
                status="unresolved",
                evidence=["量測資料未包含任何拓樸已知開關之電流值，無法進行規則研判。"],
                reasons=["缺少已知監測開關量測值，定位狀態回報為 unresolved（不視為正常運轉）。"],
                fault_type_candidates=[],
                triggered_switches=[],
                is_simulated=self._is_simulated,
            )

        # 統一計算有效開關狀態（供過流判定與 W5 動態 BFS 共用，避免缺值被當成開路）
        effective_switch_states = self._build_effective_switch_states(switch_states, currents)

        # 建立活躍拓樸：若有聯絡開關閉合，依實際電源出口以 BFS 動態重建供電方向（W5 修正）
        downstream_map, upstream_map, directed_section_map, loop_ambiguous_switches = (
            self._build_switch_graph_with_ambiguity(effective_switch_states)
        )

        triggered_switches: list[str] = []
        thresholds_used: dict[str, float] = {}
        evidence: list[str] = []

        for sw_id in self._switch_order:
            sw = self._switches_by_id[sw_id]
            is_tie = bool(sw.get("is_tie", False))
            is_closed = bool(effective_switch_states.get(sw_id, False))
            threshold_a = max(self.get_switch_threshold_a(sw_id, request.fault_threshold_a), 1e-6)
            thresholds_used[sw_id] = threshold_a
            if sw_id not in currents:
                continue
            current_a = currents[sw_id]

            # 開啟狀態的開關不應列入故障電流觸發（防雜訊誤判）
            if not is_closed:
                continue
            # 常開聯絡開關在未閉合時跳過
            if is_tie and switch_states is None and current_a < threshold_a:
                continue

            if current_a >= threshold_a:
                triggered_switches.append(sw_id)
                ratio_note = ""
                baseline = self._get_switch_baseline_current_a(sw_id)
                if baseline is not None and float(baseline) > 0:
                    ratio_note = f"，為基準電流 {current_a / float(baseline):.2f}x"
                evidence.append(
                    f"開關 {sw_id} 量測電流 {current_a:.2f} A >= 門檻 {threshold_a:.2f} A"
                    f"（倍率 {current_a / threshold_a:.2f}x{ratio_note}）"
                )

        # 狀況 1：無任何開關超過故障門檻 -> 檢查量測覆蓋率，避免部分缺測被誤判為高信心正常
        if not triggered_switches:
            missing_non_tie = [
                sw_id
                for sw_id in self._switch_order
                if not bool(self._switches_by_id[sw_id].get("is_tie", False))
                and bool(effective_switch_states.get(sw_id, False))
                and sw_id not in currents
            ]
            max_sw_id = None
            max_i = -1.0
            for sw_id in self._switch_order:
                if sw_id not in currents:
                    continue
                val = currents[sw_id]
                if val > max_i:
                    max_i = val
                    max_sw_id = sw_id
            if max_sw_id is not None:
                evidence.append(
                    f"最大監測電流位於開關 {max_sw_id}（{max_i:.2f} A < 門檻 {thresholds_used[max_sw_id]:.2f} A）。"
                )
            if missing_non_tie:
                evidence.append(
                    f"以下閉合非聯絡開關缺少電流量測值：{', '.join(missing_non_tie)}。"
                )
                return LocateResult(
                    site_id=site_id,
                    is_fault_detected=False,
                    suspected_asset_id=None,
                    confidence=0.4,
                    status="unresolved",
                    evidence=evidence,
                    reasons=[
                        f"雖已收測開關皆未越限，但缺少關鍵開關量測（{', '.join(missing_non_tie)}），"
                        "無法排除未監測區段故障，回報為 unresolved。"
                    ],
                    fault_type_candidates=[],
                    triggered_switches=[],
                    is_simulated=self._is_simulated,
                )
            return LocateResult(
                site_id=site_id,
                is_fault_detected=False,
                suspected_asset_id=None,
                confidence=0.96,
                status="normal",
                evidence=evidence,
                reasons=["所有監測開關電流皆未超過故障門檻，系統判定為正常運轉。"],
                fault_type_candidates=[],
                triggered_switches=[],
                is_simulated=self._is_simulated,
            )

        # 狀況 2：找出最下游觸發開關（沒有任何可達下游開關被觸發者）
        triggered_set = set(triggered_switches)
        terminal_candidates: list[str] = []
        for sw_id in triggered_switches:
            reachable_downstream = self._collect_reachable(sw_id, downstream_map)
            if not (reachable_downstream & triggered_set):
                terminal_candidates.append(sw_id)

        if not terminal_candidates:
            # 理論上僅在帶環路拓樸才會發生；取電流超過門檻比例最大者作為後備
            terminal_candidates = [
                max(
                    triggered_switches,
                    key=lambda s: currents.get(s, 0.0) / max(thresholds_used[s], 1e-6),
                )
            ]

        # 評估每個候選最下游開關之上游路徑完整性與拓樸深度
        candidate_scores: list[tuple[int, int, float, str, list[str]]] = []
        for cand_sw in terminal_candidates:
            ancestors = self._collect_reachable(cand_sw, upstream_map)
            missing_upstream = [a for a in sorted(ancestors) if a not in triggered_set]
            upstream_consistent = 1 if not missing_upstream else 0
            depth = len(ancestors)
            margin_ratio = currents.get(cand_sw, 0.0) / max(thresholds_used[cand_sw], 1e-6)
            candidate_scores.append((upstream_consistent, depth, margin_ratio, cand_sw, missing_upstream))

        # 依上游完整性、拓樸深度、過流倍率排序，決定主要候選
        candidate_scores.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)
        upstream_ok, _depth, margin_ratio, best_sw, missing_upstream = candidate_scores[0]
        best_sw_spec = self._switches_by_id[best_sw]
        suspected_asset_id = str(
            directed_section_map.get(best_sw)
            or best_sw_spec.get("downstream_section_id")
            or best_sw
        )

        # 檢查直接下游未觸發開關作為隔離邊界佐證（缺測開關絕不可視為 0.00 A）
        direct_downstream = sorted(downstream_map.get(best_sw, set()))
        measured_downstream: list[str] = []
        missing_downstream: list[str] = []
        for d_sw in direct_downstream:
            if d_sw in currents:
                measured_downstream.append(d_sw)
                d_i = currents[d_sw]
                d_th = thresholds_used.get(d_sw, 0.0)
                evidence.append(
                    f"下游相鄰開關 {d_sw} 電流 {d_i:.2f} A < 門檻 {d_th:.2f} A（確認故障位於其上游區段 {suspected_asset_id}）"
                )
            else:
                missing_downstream.append(d_sw)
                evidence.append(
                    f"下游相鄰開關 {d_sw} 缺少電流量測值，無法排除故障位於更下游區段。"
                )
        if not direct_downstream:
            evidence.append(f"開關 {best_sw} 為該分支末端監測點，無更下游非聯絡開關。")

        has_downstream_boundary = bool(direct_downstream) and not missing_downstream
        all_downstream_missing = bool(direct_downstream) and not measured_downstream
        partial_downstream_missing = bool(missing_downstream) and bool(measured_downstream)

        # 選填節點電壓壓降佐證
        voltage_confirmed = False
        if request.bus_voltages_pu and suspected_asset_id in self._sections_by_id:
            sec = self._sections_by_id[suspected_asset_id]
            fault_bus = str(sec.get("fault_bus") or sec.get("bus2") or "").lower()
            v_min_limit = float(self._limits.get("voltage_min_pu", 0.95))
            bus_v = self._lookup_bus_voltage(request.bus_voltages_pu, fault_bus)
            if bus_v is not None and bus_v < v_min_limit:
                voltage_confirmed = True
                evidence.append(
                    f"區段 {suspected_asset_id} 節點 {fault_bus} 電壓降至 {bus_v:.4f} pu（低於下限 {v_min_limit:.2f} pu），佐證故障點。"
                )

        # 推估故障類別候選（完全自 configs/fault_types.json 動態比對，並納入跨變壓器阻抗折算 W7）
        fault_type_candidates = self._infer_fault_type_candidates(
            switch_id=best_sw,
            suspected_section_id=suspected_asset_id,
            measured_max_current_a=currents.get(best_sw, 0.0),
            threshold_a=thresholds_used[best_sw],
            switch_phase_currents_a=request.switch_phase_currents_a,
            fault_type_hint=request.fault_type_hint,
        )

        # 計算狀態與信心分數（B6：只要當前拓樸存在雙電源閉環且有開關越限，一律標記 ambiguous）
        reasons: list[str] = []
        loop_hit = bool(loop_ambiguous_switches) and bool(triggered_set)
        if loop_hit:
            status = "ambiguous"
            confidence = self._compute_confidence(
                margin_ratio=margin_ratio,
                upstream_consistent=bool(upstream_ok),
                has_downstream_boundary=has_downstream_boundary,
                voltage_confirmed=voltage_confirmed,
                ambiguous=True,
                all_downstream_missing=all_downstream_missing,
                partial_downstream_missing=partial_downstream_missing,
            )
            reasons.append(
                "偵測到雙電源閉環供電（聯絡開關閉合且多條饋線出口同時閉合），"
                f"相關開關 {', '.join(sorted(loop_ambiguous_switches))} 的實際供電方向無法唯一確定，建議人工複核。"
            )
        elif len(terminal_candidates) == 1:
            status = "fault_located"
            confidence = self._compute_confidence(
                margin_ratio=margin_ratio,
                upstream_consistent=bool(upstream_ok),
                has_downstream_boundary=has_downstream_boundary,
                voltage_confirmed=voltage_confirmed,
                ambiguous=False,
                all_downstream_missing=all_downstream_missing,
                partial_downstream_missing=partial_downstream_missing,
            )
            if all_downstream_missing:
                reasons.append(
                    f"最下游觸發開關為 {best_sw}（{currents.get(best_sw, 0.0):.2f} A），"
                    f"但其直接下游相鄰開關 {', '.join(missing_downstream)} 皆缺少電流量測，"
                    f"無法排除故障位於更下游區段，暫估為區段 {suspected_asset_id} 並已降低信心值。"
                )
            elif partial_downstream_missing:
                reasons.append(
                    f"最下游觸發開關為 {best_sw}（{currents.get(best_sw, 0.0):.2f} A），"
                    f"已收測下游開關未越限，故暫研判故障位於區段 {suspected_asset_id}。"
                )
            else:
                reasons.append(
                    f"最下游觸發開關為 {best_sw}（{currents.get(best_sw, 0.0):.2f} A），"
                    f"其下游開關皆未越限，故研判故障位於區段 {suspected_asset_id}。"
                )
        else:
            status = "ambiguous"
            other_sections = [
                str(
                    directed_section_map.get(sw)
                    or self._switches_by_id[sw].get("downstream_section_id")
                    or sw
                )
                for _, _, _, sw, _ in candidate_scores
            ]
            confidence = self._compute_confidence(
                margin_ratio=margin_ratio,
                upstream_consistent=bool(upstream_ok),
                has_downstream_boundary=has_downstream_boundary,
                voltage_confirmed=voltage_confirmed,
                ambiguous=True,
                all_downstream_missing=all_downstream_missing,
                partial_downstream_missing=partial_downstream_missing,
            )
            reasons.append(
                f"偵測到多條分支或饋線同時出現最下游越限開關（候選區段：{', '.join(other_sections)}），"
                f"優先回報綜合評分最高之 {suspected_asset_id}，建議進一步複核是否為多重故障。"
            )

        if partial_downstream_missing or (missing_downstream and (loop_hit or len(terminal_candidates) > 1)):
            reasons.append(
                f"注意：下游相鄰開關 {', '.join(missing_downstream)} 缺少電流量測，無法完全排除更下游區段故障，已酌降信心值。"
            )

        if missing_upstream:
            reasons.append(
                f"注意：上游開關 {', '.join(missing_upstream)} 未達觸發門檻，可能存在量測遺漏或高阻抗邊界，已酌降信心值。"
            )

        return LocateResult(
            site_id=site_id,
            is_fault_detected=True,
            suspected_asset_id=suspected_asset_id,
            confidence=round(confidence, 4),
            status=status,
            evidence=evidence,
            reasons=reasons,
            fault_type_candidates=fault_type_candidates,
            triggered_switches=triggered_switches,
            is_simulated=self._is_simulated,
        )

    def locate_from_snapshot(
        self,
        snapshot: TelemetrySnapshot,
        fault_threshold_a: float | None = None,
        fault_type_hint: str | None = None,
    ) -> LocateResult:
        """直接以 OpenDSS TelemetrySnapshot 執行故障定位。"""
        req = LocateRequest(
            site_id=snapshot.site_id,
            switch_currents_a=dict(snapshot.switch_currents_a),
            switch_states=dict(snapshot.switch_states),
            switch_phase_currents_a=dict(snapshot.switch_phase_currents_a),
            bus_voltages_pu=dict(snapshot.bus_voltages_pu),
            fault_type_hint=fault_type_hint,
            fault_threshold_a=fault_threshold_a,
        )
        return self.locate(req)

    def locate_from_measurements(
        self,
        switch_currents_a: dict[str, float],
        switch_states: dict[str, bool] | None = None,
        switch_phase_currents_a: dict[str, dict[str, float]] | None = None,
        bus_voltages_pu: dict[str, float] | None = None,
        fault_type_hint: str | None = None,
        fault_threshold_a: float | None = None,
    ) -> LocateResult:
        """以原始量測字典呼叫規則式故障定位。"""
        req = LocateRequest(
            site_id=self._site_id,
            switch_currents_a=switch_currents_a,
            switch_states=switch_states,
            switch_phase_currents_a=switch_phase_currents_a,
            bus_voltages_pu=bus_voltages_pu,
            fault_type_hint=fault_type_hint,
            fault_threshold_a=fault_threshold_a,
        )
        return self.locate(req)

    # ------------------------------------------------------------------
    # 拓樸圖建置與輔助分析函式
    # ------------------------------------------------------------------

    def _build_effective_switch_states(
        self,
        switch_states: dict[str, bool] | None,
        currents: dict[str, float],
    ) -> dict[str, bool]:
        """統一推算有效開關狀態（部分狀態下保留未回報開關的常態推定，不誤當開路）。"""
        return {
            sw_id: self._resolve_switch_closed(sw_id, sw, switch_states, currents)
            for sw_id, sw in self._switches_by_id.items()
        }

    def _resolve_switch_closed(
        self,
        switch_id: str,
        sw_spec: dict[str, Any],
        switch_states: dict[str, bool] | None,
        currents: dict[str, float],
    ) -> bool:
        if switch_states is not None and switch_id in switch_states:
            return bool(switch_states[switch_id])
        if bool(sw_spec.get("is_tie", False)):
            return currents.get(switch_id, 0.0) > 1e-3
        return bool(sw_spec.get("normally_closed", True))

    def _build_switch_graph(
        self,
        switch_states: dict[str, bool] | None,
    ) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, str]]:
        """相容舊呼叫介面：回傳 (downstream_map, upstream_map, directed_section_map)。"""
        downstream_map, upstream_map, directed_section_map, _ = (
            self._build_switch_graph_with_ambiguity(switch_states)
        )
        return downstream_map, upstream_map, directed_section_map

    def _build_switch_graph_with_ambiguity(
        self,
        switch_states: dict[str, bool] | None,
    ) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, str], set[str]]:
        """建立有向開關上下游鄰接圖，並回傳雙電源閉環導致方向不唯一的開關集合。"""
        has_closed_tie = False
        if switch_states is not None:
            for sw_id, sw in self._switches_by_id.items():
                if bool(sw.get("is_tie", False)) and bool(switch_states.get(sw_id, False)):
                    has_closed_tie = True
                    break

        if has_closed_tie and switch_states is not None:
            return self._build_dynamic_directed_graph_with_ambiguity(switch_states)

        downstream_map: dict[str, set[str]] = {sw_id: set() for sw_id in self._switches_by_id}
        upstream_map: dict[str, set[str]] = {sw_id: set() for sw_id in self._switches_by_id}
        directed_section_map: dict[str, str] = {}

        def _is_active_non_tie(target_sw_id: str) -> bool:
            target_spec = self._switches_by_id.get(target_sw_id)
            if target_spec is None:
                return False
            if bool(target_spec.get("is_tie", False)):
                # 聯絡開關預設為常開斷點，不列入正常放射狀上下游樹，避免環路
                return False
            if switch_states is not None and target_sw_id in switch_states:
                return bool(switch_states[target_sw_id])
            return True

        for sw_id, sw in self._switches_by_id.items():
            if bool(sw.get("is_tie", False)):
                continue

            if sw.get("downstream_section_id"):
                directed_section_map[sw_id] = str(sw["downstream_section_id"])

            children: set[str] = set()
            for child_id in sw.get("downstream_switch_ids", []):
                c_id = str(child_id)
                if c_id != sw_id and _is_active_non_tie(c_id):
                    children.add(c_id)

            # 同時自區段定義補齊下游開關（確保僅定義區段層級之拓樸設定檔也能正確串接）
            downstream_sec_id = sw.get("downstream_section_id")
            if downstream_sec_id and str(downstream_sec_id) in self._sections_by_id:
                sec = self._sections_by_id[str(downstream_sec_id)]
                for child_id in sec.get("downstream_switch_ids", []):
                    c_id = str(child_id)
                    if c_id != sw_id and _is_active_non_tie(c_id):
                        children.add(c_id)

            for c_id in children:
                downstream_map[sw_id].add(c_id)
                upstream_map[c_id].add(sw_id)

        return downstream_map, upstream_map, directed_section_map, set()

    def _build_dynamic_directed_graph(
        self,
        switch_states: dict[str, bool],
    ) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, str]]:
        """相容舊呼叫介面：回傳 (downstream_map, upstream_map, directed_section_map)。"""
        downstream_map, upstream_map, directed_section_map, _ = (
            self._build_dynamic_directed_graph_with_ambiguity(switch_states)
        )
        return downstream_map, upstream_map, directed_section_map

    def _build_dynamic_directed_graph_with_ambiguity(
        self,
        switch_states: dict[str, bool],
    ) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, str], set[str]]:
        """依當下閉合開關狀態從電源出口 BFS 重建實際供電方向，並偵測雙電源閉環。"""
        downstream_map: dict[str, set[str]] = {sw_id: set() for sw_id in self._switches_by_id}
        upstream_map: dict[str, set[str]] = {sw_id: set() for sw_id in self._switches_by_id}
        directed_section_map: dict[str, str] = {}
        loop_ambiguous_switches: set[str] = set()

        # 建立 開關 <-> 區段 雙向連通關係（僅包含處於閉合狀態的開關）
        sw_sections: dict[str, set[str]] = {sw_id: set() for sw_id in self._switches_by_id}
        sec_switches: dict[str, set[str]] = {sec_id: set() for sec_id in self._sections_by_id}

        for sw_id, sw in self._switches_by_id.items():
            if not bool(switch_states.get(sw_id, False)):
                continue
            for field in ("upstream_section_id", "downstream_section_id"):
                val = sw.get(field)
                if val and str(val) in self._sections_by_id:
                    s_id = str(val)
                    sw_sections[sw_id].add(s_id)
                    sec_switches[s_id].add(sw_id)
            for val in sw.get("connected_sections", []):
                if str(val) in self._sections_by_id:
                    s_id = str(val)
                    sw_sections[sw_id].add(s_id)
                    sec_switches[s_id].add(sw_id)

        # 從所有閉合的電源出口開關執行 BFS，並追蹤每個節點所屬電源來源以偵測雙電源閉環
        visited_switches: set[str] = set()
        visited_sections: set[str] = set()
        switch_sources: dict[str, set[str]] = {sw_id: set() for sw_id in self._switches_by_id}
        section_sources: dict[str, set[str]] = {sec_id: set() for sec_id in self._sections_by_id}
        queue: deque[tuple[str, str | None, str]] = deque()
        for sw_id, sw in self._switches_by_id.items():
            if bool(sw.get("is_feeder_head", False)) and bool(switch_states.get(sw_id, False)):
                visited_switches.add(sw_id)
                switch_sources[sw_id].add(sw_id)
                queue.append((sw_id, None, sw_id))

        while queue:
            curr_sw, entry_sec, src_head = queue.popleft()
            next_sections = sorted(
                sec_id
                for sec_id in sw_sections.get(curr_sw, set())
                if sec_id != entry_sec
            )
            for sec_id in next_sections:
                section_sources[sec_id].add(src_head)
                if len(section_sources[sec_id]) > 1:
                    # 區段可由兩個以上電源出口同時到達：標記其閉合相鄰開關方向不唯一
                    for s_sw in sec_switches.get(sec_id, set()):
                        if bool(self._switches_by_id[s_sw].get("is_tie", False)):
                            loop_ambiguous_switches.add(s_sw)
                            directed_section_map.pop(s_sw, None)
                    continue
                if sec_id in visited_sections:
                    continue
                visited_sections.add(sec_id)
                directed_section_map[curr_sw] = sec_id
                for next_sw in sorted(sec_switches.get(sec_id, set())):
                    if next_sw == curr_sw:
                        continue
                    switch_sources[next_sw].add(src_head)
                    if len(switch_sources[next_sw]) > 1:
                        loop_ambiguous_switches.add(next_sw)
                        directed_section_map.pop(next_sw, None)
                        continue
                    if next_sw in visited_switches:
                        continue
                    visited_switches.add(next_sw)
                    downstream_map[curr_sw].add(next_sw)
                    upstream_map[next_sw].add(curr_sw)
                    queue.append((next_sw, sec_id, src_head))

        return downstream_map, upstream_map, directed_section_map, loop_ambiguous_switches

    @staticmethod
    def _collect_reachable(start_node: str, adjacency: dict[str, set[str]]) -> set[str]:
        """以 BFS 收集所有從 start_node 可達的節點（不含自身）。"""
        visited: set[str] = set()
        queue: deque[str] = deque(adjacency.get(start_node, set()))
        while queue:
            node = queue.popleft()
            if node == start_node or node in visited:
                continue
            visited.add(node)
            for nxt in adjacency.get(node, set()):
                if nxt not in visited and nxt != start_node:
                    queue.append(nxt)
        return visited

    @staticmethod
    def _lookup_bus_voltage(bus_voltages_pu: dict[str, float], target_bus: str) -> float | None:
        if not target_bus:
            return None
        if target_bus in bus_voltages_pu:
            return float(bus_voltages_pu[target_bus])
        lower_target = target_bus.lower()
        for bus_name, val in bus_voltages_pu.items():
            if str(bus_name).lower() == lower_target:
                return float(val)
        return None

    def _infer_fault_type_candidates(
        self,
        switch_id: str,
        suspected_section_id: str,
        measured_max_current_a: float,
        threshold_a: float,
        switch_phase_currents_a: dict[str, dict[str, float]] | None,
        fault_type_hint: str | None,
    ) -> list[str]:
        """依據故障電流相別分布與折算後等效故障阻抗，自 FaultCatalog 動態推估候選故障類別。"""
        specs = self._fault_catalog.fault_types
        if not specs:
            return []

        # 推估等效單相電壓與量測總迴路阻抗（歐姆），並動態納入系統等效戴維南阻抗 Z_sys
        v_ln_volt = (self._base_kv * 1000.0) / _SQRT3
        measured_z_hv_ohm = max(v_ln_volt / max(measured_max_current_a, 1.0), 0.05)
        system_z_hv_ohm = self._estimate_system_impedance_ohm(switch_id)

        # W7 修正：若故障區段位於降壓／升壓變壓器異電壓側（如 IEEE 13-Bus 634 為 0.48 kV），
        # 按變比平方 k^2 = (V_sys / V_sec)^2 將高壓側量測阻抗折算至故障區段側再比較設定電阻。
        sec = self._sections_by_id.get(suspected_section_id, {})
        sec_kv = float(sec.get("kv_ll") or sec.get("base_kv") or self._base_kv)
        turns_ratio_sq = (self._base_kv / sec_kv) ** 2 if sec_kv > 0 else 1.0
        measured_z_ohm = max(measured_z_hv_ohm / turns_ratio_sq, 0.01)
        system_z_ohm = system_z_hv_ohm / turns_ratio_sq

        # 若具備逐相電流，判斷越限相數（1 / 2 / 3 相）
        inferred_phases: int | None = None
        if switch_phase_currents_a and switch_id in switch_phase_currents_a:
            phase_vals = [float(v) for v in switch_phase_currents_a[switch_id].values()]
            if phase_vals:
                phase_cutoff = max(threshold_a * 0.85, measured_max_current_a * 0.45)
                high_phases = sum(1 for val in phase_vals if val >= phase_cutoff)
                if 1 <= high_phases <= 3:
                    inferred_phases = high_phases

        scored: list[tuple[int, float, str]] = []
        for spec in specs:
            spec_phases = int(spec.default_params.get("phases", 3))
            spec_r = max(float(spec.default_params.get("r_ohm", 1.0)), 0.05)
            expected_total_z = system_z_ohm + spec_r

            phase_penalty = 0 if (inferred_phases is None or spec_phases == inferred_phases) else 1
            # 採用對數總阻抗距離衡量低阻抗短路與中高阻抗故障（如 0.1 Ω vs 5 Ω vs 15~18 Ω）之相似度
            r_distance = abs(math.log(measured_z_ohm) - math.log(expected_total_z))
            scored.append((phase_penalty, r_distance, spec.code))

        scored.sort(key=lambda item: (item[0], item[1], item[2]))
        ordered_codes = [code for _, _, code in scored]

        if fault_type_hint and fault_type_hint in self._fault_catalog.codes():
            ordered_codes = [fault_type_hint] + [c for c in ordered_codes if c != fault_type_hint]

        return ordered_codes[:3]

    def _estimate_system_impedance_ohm(self, switch_id: str) -> float:
        """由拓樸電源短路容量與線路參數估計至目標開關下游區段之等效系統阻抗（歐姆）。"""
        source = self._topology.get("source") or {}
        mvasc3 = source.get("mvasc3")
        z_src = (
            (self._base_kv ** 2) / float(mvasc3)
            if mvasc3 is not None and float(mvasc3) > 0
            else 0.65
        )

        # 若區段設定含正序阻抗與長度，累積該區段之線路阻抗作為修正
        z_line = 0.0
        sw = self._switches_by_id.get(switch_id, {})
        sec_id = sw.get("downstream_section_id")
        if sec_id and str(sec_id) in self._sections_by_id:
            sec = self._sections_by_id[str(sec_id)]
            r1 = float(sec.get("r1_ohm_per_km", 0.0))
            x1 = float(sec.get("x1_ohm_per_km", 0.0))
            length_km = float(sec.get("length_km", 0.0))
            z_line = math.hypot(r1, x1) * length_km

        return max(z_src + z_line, 0.5)

    @staticmethod
    def _compute_confidence(
        margin_ratio: float,
        upstream_consistent: bool,
        has_downstream_boundary: bool,
        voltage_confirmed: bool,
        ambiguous: bool,
        all_downstream_missing: bool = False,
        partial_downstream_missing: bool = False,
    ) -> float:
        """依據過流裕度、上下游拓樸一致性與電壓佐證計算定位信心分數（0.0~1.0）。"""
        if margin_ratio >= 5.0:
            score = 0.94
        elif margin_ratio >= 2.0:
            score = 0.90
        elif margin_ratio >= 1.3:
            score = 0.84
        else:
            score = 0.78

        if has_downstream_boundary:
            score += 0.02
        if voltage_confirmed:
            score += 0.02
        if not upstream_consistent:
            score -= 0.15
        if all_downstream_missing:
            score -= 0.25
        elif partial_downstream_missing:
            score -= 0.10
        if ambiguous:
            score -= 0.25

        return max(0.1, min(0.99, score))


def locate_fault(
    topology_spec: dict[str, Any],
    request: LocateRequest,
    fault_catalog: FaultCatalog | None = None,
    fault_threshold_a: float | None = None,
) -> LocateResult:
    """函式式介面：建立規則定位器並執行單次故障定位。"""
    locator = RuleBasedFaultLocator(
        topology_spec=topology_spec,
        fault_catalog=fault_catalog,
        fault_threshold_a=fault_threshold_a,
    )
    return locator.locate(request)
