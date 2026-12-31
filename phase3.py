"""Phase 3: immutable submissions and simulated restoration trials. No execution."""
from datetime import datetime
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from auth import allow
from pydantic import AwareDatetime, Field
from sqlalchemy import select, insert, update, func

from models import Base, ID
from storage import drafts, events, trials, snapshot, save

Switch = Literal["OPEN", "CLOSED"]


class Evidence(Base):
    source_id: ID
    event_id: ID
    checked_at: AwareDatetime = Field(strict=False)
    measurements: dict[ID, float] = Field(min_length=1, max_length=64)


class Step(Base):
    device_id: ID
    target: Switch


class Check(Base):
    device_id: ID
    min_voltage_v: float
    max_voltage_v: float


class Plan(Base):
    plan_id: ID
    trial_id: ID
    passed: bool
    steps: list[Step] = Field(max_length=256)
    reason: str = Field(min_length=1, max_length=2000, pattern=r"\S")
    restored_users: int = Field(ge=0)
    critical_sites: int = Field(ge=0)
    peak_load_pct: float | None = Field(ge=0)
    check: Check | None


class Case(Base):
    run_id: ID
    incident_id: ID
    state_version: int = Field(ge=0)


class Context(Case):
    observed_at: AwareDatetime = Field(strict=False)
    rain_mm_h: float = Field(ge=0)
    water_m: float = Field(ge=0)
    water_device_id: ID
    blocked_devices: list[ID]
    switches: dict[ID, Switch]
    spare_capacity_kw: float = Field(ge=0)


class Submission(Case):
    schema_version: Literal["1.0"]
    source_id: ID
    submission_id: ID
    evidence: list[Evidence] = Field(min_length=1, max_length=256)
    ranking_version: Literal["v1"]
    recommended_id: ID | None
    plans: list[Plan] = Field(min_length=1, max_length=64)


class Review(Submission):
    draft_id: ID
    version: int
    status: Literal["PENDING_REVIEW", "SUPERSEDED", "EXPIRED", "NO_FEASIBLE_PLAN", "STANDBY", "RETURNED"]


class History(Base):
    items: list[Review]
    total: int


class Result(Case):
    plan: Plan


def require(condition, code, status=422):
    if not condition:
        raise HTTPException(status, code)


def review(row):
    return dict(row.payload, draft_id=row.draft_id, version=row.version, status=row.status)


def scope(table, rid, iid):
    return (table.c.run_id == rid) & (table.c.incident_id == iid)


def verify_evidence(c, body, devices):
    seen, required, blocked = set(), set(), set()
    for item in body.evidence:
        key = item.source_id, item.event_id
        require(key not in seen, "DUPLICATE_EVIDENCE")
        seen.add(key)
        event = c.execute(select(events).where(
            scope(events, body.run_id, body.incident_id),
            events.c.source_id == item.source_id, events.c.event_id == item.event_id)).first()
        require(event and event.device_verified, "UNKNOWN_EVIDENCE")
        require(item.checked_at >= datetime.fromisoformat(event.occurred_at), "EARLY_CHECK")
        readings = event.payload["measurements"]
        require(item.measurements.items() <= readings.items(), "MEASUREMENT_MISMATCH")
        device = devices[event.device_id]
        if device["kind"] != "switch":
            required.add(event.device_id)
        if readings.get("water_m", 0) >= 0.8:
            blocked.update(k for k, d in devices.items() if d["location"] == device["location"])
    # A submission cannot omit a known flood alarm to make a blocked path eligible.
    water = select(events).where(scope(events, body.run_id, body.incident_id),
                                 events.c.device_verified.is_(True),
                                 events.c.event_type == "HIGH_WATER")
    for row in c.execute(water):
        if row.payload["measurements"].get("water_m", 0) >= .8:
            require((row.source_id, row.event_id) in seen, "MISSING_WATER_EVIDENCE")
    return required, blocked


