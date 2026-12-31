"""Export draft interfaces and deterministic examples without touching live data."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from fastapi.testclient import TestClient
from main import make_app
from storage import Store
from models import Event, Heartbeat, Registration, EVENT, HEART


def export(path, data):
    with Path(path).open("x", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        db = Store("sqlite:///" + (Path(folder) / "samples.db").as_posix(), lambda: 1799029800)
        app = make_app(db)
        with TestClient(app) as api:
            from test_clients import service_clients
            service_clients(api, db)
            base = "/api/v1/runs/RAIN-001"
            api.post(base + "/devices", content=Path("examples/register.json").read_bytes(),
                     headers={"Content-Type": "application/json"}).raise_for_status()
            db.ingest(EVENT, Path("examples/event.json").read_bytes())
            db.ingest(HEART, Path("examples/heartbeat.json").read_bytes())
            paths = ["/api/v1/events", "/api/v1/incidents", "/api/v1/runs"] + [
                base + "/" + name for name in ("devices", "locations", "device-status",
                                               "connectivity-summary", "connectivity-logs")]
            export("examples/responses.json", {p: api.get(p).raise_for_status().json() for p in paths})
            export("openapi.json", app.openapi())
            for model in (Event, Heartbeat, Registration):
                export(f"examples/{model.__name__}.schema.json", model.model_json_schema())
