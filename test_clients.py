"""Existing integration fixtures exercise the real role checks with isolated test identities."""
from functools import lru_cache
import secrets
from auth import accounts, create_account, issue


@lru_cache
def synthetic(role):
    # Generate once per test process, only the salted verifier is shared by the fixtures.
    from sqlalchemy import create_engine, select
    engine = create_engine("sqlite://")
    accounts.create(engine)
    with engine.begin() as c:
        create_account(c, role, role, secrets.token_urlsafe(30))
        return dict(c.execute(select(accounts)).mappings().one())


def service_clients(api, db):
    with db.tx() as c:
        tokens = {}
        for role in ("simulator", "agent"):
            c.execute(accounts.insert().values(**synthetic(role)))
            tokens[role] = issue(c, role, db.clock())

    def attach(request):
        role = "agent" if request.url.path.endswith("/drafts") else "simulator"
        request.headers["Authorization"] = "Bearer " + tokens[role]

    api.event_hooks["request"].append(attach)
