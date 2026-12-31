import secrets
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, func
from auth import accounts, issue, TTL
from main import make_app
from models import HEART, EVENT
from phase4 import decisions
from storage import Store
from test_clients import synthetic
from test_contract_v02 import fixture, ROOT

API = "/api/v1"
RUN = API + "/runs/RAIN-002"
POST = RUN + "/incidents/INC-02/drafts"


@pytest.fixture
def env(tmp_path):
    now = [2000]
    db = Store("sqlite:///" + (tmp_path / "accounts.db").as_posix(), lambda: now[0])
    with TestClient(make_app(db)) as api:
        headers = {}
        with db.tx() as c:
            for role in ["admin", "operator", "viewer", "agent", "simulator"]:
                c.execute(accounts.insert().values(**synthetic(role)))
                headers[role] = {"Authorization": "Bearer " + issue(c, role, db.clock())}
        yield api, headers, db, now


def prepare(env, body=None):
    api, h, db, now = env
    api.post(RUN + "/devices", json=fixture("register"), headers=h["simulator"]).raise_for_status()
    for name in ("event", "water", "heartbeat"):
        db.ingest(HEART if name == "heartbeat" else EVENT, (ROOT / (name + ".json")).read_bytes())
    api.put(RUN + "/context", json=fixture("agent-context"), headers=h["simulator"]).raise_for_status()
    result = api.post(POST, json=body or fixture("draft"), headers=h["agent"]).raise_for_status()
    return API + "/drafts/" + result.json()["draft_id"] + "/decisions"


def test_accounts(env):
    api, h, db, now = env
    path = API + "/accounts"
    secret = secrets.token_urlsafe(24)
    info = dict(username="person", password=secret)
    result = api.post(path, headers=h["admin"], json=dict(info, role="operator"))
    assert result.status_code == 201 and secret not in result.text
    assert api.post(path, headers=h["admin"], json=dict(info, role="operator")).status_code == 409
    assert api.get(path, headers=h["operator"]).status_code == 403
    assert "verifier" not in api.get(path, headers=h["admin"]).text
    assert api.patch(path + "/admin", headers=h["admin"], json={"role":"operator"}).status_code == 422

    def login():
        r = api.post(API + "/auth/login", json=info)
        r.raise_for_status()
        return {"Authorization": "Bearer " + r.json()["access_token"]}

    a, b = login(), login()
    me = API + "/auth/me"
    assert api.get(me, headers=a).json()["role"] == "operator"
    assert api.post(API + "/auth/logout", headers=a).status_code == 204
    assert api.get(me, headers=a).status_code == 401
    assert api.get(me, headers=b).is_success
    api.post(path + "/person/revoke", headers=h["admin"]).raise_for_status()
    assert api.get(me, headers=b).status_code == 401
    c = login()
    api.patch(path + "/person", headers=h["admin"], json={"role":"viewer"}).raise_for_status()
    assert api.get(me, headers=c).status_code == 401
    assert api.get(me, headers=login()).json()["role"] == "viewer"
    api.patch(path + "/person", headers=h["admin"], json={"enabled":False}).raise_for_status()
    assert api.post(API + "/auth/login", json=info).status_code == 401
    now[0] += TTL
    assert api.get(me, headers=h["admin"]).status_code == 401


def test_login_validation(env):
    api, h, db, now = env
    secret = secrets.token_urlsafe(24)
    for i in range(6):
        r = api.post(API + "/auth/login", json=dict(username="operator", password=secret))
        assert r.status_code == (429 if i == 5 else 401) and secret not in r.text
    invalid = api.post(API + "/auth/login", json={"password":secret})
    assert invalid.status_code == 422 and secret not in invalid.text
    assert api.get(API + "/events").status_code == 401
    assert api.post(POST, json=fixture("draft"), headers=h["simulator"]).status_code == 403
    assert api.post(RUN + "/end", headers=h["agent"]).status_code == 403


@pytest.mark.parametrize("role", ["agent", "simulator", "viewer", "admin", "anonymous"])
def test_roles(env, role):
    api, h, db, now = env
    path = prepare(env)
    for data in ("decision", "return"):
        r = api.post(path, json=fixture(data), headers=h.get(role, {}))
        assert r.status_code == (401 if role == "anonymous" else 403)
    assert api.get(POST, headers=h["viewer"]).json()["items"][0]["status"] == "PENDING_REVIEW"


def test_choice(env):
    api, h, db, now = env
    draft = fixture("draft")
    other = deepcopy(draft["plans"][0])
    other.update(plan_id="P3", trial_id="T3", restored_users=80)
    draft["plans"].append(other)
    path = prepare(env, draft)
    body = fixture("decision")
    for bad in [dict(body, plan_id="P2"), dict(body, plan_id="missing"),
                dict(body, plan_id="P3", reason="   "), dict(fixture("return"), reason="")]:
        assert api.post(path, headers=h["operator"], json=bad).status_code == 422
    assert api.post(path, headers=h["operator"], json=dict(body, version=2)).status_code == 409
    receipt = api.post(path, headers=h["operator"], json=dict(body, plan_id="P3")).json()
    assert receipt["status"] == "STANDBY" and receipt["plan_id"] == "P3"
    assert api.get(path[:-1], headers=h["viewer"]).status_code == 403


def test_return(env):
    api, h, db, now = env
    path = prepare(env)
    assert api.post(path, headers=h["operator"], json=fixture("return")).json()["status"] == "RETURNED"
    assert api.post(path, headers=h["operator"], json=fixture("decision")).status_code == 409
    note = api.get(path[:-1], headers=h["agent"]).json()
    assert note["reason"] == fixture("return")["reason"] and "actor" not in note
    updated = api.post(POST, headers=h["agent"], json=dict(fixture("draft"), submission_id="new"))
    assert updated.json()["version"] == 2


@pytest.mark.parametrize("change", ["offline", "paused", "newer", "context", "delay"])
def test_stale(env, change):
    api, h, db, now = env
    path = prepare(env)
    if change == "offline":
        now[0] += 15
    elif change == "delay":
        now[0] += 10
    elif change == "paused":
        api.post(RUN + "/pause", headers=h["simulator"]).raise_for_status()
    elif change == "newer":
        api.post(POST, json=dict(fixture("draft"), submission_id="next"), headers=h["agent"]).raise_for_status()
    else:
        api.put(RUN + "/context", json=dict(fixture("agent-context"), state_version=12),
                headers=h["simulator"]).raise_for_status()
    r = api.post(path, headers=h["operator"], json=fixture("decision"))
    assert r.status_code == 409 and "status" in r.json()
    with db.tx() as c:
        assert c.scalar(select(func.count()).select_from(decisions)) == 0


def test_first_wins(env):
    api, h, db, now = env
    path = prepare(env)
    def submit(i):
        return api.post(path, headers=h["operator"], json=fixture("decision" if i % 2 else "return"))
    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(submit, range(6)))
    assert sorted(r.status_code for r in results) == [201] + [409] * 5
    assert len({r.json()["status"] for r in results}) == 1
    with db.tx() as c:
        assert c.scalar(select(func.count()).select_from(decisions)) == 1
