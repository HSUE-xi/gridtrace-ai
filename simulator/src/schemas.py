"""全專案共用 Pydantic 資料結構定義。

所有位置與設備識別欄位統一使用 ``site_id`` 與 ``asset_id``，
並以 ``is_simulated=True`` 明確標記本模組產出皆屬假設參數之模擬結果。
"""

from __future__ import annotations

import math
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class FaultTypeSpec(BaseModel):
    """單一可擴充故障類別規格（由 configs/fault_types.json 載入）。"""

    code: str = Field(..., description="故障類別代碼，例如 three_phase_short、tree_contact")
    display_name: str = Field(..., description="繁體中文顯示名稱")
    detection_mode: Literal["rule", "model"] = Field(
        default="rule",
        description="判別方式：rule（規則式）或 model（模型式）",
    )
    severity: str = Field(default="high", description="嚴重程度分級")
    description: str = Field(default="", description="故障類別說明")
    default_params: dict[str, Any] = Field(
        default_factory=dict,
        description="預設模擬參數（例如 phases、r_ohm）",
    )


class FaultCatalog(BaseModel):
    """故障類別設定檔完整結構。"""

    schema_version: str = Field(default="1.0")
    is_simulated: bool = Field(default=True)
    parameter_note: str = Field(default="")
    default_fault_type: str = Field(default="three_phase_short")
    fault_types: list[FaultTypeSpec] = Field(default_factory=list)

    def get_by_code(self, code: str) -> FaultTypeSpec:
        """依故障類別代碼查詢規格，找不到時拋出 KeyError。"""
        for spec in self.fault_types:
            if spec.code == code:
                return spec
        available = ", ".join(spec.code for spec in self.fault_types)
        raise KeyError(f"未知的故障類別代碼 '{code}'，目前設定檔支援：[{available}]")

    def codes(self) -> list[str]:
        """回傳所有已定義之故障類別代碼列表。"""
        return [spec.code for spec in self.fault_types]


class ActiveFaultSpec(BaseModel):
    """目前注入於模擬電網中的故障紀錄。"""

    model_config = ConfigDict(allow_inf_nan=False)

    fault_asset_id: str = Field(..., description="故障所屬區段或設備 asset_id")
    bus_name: str = Field(..., description="OpenDSS 故障注入節點名稱")
    fault_type: str = Field(..., description="故障類別代碼")
    phases: int = Field(default=3, ge=1, le=3, description="故障相數（1~3）")
    r_ohm: float = Field(default=0.1, gt=0.0, description="故障電阻（歐姆）")


class SwitchMeasurement(BaseModel):
    """單一開關監測點之電流與負載率量測結果。"""

    asset_id: str = Field(..., description="開關 asset_id")
    closed: bool = Field(..., description="開關狀態（True=閉合，False=開啟）")
    phase_currents_a: dict[str, float] = Field(
        default_factory=dict,
        description="各相電流大小（安培），鍵值如 A/B/C",
    )
    max_current_a: float = Field(default=0.0, description="三相最大電流（安培）")
    rated_current_a: float = Field(..., gt=0.0, description="額定電流（安培）")
    loading_pct: float = Field(default=0.0, description="開關負載率（%）")


class LineMeasurement(BaseModel):
    """單一區段線路之電流與負載率量測結果。"""

    asset_id: str = Field(..., description="線路 asset_id")
    section_id: str = Field(..., description="所屬區段 asset_id")
    max_current_a: float = Field(default=0.0, description="三相最大電流（安培）")
    rated_current_a: float = Field(..., gt=0.0, description="額定電流（安培）")
    loading_pct: float = Field(default=0.0, description="線路負載率（%）")


