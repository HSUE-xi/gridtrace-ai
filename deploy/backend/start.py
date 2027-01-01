"""開發環境啟動程式：帳號表是空的才建立五個開發帳號，再以單一 worker 啟動後端。"""
import os

import uvicorn
from sqlalchemy import select

from auth import accounts, create_account
from main import app

ROLES = ("admin", "operator", "viewer", "agent", "simulator")

if __name__ == "__main__":
    db = app.state.db
    accounts.create(db.engine, checkfirst=True)
    # 同一筆交易：任何一個密碼不合格，就一個帳號都不建立。
    with db.tx() as c:
        if not c.scalar(select(accounts.c.username).limit(1)):
            for role in ROLES:
                create_account(c, role, role, os.environ[f"LOGIN_{role.upper()}_PASSWORD"])
    uvicorn.run(app, host="0.0.0.0", port=8000)
