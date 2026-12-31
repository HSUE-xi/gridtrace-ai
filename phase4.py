"""Human decisions only. No command publishing or execution."""
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import Field
from sqlalchemy import (Table, Column, String, Integer, ForeignKey, select, func,
                        insert, update)
from sqlalchemy.exc import IntegrityError

from auth import allow, resolve
from models import Base, ID
from phase3 import scope
from state import stamp
from storage import drafts, meta, snapshot, trials


decisions = Table("decisions", meta,
                  Column("decision_id", String, primary_key=True),
                  Column("draft_id", String, ForeignKey("agent_drafts.draft_id"), unique=True, nullable=False),
                  Column("version", Integer, nullable=False),
                  Column("decision", String, nullable=False),
                  Column("plan_id", String), Column("reason", String),
                  Column("actor", String, ForeignKey("accounts.username"), nullable=False),
                  Column("decided_at", String, nullable=False), Column("status", String, nullable=False))


class Choice(Base):
    version: int = Field(ge=1)
    decision: Literal["APPROVE", "RETURN"]
    plan_id: ID | None = None
    reason: str | None = Field(default=None, max_length=1000)


class Receipt(Choice):
    decision_id: ID
    draft_id: ID
    status: Literal["STANDBY", "RETURNED"]


def conflict(row, code):
    return JSONResponse(status_code=409, content=dict(
        code=code, message="草稿已變更或目前無法審核，請重新載入。",
        draft_id=row.draft_id, version=row.version, status=row.status))


def check_choice(c, row, choice, state):
    if choice.decision == "RETURN":
        if choice.plan_id is not None or not choice.reason:
            raise HTTPException(422, "RETURN_REQUIRES_REASON_ONLY")
        return "RETURNED"
    payload = row.payload
    plan = next((p for p in payload["plans"] if p["plan_id"] == choice.plan_id), None)
    if not plan or not plan["passed"] or not plan["check"] or not plan["steps"]:
        raise HTTPException(422, "PLAN_NOT_ELIGIBLE")
    if choice.plan_id != payload["recommended_id"] and not choice.reason:
        raise HTTPException(422, "ALTERNATIVE_REQUIRES_REASON")
    result = c.scalar(select(trials.c.result).where(scope(trials, row.run_id, row.incident_id),
                      trials.c.trial_id == plan["trial_id"]))
    ctx = state.get("context")
    if (not result or result["plan"] != plan or not ctx
            or result["state_version"] != payload["state_version"]
            or ctx["state_version"] != payload["state_version"]
            or state["down"] or any(state["states"].get(k) != "ONLINE" for k in row.dependencies)):
        return None
    switches = ctx["switches"].copy()
    for step in plan["steps"]:
        key = step["device_id"]
        if key not in switches or key in ctx["blocked_devices"] or switches[key] == step["target"]:
            return None
        switches[key] = step["target"]
    return "STANDBY"


def decision_router(db):
    router = APIRouter(prefix="/api/v1", tags=["Decisions"])

    @router.post("/drafts/{draft_id}/decisions", status_code=201, response_model=Receipt)
    def decide(draft_id: ID, body: Choice, request: Request, actor=Depends(allow("operator"))):
        body.reason = (body.reason or "").strip() or None
        query = select(drafts).where(drafts.c.draft_id == draft_id)
        with db.lock:
            with db.tx() as c:
                current = c.execute(query).first()
                if not current:
                    raise HTTPException(404, "UNKNOWN_DRAFT")
            db.advance(current.run_id)
            try:
                with db.tx() as c:
                    person = resolve(c, request.state.session_key, db.clock())
                    if person.role != "operator":
                        raise HTTPException(403, "FORBIDDEN")
                    row = c.execute(query.with_for_update()).one()
                    latest = c.scalar(select(func.max(drafts.c.version)).where(
                        scope(drafts, row.run_id, row.incident_id)))
                    if row.status in ("STANDBY", "RETURNED"):
                        return conflict(row, "ALREADY_DECIDED")
                    if row.version != body.version or row.version != latest or row.status != "PENDING_REVIEW":
                        return conflict(row, "STALE_DRAFT")
                    state = snapshot(c, row.run_id)
                    if state["phase"] != "running":
                        return conflict(row, "INACTIVE_RUN")
                    status = check_choice(c, row, body, state)
                    if not status:
                        return conflict(row, "STALE_DRAFT")
                    changed = c.execute(update(drafts).where(drafts.c.draft_id == draft_id,
                                        drafts.c.status == "PENDING_REVIEW").values(status=status))
                    if changed.rowcount != 1:
                        return conflict(c.execute(query).one(), "STALE_DRAFT")
                    receipt = dict(body.model_dump(), decision_id=str(uuid4()), draft_id=draft_id,
                                   status=status)
                    c.execute(insert(decisions).values(**receipt, actor=person.username,
                                                       decided_at=stamp(db.clock())))
                    return receipt
            except IntegrityError:
                with db.tx() as c:
                    if c.scalar(select(decisions.c.decision_id).where(decisions.c.draft_id == draft_id)):
                        return conflict(c.execute(query).one(), "ALREADY_DECIDED")
                raise

    @router.get("/drafts/{draft_id}/decision")
    def read_decision(draft_id: ID, actor=Depends(allow("operator", "admin", "agent"))):
        with db.tx() as c:
            q = select(decisions).where(decisions.c.draft_id == draft_id)
            row = c.execute(q).mappings().first()
            if not row:
                raise HTTPException(404, "NO_DECISION")
            result = dict(row)
            if actor.role == "agent":
                result.pop("actor")
            return result

    return router