class TelemetrySnapshot(BaseModel):
    """單次 OpenDSS 潮流計算後的結構化電網量測快照。"""

    site_id: str = Field(..., description="場域／電網識別碼")
    timestamp_utc: str = Field(..., description="UTC ISO-8601 時間戳記")
    converged: bool = Field(..., description="OpenDSS 潮流是否收斂")
    is_simulated: bool = Field(default=True, description="是否為假設參數模擬結果")
    fault_asset_id: Optional[str] = Field(
        default=None,
        description="當前注入故障的區段或設備 asset_id（正常運轉時為 None）",
    )
    fault_type: Optional[str] = Field(
        default=None,
        description="當前注入故障類別代碼（正常運轉時為 None）",
    )
    active_faults: list[ActiveFaultSpec] = Field(
        default_factory=list,
        description="目前啟用中之全部故障清單",
    )
    bus_voltages_pu: dict[str, float] = Field(
        default_factory=dict,
        description="各節點代表電壓標么值（受電節點取三相最小值以保守檢核低電壓；失電節點為 0.0）",
    )
    bus_phase_voltages_pu: dict[str, dict[str, float]] = Field(
        default_factory=dict,
        description="各節點逐相電壓標么值（鍵值如 A/B/C）",
    )
    switch_states: dict[str, bool] = Field(
        default_factory=dict,
        description="各開關狀態對照表（True=閉合，False=開啟）",
    )
    switch_currents_a: dict[str, float] = Field(
        default_factory=dict,
        description="各開關三相最大電流（安培）",
    )
    switch_phase_currents_a: dict[str, dict[str, float]] = Field(
        default_factory=dict,
        description="各開關逐相電流（安培）",
    )
    switch_measurements: dict[str, SwitchMeasurement] = Field(
        default_factory=dict,
        description="各開關完整量測資訊",
    )
    line_loading_pct: dict[str, float] = Field(
        default_factory=dict,
        description="各區段線路負載率（%）",
    )
    line_measurements: dict[str, LineMeasurement] = Field(
        default_factory=dict,
        description="各區段線路完整量測資訊",
    )
    min_energized_voltage_pu: Optional[float] = Field(
        default=None,
        description="受電節點中之最低電壓（pu）",
    )
    max_energized_voltage_pu: Optional[float] = Field(
        default=None,
        description="受電節點中之最高電壓（pu）",
    )
    max_loading_pct: float = Field(
        default=0.0,
        description="全部線路與開關中之最大負載率（%）",
    )
    anomalies: list[str] = Field(
        default_factory=list,
        description="潮流計算偵測到的異常警告清單",
    )


class GridStateSnapshot(BaseModel):
    """電網可還原狀態快照（供復電試算 try...finally 防狀態汙染使用）。"""

    model_config = ConfigDict(allow_inf_nan=False)

    site_id: str
    switch_states: dict[str, bool]
    active_faults: list[ActiveFaultSpec] = Field(default_factory=list)
    load_scale: float = Field(default=1.0, gt=0.0)
    rated_current_overrides: dict[str, float] = Field(default_factory=dict)


class LocateRequest(BaseModel):
    """故障定位請求結構（可供 Phase 2 規則引擎與 Phase 4 API 共用）。"""

    model_config = ConfigDict(allow_inf_nan=False)

    site_id: str = Field(default="SITE_SIX_SECTION_11KV")
    switch_currents_a: dict[str, float] = Field(
        ...,
        description="各開關量測最大電流（安培）",
    )
    switch_states: Optional[dict[str, bool]] = Field(
        default=None,
        description="各開關狀態（True=閉合，False=開啟），選填",
    )
    switch_phase_currents_a: Optional[dict[str, dict[str, float]]] = Field(
        default=None,
        description="各開關逐相電流（安培），選填，可用於輔助推斷單/雙/三相故障",
    )
    bus_voltages_pu: Optional[dict[str, float]] = Field(
        default=None,
        description="各節點電壓（pu），選填",
    )
    fault_type_hint: Optional[str] = Field(
        default=None,
        description="外部提示之故障類別代碼，選填",
    )
    fault_threshold_a: Optional[float] = Field(
        default=None,
        gt=0.0,
        description="覆寫預設故障電流門檻（安培），選填",
    )

    @field_validator("switch_currents_a")
    @classmethod
    def _validate_switch_currents(cls, value: dict[str, float]) -> dict[str, float]:
        for sw_id, current in value.items():
            if not math.isfinite(current) or current < 0.0:
                raise ValueError(
                    f"開關 {sw_id} 電流值必須為大於等於 0 的有限數值，收到：{current}"
                )
        return value

    @field_validator("fault_threshold_a")
    @classmethod
    def _validate_fault_threshold(cls, value: Optional[float]) -> Optional[float]:
        if value is not None and (not math.isfinite(value) or value <= 0.0):
            raise ValueError(f"fault_threshold_a 必須為大於 0 的有限數值，收到：{value}")
        return value


