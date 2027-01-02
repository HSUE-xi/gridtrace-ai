"""Backend regression tests for the two PR #1 registration formats."""
import json
import pytest
from fastapi.testclient import TestClient
from main import make_app
from storage import Store
from test_clients import service_clients
from test_contract_v02 import fixture

RUN = "/api/v1/runs/RAIN-002"


@pytest.fixture
def grid(tmp_path):
    reg = fixture("register")
    ctx = fixture("agent-context")
    ctx["switches"].update({"SW-04": "CLOSED", "SW-03": "CLOSED"})
    extra = dict(device_id="SW-04", location="A2", kind="switch")
    topology = {d["device_id"]: {"location": d["location"], "kind": d["kind"]}
                for d in reg["devices"] + [extra]}
    path = tmp_path / "mapping.json"
    path.write_text(json.dumps(dict(schema_version="1.0", is_simulated=True,
                    site_id="SITE_SIX_SECTION_11KV", device_to_asset=topology)), encoding="utf8")
    return path, reg, ctx, extra


def launch(tmp_path):
    db = Store("sqlite:///" + (tmp_path / "cross.db").as_posix())
    return db, TestClient(make_app(db))


def test_unconfigured_strict(tmp_path, monkeypatch, grid):
    monkeypatch.delenv("GRIDTRACE_SIM_MAPPING", raising=False)
    path, reg, ctx, extra = grid
    db, client = launch(tmp_path)
    with client as api:
        service_clients(api, db)
        api.post(RUN + "/devices", json=reg).raise_for_status()
        response = api.put(RUN + "/context", json=ctx)
        assert response.status_code == 422 and response.json()["detail"] == "UNKNOWN_DEVICE"


def test_mapped_registration(tmp_path, monkeypatch, grid):
    path, reg, ctx, extra = grid
    monkeypatch.setenv("GRIDTRACE_SIM_MAPPING", str(path))
    db, client = launch(tmp_path)
    with client as api:
        service_clients(api, db)
        r = api.post(RUN + "/devices", json=reg).raise_for_status()
        assert r.json()["supplemented"] == ["SW-04"]
        assert api.get(RUN + "/devices/SW-04").json() == extra
        assert api.get(RUN + "/devices").json()["total"] == 6
        api.put(RUN + "/context", json=ctx).raise_for_status()
        reg["devices"].append(extra)
        api.post(RUN + "/devices", json=reg).raise_for_status()
        ctx["switches"]["SW-05"] = "OPEN"
        assert api.put(RUN + "/context", json=ctx).status_code == 422


@pytest.mark.parametrize("invalid", ["location", "missing", "unknown", "kind", "source"])
def test_mismatch(tmp_path, monkeypatch, grid, invalid):
    path, reg, ctx, extra = grid
    monkeypatch.setenv("GRIDTRACE_SIM_MAPPING", str(path))
    if invalid == "missing":
        reg["devices"].pop()
    elif invalid == "unknown":
        reg["devices"].append(dict(extra, device_id="SW-99"))
    elif invalid == "source":
        reg["source_id"] = "unrelated"
    else:
        reg["devices"][0][invalid] = "C3" if invalid == "location" else "meter"
    db, client = launch(tmp_path)
    with client as api:
        service_clients(api, db)
        assert api.post(RUN + "/devices", json=reg).status_code == 422
        assert api.get("/api/v1/runs").json()["total"] == 0
