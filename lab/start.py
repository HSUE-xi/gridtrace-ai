from pathlib import Path
import os
import uvicorn

if __name__ == "__main__":
    secret = Path("/run/appkeys")
    os.environ.update(
        DATABASE_URL="postgresql+psycopg://gt_app:" + (secret / "db").read_text() + "@db/gridtrace",
        MQTT_USER="consumer", MQTT_PASSWORD=(secret / "mqtt").read_text(), MQTT_PORT="1883")
    uvicorn.run("main:app", host="127.0.0.1", port=8000, access_log=False)
