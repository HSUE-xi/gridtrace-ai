import json
from pathlib import Path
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


def simulator_topology(path):
    """Opt-in, operator-provided PR #1 mapping. Never trust a context to register devices."""
    if not path:
        return None
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if (data.get("is_simulated") is not True or data.get("schema_version") != "1.0"
            or data.get("site_id") != "SITE_SIX_SECTION_11KV"):
        raise ValueError("Expected the simulated six-section map")
    topology = {key: Device(device_id=key, kind=item["kind"], location=item["location"])
                for key, item in data["device_to_asset"].items()}
    if (set(topology) != {"SW-01", "SW-02", "SW-03", "SW-04", "MT-01", "WL-01"}
            or topology["SW-04"] != Device(device_id="SW-04", kind="switch", location="A2")):
        raise ValueError("Incompatible six-section topology")
    return topology


def match_registration(body, topology):
    if topology is None:
        return body, []
    supplied = {d.device_id: d for d in body.devices}
    if supplied == topology:
        return body, []
    if body.source_id == "sim-01" and supplied == {k: v for k, v in topology.items() if k != "SW-04"}:
        return body.model_copy(update={"devices": [*body.devices, topology["SW-04"]]}), ["SW-04"]
    raise ValueError("DEVICE_MAP_MISMATCH")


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
