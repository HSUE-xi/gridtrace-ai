from pathlib import Path
import os
import uvicorn

if __name__ == "__main__":
    secret = Path("/run/appkeys")
    os.environ.update(
        DATABASE_URL="postgresql+psycopg://gt_app:" + (secret / "db").read_text() + "@db/gridtrace",
        MQTT_USER="consumer", MQTT_PASSWORD=(secret / "mqtt").read_text(), MQTT_PORT="1883")
    from main import app
    from auth import accounts, create_account
    from sqlalchemy import select
    db = app.state.db
    accounts.create(db.engine, checkfirst=True)
    with db.tx() as c:
        if not c.scalar(select(accounts.c.username).limit(1)):
            for name, role in (("labadmin", "admin"), ("simulator", "simulator"), ("agent", "agent")):
                create_account(c, name, role, (Path("/run/testusers") / name).read_text())
    uvicorn.run(app, host="127.0.0.1", port=8000, access_log=False)
