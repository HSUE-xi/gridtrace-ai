"""Server-side sessions. Only a digest of the opaque bearer is stored."""
import hashlib
import secrets
import threading
from collections import deque
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import Field, SecretStr
from sqlalchemy import (Table, Column, String, Boolean, Float, ForeignKey, select,
                        insert, update, delete, func)

from models import Base, ID
from storage import meta

Role = Literal["viewer", "operator", "admin", "agent", "simulator"]
accounts = Table("accounts", meta, Column("username", String, primary_key=True),
                 Column("role", String, nullable=False), Column("enabled", Boolean, nullable=False),
                 Column("salt", String, nullable=False), Column("verifier", String, nullable=False))
sessions = Table("sessions", meta, Column("digest", String, primary_key=True),
                 Column("username", String, ForeignKey("accounts.username"), index=True, nullable=False),
                 Column("expires", Float, nullable=False))
bearer = HTTPBearer(auto_error=False)
TTL = 3600
HASH_LIMIT = threading.BoundedSemaphore(2)


class Login(Base):
    username: ID
    password: SecretStr = Field(min_length=1, max_length=256)


class CreateAccount(Login):
    role: Role


class AccountChange(Base):
    enabled: bool | None = None
    role: Role | None = None


def derive(password, salt):
    with HASH_LIMIT:
        return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=32768,
                              r=8, p=3, maxmem=64 * 1024**2).hex()


def create_account(c, username, role, password):
    if not 15 <= len(password) <= 256:
        raise HTTPException(422, "PASSWORD_LENGTH")
    if c.scalar(select(accounts.c.username).where(accounts.c.username == username)):
        raise HTTPException(409, "ACCOUNT_EXISTS")
    salt = secrets.token_hex(16)
    c.execute(insert(accounts).values(username=username, role=role, enabled=True, salt=salt,
                                      verifier=derive(password, salt)))
    return dict(username=username, role=role, enabled=True)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def issue(c, username, now):
    token = secrets.token_urlsafe(32)
    c.execute(delete(sessions).where(sessions.c.expires <= now))
    c.execute(insert(sessions).values(username=username, digest=digest(token), expires=now + TTL))
    return token


def resolve(c, key, now):
    row = c.execute(select(accounts.c.username, accounts.c.role, sessions.c.expires)
                    .select_from(sessions.join(accounts))
                    .where(sessions.c.digest == key, sessions.c.expires > now,
                           accounts.c.enabled.is_(True))).first()
    if not row:
        raise HTTPException(401, "LOGIN_REQUIRED", headers={"WWW-Authenticate": "Bearer"})
    return row


def authenticated(request: Request, credentials: HTTPAuthorizationCredentials = Depends(bearer)):
    db = request.app.state.db
    key = digest(credentials.credentials if credentials else "")
    with db.tx() as c:
        actor = resolve(c, key, db.clock())
    request.state.session_key = key
    return actor


def allow(*roles):
    def check(actor=Depends(authenticated)):
        if actor.role not in roles:
            raise HTTPException(403, "FORBIDDEN")
        return actor
    return check


def auth_router(db):
    router = APIRouter(prefix="/api/v1", tags=["Accounts"])
    attempts = {}
    admin = allow("admin")

    @router.post("/auth/login")
    def login(body: Login, response: Response):
        now = db.clock()
        with db.tx() as c:
            recent = attempts.get(body.username, deque())
            while recent and now - recent[0] >= 60:
                recent.popleft()
            if len(recent) >= 5:
                raise HTTPException(429, "LOGIN_THROTTLED")
            if len(attempts) >= 1024 and body.username not in attempts:
                attempts.pop(next(iter(attempts)))
            attempts[body.username] = recent
            recent.append(now)
            row = c.execute(select(accounts).where(accounts.c.username == body.username)).first()
        candidate = derive(body.password.get_secret_value(), row.salt if row else "00" * 16)
        if not row or not secrets.compare_digest(candidate, row.verifier) or not row.enabled:
            raise HTTPException(401, "INVALID_LOGIN")
        with db.tx() as c:
            role = c.scalar(select(accounts.c.role).where(accounts.c.username == body.username,
                            accounts.c.enabled.is_(True), accounts.c.verifier == row.verifier))
            if not role or role != row.role:
                raise HTTPException(401, "INVALID_LOGIN")
            attempts.pop(body.username, None)
            token = issue(c, row.username, db.clock())
        response.headers["Cache-Control"] = "no-store"
        return dict(access_token=token, token_type="bearer", expires_in=TTL, role=role)

    @router.get("/auth/me")
    def identity(actor=Depends(authenticated)):
        return dict(username=actor.username, role=actor.role, expires_at=actor.expires)

    @router.post("/auth/logout", status_code=204)
    def logout(request: Request, actor=Depends(authenticated)):
        with db.tx() as c:
            c.execute(delete(sessions).where(sessions.c.digest == request.state.session_key))

    @router.get("/accounts")
    def listing(actor=Depends(admin)):
        with db.tx() as c:
            return [dict(r) for r in c.execute(select(accounts.c.username, accounts.c.role,
                    accounts.c.enabled).order_by(accounts.c.username)).mappings()]

    @router.post("/accounts", status_code=201)
    def add(body: CreateAccount, actor=Depends(admin)):
        with db.tx() as c:
            return create_account(c, body.username, body.role, body.password.get_secret_value())

    @router.patch("/accounts/{username}")
    def change(username: ID, body: AccountChange, actor=Depends(admin)):
        values = body.model_dump(exclude_none=True)
        if actor.username == username or not values:
            raise HTTPException(422, "INVALID_ACCOUNT_CHANGE")
        with db.tx() as c:
            if not c.execute(update(accounts).where(accounts.c.username == username).values(**values)).rowcount:
                raise HTTPException(404, "UNKNOWN_ACCOUNT")
            c.execute(delete(sessions).where(sessions.c.username == username))
        return dict(username=username, sessions_revoked=True)

    @router.post("/accounts/{username}/revoke", status_code=204)
    def revoke(username: ID, actor=Depends(admin)):
        with db.tx() as c:
            if not c.scalar(select(accounts.c.username).where(accounts.c.username == username)):
                raise HTTPException(404, "UNKNOWN_ACCOUNT")
            c.execute(delete(sessions).where(sessions.c.username == username))

    return router


if __name__ == "__main__":
    # Only the first account can be bootstrapped locally.
    import getpass
    import os
    import sys
    from storage import Store
    if not sys.stdin.isatty():
        raise SystemExit("An interactive terminal is required.")
    db = Store(os.getenv("DATABASE_URL", "sqlite:///gridtrace.db"))
    meta.create_all(db.engine)
    with db.tx() as c:
        if c.scalar(select(func.count()).select_from(accounts)):
            raise SystemExit("Already initialized.")
        create_account(c, "admin", "admin", getpass.getpass("Initial admin password (15-256 chars): "))
