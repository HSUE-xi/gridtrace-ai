"""GridTrace AI v0.2 契約 Pydantic 資料模型（嚴格對齊 examples/v0.2/*.json）。

所有輸入模型皆採 `extra="forbid"` 與 `allow_inf_nan=False`，
符合 CONTRACT.md「輸入只用已定義鍵，數值需有限，ID 為 1～80 個英數字、底線、連字號或點」規範。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator


def _reject_dot_segments(value: str) -> str:
    if value in {".", ".."}:
        raise ValueError("ID 不可單獨使用 '.' 或 '..'。")
    return value


# CONTRACT.md：ID 為 1～80 個英數字、底線、連字號或點，區分大小寫，避免單獨使用 . 或 ..
SafeId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=80,
        pattern=r"^[A-Za-z0-9._-]+$",
    ),
    AfterValidator(_reject_dot_segments),
]

SwitchStateLiteral = Literal["OPEN", "CLOSED"]
CommandStatusLiteral = Literal["SUCCEEDED", "FAILED", "UNKNOWN"]


def format_utc_rfc3339(dt: datetime | None = None) -> str:
    """輸出 RFC 3339 UTC 時間字串（保留微秒精度，結尾 Z）。"""
    current = datetime.now(timezone.utc) if dt is None else dt.astimezone(timezone.utc)
    return current.isoformat().replace("+00:00", "Z")


class _StrictV02Model(BaseModel):
    """v0.2 嚴格基底模型：拒絕額外鍵、NaN/Inf 與不安全隱式轉型。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class V02Measurements(_StrictV02Model):
    """證據量測欄位（僅允許已定義鍵，缺省為 None）。"""

    voltage_v: float | None = None
    current_a: float | None = None
    water_m: float | None = None


class TrialEvidence(_StrictV02Model):
    """試算請求內附之單筆事件證據。"""

    source_id: SafeId
    event_id: SafeId
    checked_at: str
    measurements: V02Measurements

    @field_validator("checked_at")
    @classmethod
    def _validate_rfc3339(cls, value: str) -> str:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("時間欄位必須包含時區（RFC 3339）。")
        return value


class TrialRequest(_StrictV02Model):
    """POST /api/v1/trials 請求格式（對齊 examples/v0.2/trial-request.json）。"""

    run_id: SafeId
    incident_id: SafeId
    request_id: SafeId
    state_version: int = Field(ge=0)
    excluded_devices: list[SafeId] = Field(default_factory=list)
    evidence: list[TrialEvidence] = Field(default_factory=list)


class TrialStep(_StrictV02Model):
    """復電方案之單一開關步驟。"""

    device_id: SafeId
    target: SwitchStateLiteral


class TrialCheck(_StrictV02Model):
    """復電後驗證條件（對齊 examples/v0.2/trial-result.json）。"""

    device_id: SafeId
    min_voltage_v: float
    max_voltage_v: float


class TrialPlanResult(_StrictV02Model):
    """單一候選方案之試算結果。"""

    plan_id: SafeId
    trial_id: SafeId
    passed: bool
    steps: list[TrialStep]
    reason: str
    restored_users: int = Field(ge=0)
    critical_sites: int = Field(ge=0)
    peak_load_pct: float | None = None
    check: TrialCheck | None = None

    @model_validator(mode="after")
    def _validate_failed_plan_invariants(self) -> TrialPlanResult:
        if not self.passed:
            if self.steps:
                raise ValueError("不合格方案（passed=False）不可包含操作步驟（steps 必須為空）。")
            if self.check is not None:
                raise ValueError("不合格方案（passed=False）不可包含驗證條件（check 必須為 None）。")
        return self


class TrialResult(_StrictV02Model):
    """POST /api/v1/trials 回應格式（對齊 examples/v0.2/trial-result.json）。"""

    run_id: SafeId
    incident_id: SafeId
    request_id: SafeId
    state_version: int = Field(ge=0)
    plans: list[TrialPlanResult]


class AgentContextResponse(_StrictV02Model):
    """GET /api/v1/runs/{run_id}/context 回應（對齊 examples/v0.2/agent-context.json）。"""

    run_id: SafeId
    incident_id: SafeId
    state_version: int = Field(ge=0)
    observed_at: str
    rain_mm_h: float = Field(ge=0)
    water_m: float = Field(ge=0)
    water_device_id: SafeId
    blocked_devices: list[SafeId]
    switches: dict[SafeId, SwitchStateLiteral]
    spare_capacity_kw: float = Field(ge=0)


class WaveformResponse(_StrictV02Model):
    """GET /api/v1/runs/{run_id}/waveforms/{waveform_ref}（對齊 model-request.json）。"""

    run_id: SafeId
    incident_id: SafeId
    source_id: SafeId
    event_id: SafeId
    waveform_ref: SafeId
    sample_rate_hz: int = Field(gt=0)
    voltage_v: list[float]
    current_a: list[float]


class SimulatorCommand(_StrictV02Model):
    """後端→模擬器指令格式（對齊 examples/v0.2/command.json）。"""

    run_id: SafeId
    execution_id: SafeId
    command_id: SafeId
    step: int = Field(ge=1)
    device_id: SafeId
    target: SwitchStateLiteral


class SimulatorQuery(_StrictV02Model):
    """後端→模擬器指令查詢格式（對齊 examples/v0.2/query.json）。"""

    run_id: SafeId
    execution_id: SafeId
    command_id: SafeId


class SimulatorReply(_StrictV02Model):
    """模擬器→後端回覆格式（對齊 examples/v0.2/reply.json）。"""

    run_id: SafeId
    execution_id: SafeId
    command_id: SafeId
    step: int = Field(ge=1)
    device_id: SafeId
    target: SwitchStateLiteral
    status: CommandStatusLiteral
    actual: SwitchStateLiteral | None
    completed_at: str


class VerificationMeasurement(_StrictV02Model):
    """復電獨立驗證量測項目。"""

    device_id: SafeId
    voltage_v: float


class ExecutionVerificationResponse(_StrictV02Model):
    """GET /api/v1/runs/{run_id}/executions/{execution_id}/verification（對齊 verification.json）。"""

    run_id: SafeId
    execution_id: SafeId
    observed_at: str
    switches: dict[SafeId, SwitchStateLiteral]
    measurements: list[VerificationMeasurement]
