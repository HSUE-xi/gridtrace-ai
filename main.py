import os
import logging
from contextlib import asynccontextmanager
from collections import Counter
from threading import Thread, Event as Stop
from typing import Literal, Annotated
from fastapi import FastAPI, APIRouter, Depends, HTTPException, Query
from pydantic import AwareDatetime
from sqlalchemy import select, func, and_
from models import Registration, ID, match_registration, simulator_topology
from storage import Store, meta, events, runs, logs, event_view
from state import stamp
from receiver import receiver
from phase3 import draft_router
from auth import authenticated, allow, auth_router
from phase4 import decision_router
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError


def paging(limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0)):
    return limit, offset


Page = Annotated[tuple, Depends(paging)]


def page(c, query, bounds, convert=lambda row: dict(row._mapping)):
    limit, offset = bounds
    total = c.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
    return dict(total=total, items=[convert(r) for r in c.execute(query.limit(limit).offset(offset))])


def slice_items(items, bounds):
    limit, offset = bounds
    return dict(total=len(items), items=items[offset:offset + limit])


def make_app(db, mqtt_enabled=False):
    topology = simulator_topology(os.getenv("GRIDTRACE_SIM_MAPPING"))
    @asynccontextmanager
    async def lifespan(app):
        meta.create_all(db.engine)
        stop = Stop()

        def worker():
            while not stop.wait(1):
                try:
                    db.sweep()
                except Exception:
                    logging.error("Status update unavailable")

        thread = Thread(target=worker, daemon=True)
        thread.start()
        app.state.client = receiver(db) if mqtt_enabled else None
        try:
            yield
        finally:
            stop.set()
            thread.join()
            if app.state.client:
                app.state.client.disconnect()
                app.state.client.loop_stop()
            db.engine.dispose()

    app = FastAPI(title="GridTrace AI", version="0.1", lifespan=lifespan)
    app.state.db = db
    app.include_router(auth_router(db))
    app.include_router(decision_router(db))
    api = APIRouter(prefix="/api/v1", dependencies=[Depends(authenticated)])

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        # Never echo password, authorization header or raw payload.
        return JSONResponse(status_code=422, content={"detail": [
            {"loc": e["loc"][:2], "type": e["type"]} for e in exc.errors()]})

    @app.exception_handler(SQLAlchemyError)
    async def unavailable(request, exc):
        return JSONResponse(status_code=503, content={"detail": "DATABASE_UNAVAILABLE"})
    base = "/runs/{run_id}"
    incident = base + "/incidents/{incident_id}"

    @app.get("/health")
    def health():
        with db.tx() as c:
            c.scalar(select(1))
        client = app.state.client
        return {"database": "ok", "mqtt": client.is_connected() if client else None}

    @api.post(base + "/devices", dependencies=[Depends(allow("simulator"))])
    def register(run_id: ID, body: Registration):
        try:
            canonical, added = match_registration(body, topology)
        except ValueError as exc:
            raise HTTPException(422, "DEVICE_MAP_MISMATCH") from exc
        result = db.register(run_id, canonical)
        if added:
            result["supplemented"] = added
        return result

    @api.get("/runs")
    def list_runs(bounds: Page):
        with db.tx() as c:
            return page(c, select(runs).order_by(runs.c.run_id), bounds,
                        lambda r: dict(run_id=r.run_id, phase=r.snapshot["phase"]))

    @api.get("/events")
    def list_events(bounds: Page, run_id: str | None = None, device_id: str | None = None,
                    incident_id: str | None = None, severity: str | None = None,
                    event_type: str | None = None, start: AwareDatetime | None = None,
                    end: AwareDatetime | None = None, order: Literal["asc", "desc"] = "desc"):
        q = select(events)
        for key in ("run_id", "device_id", "incident_id", "severity", "event_type"):
            val = locals()[key]
            if val is not None:
                q = q.where(events.c[key] == val)
        if start:
            q = q.where(events.c.occurred_at >= stamp(start.timestamp()))
        if end:
            q = q.where(events.c.occurred_at <= stamp(end.timestamp()))
        t = events.c.occurred_at
        with db.tx() as c:
            return page(c, q.order_by(t if order == "asc" else t.desc(), events.c.id),
                        bounds, event_view)

    @api.get("/events/{id}")
    def single(id: str):
        with db.tx() as c:
            row = c.execute(select(events).where(events.c.id == id)).first()
            if not row:
                raise HTTPException(404)
            return event_view(row)

    @api.get("/incidents")
    def incidents(bounds: Page, run_id: str | None = None, device_id: str | None = None):
        r, i = events.c.run_id, events.c.incident_id
        q = select(r, i, func.count().label("event_count")).where(i.is_not(None))
        if run_id:
            q = q.where(r == run_id)
        if device_id:
            q = q.where(events.c.device_id == device_id)
        with db.tx() as c:
            return page(c, q.group_by(r, i).order_by(r, i), bounds)

    @api.get(incident)
    def detail(run_id: str, incident_id: str):
        count = list_events((1, 0), run_id, incident_id=incident_id)["total"]
        if not count:
            raise HTTPException(404)
        return dict(run_id=run_id, incident_id=incident_id, event_count=count)

    @api.get(incident + "/events")
    def related(run_id: str, incident_id: str, bounds: Page):
        return list_events(bounds, run_id, incident_id=incident_id)

    @api.get(base + "/devices")
    def devices(run_id: str, bounds: Page):
        return slice_items(db.advance(run_id)["reg"]["devices"], bounds)

    @api.get(base + "/devices/{device_id}")
    def device(run_id: str, device_id: str):
        for d in db.advance(run_id)["reg"]["devices"]:
            if d["device_id"] == device_id:
                return d
        raise HTTPException(404)

    @api.get(base + "/locations")
    def locations(run_id: str, bounds: Page):
        cells = {x + y: [] for x in "ABC" for y in "123"}
        for d in db.advance(run_id)["reg"]["devices"]:
            cells[d["location"]].append(d["device_id"])
        return slice_items([dict(location=k, devices=v) for k, v in cells.items()], bounds)

    @api.get(base + "/device-status")
    def statuses(run_id: str, bounds: Page):
        with db.lock:
            s = db.advance(run_id)
            rows = []
            with db.tx() as c:
                for key, state in s["states"].items():
                    q = select(events).where(events.c.run_id == run_id, events.c.device_id == key,
                                             events.c.device_verified.is_(True))
                    latest = next((r for r in c.execute(q.order_by(events.c.occurred_at.desc(),
                                   events.c.received_at.desc())) if r.payload["measurements"]), None)
                    rows.append(dict(device_id=key, status="UNKNOWN" if s["down"] else state,
                                     last_seen_at=s["seen"].get(key, {}).get("time"),
                                     last_measurement=latest.payload["measurements"] if latest else None,
                                     measured_at=latest.occurred_at if latest else None))
            return slice_items(rows, bounds)

    @api.get(base + "/connectivity-summary")
    def summary(run_id: str):
        s = db.advance(run_id)
        return dict(phase=s["phase"], source_down=s["down"], counts=Counter(
            "UNKNOWN" if s["down"] else v for v in s["states"].values()))

    @api.get(base + "/connectivity-logs")
    def history(run_id: str, bounds: Page):
        db.advance(run_id)
        with db.tx() as c:
            return page(c, select(logs).where(logs.c.run_id == run_id).order_by(logs.c.id), bounds)

    @api.post(base + "/{action}", dependencies=[Depends(allow("simulator"))])
    def control(run_id: str, action: Literal["pause", "resume", "end"]):
        return {"phase": db.advance(run_id, action)["phase"]}

    api.include_router(draft_router(db))
    app.include_router(api)
    return app


app = make_app(Store(os.getenv("DATABASE_URL", "sqlite:///gridtrace.db")), bool(os.getenv("MQTT_PORT")))
