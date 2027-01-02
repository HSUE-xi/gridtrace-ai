"""Alternate synthetic input for an independent instance of the unmodified PR #1 API."""
import json
from pathlib import Path
from uuid import uuid4
import uvicorn
from src.api import create_app

data = json.loads(Path("configs/v02_mapping.json").read_text())
data["default_context"]["water_m"] = 0.35
fixture = Path("/tmp") / f"normal-{uuid4().hex}.json"
with fixture.open("x") as f:
    json.dump(data, f)
app = create_app(v02_mapping_path=fixture, allow_http_control=False)
uvicorn.run(app, host="0.0.0.0", port=8003, access_log=False)
