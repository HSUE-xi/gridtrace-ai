from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, AwareDatetime, model_validator

ID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,80}$")]
PREFIX = "gridtrace/v1/simulator/"
EVENT, HEART = PREFIX + "events", PREFIX + "heartbeat"


class Base(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class Envelope(Base):
    schema_version: Literal["1.0"]
    run_id: ID
    source_id: ID


class Device(Base):
    device_id: ID
    kind: Literal["switch", "meter", "water"]
    location: Annotated[str, Field(pattern=r"^[ABC][123]$")]


class Point(Base):
    device_id: ID
    reporting: bool


class DeviceList(Envelope):
    @model_validator(mode="after")
    def unique(self):
        if len({d.device_id for d in self.devices}) != len(self.devices):
            raise ValueError("duplicate device")
        return self


class Registration(DeviceList):
    devices: list[Device] = Field(min_length=1, max_length=1000)
    interval_seconds: int = Field(default=5, ge=1, le=3600)


class Heartbeat(DeviceList):
    devices: list[Point] = Field(max_length=1000)
    sequence: int = Field(ge=0)
    sent_at: AwareDatetime


class Event(Envelope):
    event_id: ID
    incident_id: ID | None = None
    device_id: ID
    event_type: ID
    severity: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
    occurred_at: AwareDatetime
    measurements: dict[ID, float] = Field(default_factory=dict, max_length=64)
    waveform_ref: ID | None = None