class LocateResult(BaseModel):
    """故障定位輸出結果結構。"""

    site_id: str
    is_fault_detected: bool
    suspected_asset_id: Optional[str] = Field(
        default=None,
        description="研判之故障區段或設備 asset_id；正常無故障時為 None",
    )
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    status: str = Field(
        ...,
        description="定位狀態，例如 normal、fault_located、ambiguous、unresolved",
    )
    evidence: list[str] = Field(default_factory=list, description="定位佐證清單")
    reasons: list[str] = Field(default_factory=list, description="研判理由說明")
    fault_type_candidates: list[str] = Field(
        default_factory=list,
        description="候選故障類別代碼（來自 configs/fault_types.json）",
    )
    triggered_switches: list[str] = Field(
        default_factory=list,
        description="超過故障門檻的開關 asset_id 列表",
    )
    is_simulated: bool = Field(default=True)


class SwitchAction(BaseModel):
    """單一步驟開關操作指令。"""

    asset_id: str = Field(..., description="目標開關 asset_id")
    closed: bool = Field(..., description="目標狀態（True=閉合，False=開啟）")
    reason: str = Field(default="", description="操作原因說明")


class RestorationPlan(BaseModel):
    """故障隔離與聯絡開關轉供復電候選方案。"""

    plan_id: str
    site_id: str
    fault_asset_id: str
    description: str
    isolation_actions: list[SwitchAction] = Field(default_factory=list)
    restoration_actions: list[SwitchAction] = Field(default_factory=list)
    all_actions: list[SwitchAction] = Field(default_factory=list)
    isolated_assets: list[str] = Field(default_factory=list)
    restored_assets: list[str] = Field(default_factory=list)


class PlanEvaluateRequest(BaseModel):
    """復電方案試算 API 請求結構。"""

    model_config = ConfigDict(allow_inf_nan=False)

    site_id: str = Field(default="SITE_SIX_SECTION_11KV")
    fault_asset_id: Optional[str] = Field(
        default=None,
        description="發生故障之區段 asset_id（自動產生隔離與復電方案時使用）",
    )
    candidate_actions: Optional[list[SwitchAction]] = Field(
        default=None,
        description="自訂候選開關操作步驟（選填；若省略則由系統依 fault_asset_id 產生）",
    )
    load_scale: Optional[float] = Field(
        default=None,
        gt=0.0,
        description="選填負載倍率（例如 1.8 用於高負載安全邊界試算）",
    )
    rated_current_overrides: Optional[dict[str, float]] = Field(
        default=None,
        description="選填覆寫特定線路或開關額定電流（安培），用於模擬降額限制",
    )
    voltage_min_pu: Optional[float] = Field(default=None, gt=0.0)
    voltage_max_pu: Optional[float] = Field(default=None, gt=0.0)
    max_loading_limit_pct: Optional[float] = Field(default=None, gt=0.0)


class PlanEvaluationResult(BaseModel):
    """單一復電方案經 OpenDSS 試算後之安全性評估結果。"""

    plan_id: str
    site_id: str
    fault_asset_id: str
    is_safe: bool
    converged: bool
    bus_voltages_pu: dict[str, float] = Field(default_factory=dict)
    min_voltage_pu: Optional[float] = None
    max_voltage_pu: Optional[float] = None
    max_loading_pct: float = 0.0
    line_loading_pct: dict[str, float] = Field(default_factory=dict)
    switch_loading_pct: dict[str, float] = Field(default_factory=dict)
    violations: list[str] = Field(default_factory=list)
    state_restored: bool = Field(
        default=True,
        description="確認試算結束後是否已完整還原原本電網狀態",
    )
    isolated_assets: list[str] = Field(default_factory=list)
    restored_assets: list[str] = Field(default_factory=list)
    actions: list[SwitchAction] = Field(default_factory=list)
    is_simulated: bool = Field(default=True)


class SwitchOperateRequest(BaseModel):
    """人工核准後操作開關之請求結構。"""

    closed: bool = Field(..., description="欲切換的開關狀態（True=閉合，False=開啟）")
    approved: bool = Field(
        default=False,
        description="是否已完成人工核准（必須為 True 始可執行操作）",
    )
    operator_id: Optional[str] = Field(default=None, description="操作人員代號（選填）")
    operator_note: str = Field(default="", description="操作備註說明")


class SwitchOperateResponse(BaseModel):
    """人工核准操作開關後之回傳結果（含重讀電網量測）。"""

    site_id: str
    asset_id: str
    previous_closed: bool
    current_closed: bool
    approved: bool
    operator_note: str = ""
    telemetry: TelemetrySnapshot
    is_simulated: bool = True