def verify_plans(body, devices, blocked, required, switches):
    for field in ("plan_id", "trial_id"):
        require(len({getattr(p, field) for p in body.plans}) == len(body.plans),
                "DUPLICATE_" + field.upper())
    candidates = []
    for p in body.plans:
        if not p.passed:
            require(not p.steps and p.check is None, "FAILED_PLAN_HAS_ACTIONS")
            continue
        require(p.peak_load_pct is not None and p.peak_load_pct <= 100, "INVALID_LOAD")
        states = switches.copy()
        for step in p.steps:
            key = step.device_id
            require(devices.get(key, {}).get("kind") == "switch", "UNKNOWN_SWITCH")
            require(key not in blocked, "BLOCKED_SWITCH")
            require(states.get(key) != step.target, "REDUNDANT_STEP")
            states[key] = step.target
        if not p.check and not p.restored_users and not p.critical_sites:
            continue  # Simulator can report a feasible isolation with no restored load.
        require(p.steps and p.check, "MISSING_VERIFICATION")
        meter = p.check.device_id
        require(devices.get(meter, {}).get("kind") == "meter", "UNKNOWN_METER")
        require(209 <= p.check.min_voltage_v <= p.check.max_voltage_v <= 231, "INVALID_VOLTAGE")
        required.add(meter)
        candidates.append((-p.critical_sites, -p.restored_users, len(p.steps), p.plan_id))
    best = min(candidates)[-1] if candidates else None
    require(body.recommended_id == best, "RANKING_MISMATCH")


def store_trials(c, body):
    expired = select(drafts.c.payload).where(scope(drafts, body.run_id, body.incident_id),
                                             drafts.c.status == "EXPIRED")
    retired = {plan["trial_id"] for old in c.scalars(expired) for plan in old["plans"]}
    for plan in body.plans:
        require(plan.trial_id not in retired, "RETRIAL_REQUIRED", 409)
        key = (body.run_id, body.incident_id, plan.trial_id)
        query = select(trials.c.result).where(scope(trials, *key[:2]), trials.c.trial_id == key[2])
        old = c.scalar(query)
        result = dict(run_id=body.run_id, incident_id=body.incident_id,
                      state_version=body.state_version, plan=plan.model_dump(mode="json"))
        if old:
            require(result == old, "TRIAL_CONFLICT", 409)
        else:
            c.execute(insert(trials).values(run_id=key[0], incident_id=key[1],
                                           trial_id=key[2], result=result))


