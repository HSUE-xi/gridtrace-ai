import time
import uuid
from threading import RLock
from contextlib import contextmanager
from fastapi import HTTPException
from sqlalchemy import (Table, Column, String, JSON, Integer, MetaData, UniqueConstraint,
                        Boolean, create_engine, select, update, insert)
from pydantic import ValidationError
from models import EVENT, HEART, Event, Heartbeat
from state import initial, tick, transition, stamp

meta = MetaData()
runs = Table("simulation_runs", meta, Column("run_id", String, primary_key=True),
             Column("snapshot", JSON, nullable=False))
events = Table("events", meta, Column("id", String, primary_key=True),
               *[Column(name, String, index=True) for name in
                 ("source_id", "event_id", "run_id", "incident_id", "device_id",
                  "event_type", "severity", "occurred_at", "received_at")],
               Column("device_verified", Boolean), Column("payload", JSON),
               UniqueConstraint("source_id", "event_id"))
logs = Table("connectivity_logs", meta, Column("id", Integer, primary_key=True),
             Column("run_id", String, index=True), Column("device_id", String),
             Column("status", String), Column("at", String))
errors = Table("ingestion_errors", meta, Column("id", Integer, primary_key=True),
               Column("reason", String), Column("size", Integer), Column("at", String))
conflicts = Table("event_conflicts", meta, Column("id", Integer, primary_key=True),
                  Column("original_id", String), Column("payload", JSON), Column("at", String))

drafts = Table("agent_drafts", meta,
               Column("draft_id", String, primary_key=True),
               Column("run_id", String, nullable=False), Column("incident_id", String, nullable=False),
               Column("submission_id", String, nullable=False),
               Column("version", Integer, nullable=False), Column("status", String, nullable=False),
               Column("dependencies", JSON, nullable=False), Column("payload", JSON, nullable=False),
               UniqueConstraint("run_id", "incident_id", "submission_id"),
               UniqueConstraint("run_id", "incident_id", "version"))
trials = Table("trial_results", meta,
               Column("run_id", String, primary_key=True), Column("incident_id", String, primary_key=True),
               Column("trial_id", String, primary_key=True), Column("result", JSON, nullable=False))


def snapshot(c, rid, required=True):
    s = c.scalar(select(runs.c.snapshot).where(runs.c.run_id == rid))
    if required and not s:
        raise HTTPException(404, "unknown run")
    return s


def save(c, rid, s, now, beat=None):
    for device, status in tick(s, now, beat):
        c.execute(insert(logs).values(run_id=rid, device_id=device, status=status, at=stamp(now)))
    offline = {k for k, v in s["states"].items() if v == "OFFLINE"}
    if offline or s["down"] or s["phase"] == "ended":
        active = select(drafts).where(drafts.c.run_id == rid, drafts.c.status == "PENDING_REVIEW")
        for row in c.execute(active).all():
            if s["down"] or s["phase"] == "ended" or offline.intersection(row.dependencies):
                c.execute(update(drafts).where(drafts.c.draft_id == row.draft_id).values(status="EXPIRED"))
    c.execute(update(runs).where(runs.c.run_id == rid).values(snapshot=s))


def event_view(row):
    return dict(row.payload, id=row.id, received_at=row.received_at,
                device_verified=row.device_verified)


class Store:
    # One process owns MQTT and the state machine. Serialize writes across its threads.
    def __init__(self, url, clock=time.time):
        self.engine = create_engine(url, pool_pre_ping=True, hide_parameters=True)
        self.lock = RLock()
        self.clock = clock

    @contextmanager
    def tx(self):
        with self.lock, self.engine.begin() as c:
            yield c

    def register(self, rid, data):
        if rid != data.run_id:
            raise HTTPException(422, "run_id mismatch")
        reg = data.model_dump(mode="json")
        reg["devices"].sort(key=lambda d: d["device_id"])
        with self.tx() as c:
            s = snapshot(c, rid, False)
            if s and s["reg"] != reg:
                raise HTTPException(409, "use a new run_id")
            if not s:
                s = initial(reg, self.clock())
                c.execute(insert(runs).values(run_id=rid, snapshot=s))
                c.execute(update(events).where(
                    events.c.run_id == rid, events.c.source_id == data.source_id,
                    events.c.device_id.in_([d.device_id for d in data.devices])
                ).values(device_verified=True))
            return dict(run_id=rid, phase=s["phase"])

    def advance(self, rid, action=None):
        with self.tx() as c:
            now = self.clock()
            s = snapshot(c, rid)
            save(c, rid, s, now)
            if action:
                transition(s, action, now)
                save(c, rid, s, now)
            return s

    def sweep(self):
        with self.tx() as c:
            now = self.clock()
            for rid, s in c.execute(select(runs)).all():
                if s["phase"] == "running":
                    save(c, rid, s, now)

    def ingest(self, topic, raw):
        with self.tx() as c:
            now = self.clock()

            def reject(reason):
                c.execute(insert(errors).values(reason=reason, size=len(raw), at=stamp(now)))
                return "invalid"

            if topic not in (EVENT, HEART) or len(raw) > 262144:
                return reject("topic_or_size")
            try:
                obj = (Event if topic == EVENT else Heartbeat).model_validate_json(raw)
            except ValidationError as exc:
                return reject(exc.errors(include_input=False)[0]["type"])
            rid = obj.run_id
            s = snapshot(c, rid, False)
            matched = s and s["reg"]["source_id"] == obj.source_id
            if topic == HEART:
                if not matched:
                    return reject("unknown_source")
                if s["phase"] != "running" or obj.sequence <= s["seq"]:
                    return "ignored"
                save(c, rid, s, now)
                save(c, rid, s, now, obj)
                return "heartbeat"

            payload = obj.model_dump(mode="json")
            payload["occurred_at"] = stamp(obj.occurred_at.timestamp())
            old = c.execute(select(events).where(events.c.source_id == obj.source_id,
                                                  events.c.event_id == obj.event_id)).first()
            if old:
                if old.payload == payload:
                    return "duplicate"
                c.execute(insert(conflicts).values(original_id=old.id, payload=payload, at=stamp(now)))
                return "conflict"
            verified = bool(matched and any(d["device_id"] == obj.device_id
                                            for d in s["reg"]["devices"]))
            fields = {k: v for k, v in payload.items() if k in events.c}
            c.execute(insert(events).values(**fields, id=str(uuid.uuid4()), payload=payload,
                                           received_at=stamp(now), device_verified=verified))
            if (verified and obj.incident_id and obj.event_type == "HIGH_WATER"
                    and obj.measurements.get("water_m", 0) >= .8):
                c.execute(update(drafts).where(drafts.c.run_id == rid,
                          drafts.c.incident_id == obj.incident_id,
                          drafts.c.status == "PENDING_REVIEW").values(status="EXPIRED"))
            return "created"