def draft_router(db):
    router = APIRouter(tags=["Phase 3"])
    case = "/runs/{run_id}/incidents/{incident_id}"
    collection = case + "/drafts"

    @router.put("/runs/{run_id}/context", dependencies=[Depends(allow("simulator"))])
    def observe(run_id: ID, body: Context):
        """Import a simulator snapshot, without changing any switch."""
        require(run_id == body.run_id, "RUN_MISMATCH")
        with db.tx() as c:
            s = snapshot(c, run_id)
            require(s["phase"] == "running", "INACTIVE_RUN", 409)
            devices = {d["device_id"]: d for d in s["reg"]["devices"]}
            require(set(body.switches) == {k for k, v in devices.items() if v["kind"] == "switch"}
                    and set(body.blocked_devices) <= devices.keys()
                    and devices.get(body.water_device_id, {}).get("kind") == "water", "UNKNOWN_DEVICE")
            old = s.get("context")
            require(body.state_version >= s.get("state_version", 0), "STALE_CONTEXT", 409)
            if old and body.state_version == old["state_version"]:
                require(body.observed_at >= datetime.fromisoformat(old["observed_at"]), "STALE_CONTEXT", 409)
            blocked = set(body.blocked_devices)
            if body.water_m >= .8:
                location = devices[body.water_device_id]["location"]
                blocked.update(k for k, d in devices.items() if d["location"] == location)
            current = body.model_dump(mode="json")
            current["blocked_devices"] = sorted(blocked)
            changed = old and any(old[k] != current[k] for k in ("switches", "blocked_devices"))
            pending = select(drafts).where(drafts.c.run_id == run_id, drafts.c.status == "PENDING_REVIEW")
            expired = 0
            for row in c.execute(pending).all():
                if changed or row.payload["state_version"] != body.state_version or (
                    not old and any(step["device_id"] in blocked for p in row.payload["plans"]
                                    for step in p["steps"])):
                    c.execute(update(drafts).where(drafts.c.draft_id == row.draft_id).values(status="EXPIRED"))
                    expired += 1
            s.update(context=current, state_version=body.state_version)
            save(c, run_id, s, db.clock())
            return {"state_version": body.state_version, "expired": expired}

    @router.post(collection, status_code=201, response_model=Review, responses={200: {"model": Review}},
                 dependencies=[Depends(allow("agent"))])
    def submit(run_id: ID, incident_id: ID, body: Submission, response: Response):
        require((body.run_id, body.incident_id) == (run_id, incident_id), "CASE_MISMATCH")
        payload = body.model_dump(mode="json")
        group = scope(drafts, run_id, incident_id)
        with db.lock:
            s = db.advance(run_id)
            with db.tx() as c:
                existing = c.execute(select(drafts).where(group,
                                     drafts.c.submission_id == body.submission_id)).first()
                if existing:
                    require(existing.payload == payload, "SUBMISSION_CONFLICT", 409)
                    response.status_code = 200
                    return review(existing)
                require(s["phase"] == "running", "INACTIVE_RUN", 409)
                ctx = s.get("context", {})
                require(body.state_version >= s.get("state_version", 0), "STALE_DRAFT", 409)
                if ctx:
                    require(body.state_version == ctx["state_version"], "REFRESH_CONTEXT", 409)
                devices = {d["device_id"]: d for d in s["reg"]["devices"]}
                required, blocked = verify_evidence(c, body, devices)
                blocked.update(ctx.get("blocked_devices", []))
                verify_plans(body, devices, blocked, required, ctx.get("switches", {}))
                if body.recommended_id:
                    require(not s["down"] and all(s["states"][d] == "ONLINE" for d in required),
                            "STALE_DRAFT", 409)
                store_trials(c, body)
                if body.state_version > s.get("state_version", -1):
                    c.execute(update(drafts).where(drafts.c.run_id == run_id,
                              drafts.c.status == "PENDING_REVIEW").values(status="EXPIRED"))
                    s["state_version"] = body.state_version
                    save(c, run_id, s, db.clock())
                version = (c.scalar(select(func.max(drafts.c.version)).where(group)) or 0) + 1
                c.execute(update(drafts).where(group, drafts.c.status == "PENDING_REVIEW")
                          .values(status="SUPERSEDED"))
                status = "PENDING_REVIEW" if body.recommended_id else "NO_FEASIBLE_PLAN"
                key = str(uuid4())
                c.execute(insert(drafts).values(draft_id=key, version=version, status=status,
                          run_id=run_id, incident_id=incident_id, submission_id=body.submission_id,
                          dependencies=sorted(required), payload=payload))
                return dict(payload, draft_id=key, version=version, status=status)

    @router.get(collection, response_model=History)
    def history(run_id: ID, incident_id: ID, limit: int = Query(100, ge=1, le=1000),
                offset: int = Query(0, ge=0)):
        db.advance(run_id)
        group = scope(drafts, run_id, incident_id)
        with db.tx() as c:
            q = select(drafts).where(group).order_by(drafts.c.version.desc())
            return dict(items=[review(r) for r in c.execute(q.limit(limit).offset(offset))],
                        total=c.scalar(select(func.count()).select_from(drafts).where(group)))

    @router.get("/drafts/{draft_id}", response_model=Review)
    def detail(draft_id: ID):
        q = select(drafts).where(drafts.c.draft_id == draft_id)
        with db.tx() as c:
            rid = c.scalar(select(drafts.c.run_id).where(drafts.c.draft_id == draft_id))
        require(rid, "UNKNOWN_DRAFT", 404)
        db.advance(rid)
        with db.tx() as c:
            return review(c.execute(q).one())

    @router.get(case + "/trials/{trial_id}", response_model=Result)
    def trial(run_id: ID, incident_id: ID, trial_id: ID):
        with db.tx() as c:
            result = c.scalar(select(trials.c.result).where(scope(trials, run_id, incident_id),
                              trials.c.trial_id == trial_id))
            require(result, "UNKNOWN_TRIAL", 404)
            return result

    return router
