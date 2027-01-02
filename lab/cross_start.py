"""First launch only. Use new test resources, never load the team's .env."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import json

lab = Path(__file__).resolve().parent
src = Path(sys.argv[1]).resolve(strict=True)
if not (src / "compose.yaml").is_file() or (src / ".env").exists():
    raise SystemExit("Expected isolated platform source without .env")
project = "gtcross"
env = dict(os.environ, GT_LAB=lab.as_posix(), COMPOSE_DISABLE_ENV_FILE="1")
for name in ("POSTGRES_PASSWORD APP_DB_PASSWORD MQTT_BACKEND_PASSWORD MQTT_SIMULATOR_PASSWORD "
             "LOGIN_ADMIN_PASSWORD LOGIN_OPERATOR_PASSWORD LOGIN_VIEWER_PASSWORD LOGIN_AGENT_PASSWORD "
             "LOGIN_SIMULATOR_PASSWORD SIMULATOR_CONTROL_TOKEN").split():
    env[name] = secrets.token_hex(32)


def capture(*args):
    return subprocess.check_output(["docker", *args], env=env, timeout=25)


if capture("context","show").strip() != b"desktop-linux":
    raise SystemExit("Expected Docker Desktop Linux")
for args in (["ps", "-aq"], ["volume","ls","-q"], ["network","ls","-q"]):
    if capture(*args, "--filter", "name=" + project).strip():
        raise SystemExit("Test name already in use. Existing resources left intact.")
compose = ["compose", "-p", project, "-f", str(src/"compose.yaml"), "-f", str(lab/"cross.yaml")]
cfg = json.loads(capture(*compose, "config", "--format", "json"))
if (not all(n.get("internal") for n in cfg["networks"].values())
        or any(s.get("ports") or s.get("privileged") for s in cfg["services"].values())
        or any(not v["name"].startswith("gtcross_") for v in cfg["volumes"].values())):
    raise SystemExit("Unexpected isolation settings")
subprocess.run(["docker", *compose, "up", "--no-build", "--pull", "never", "-d",
                "--wait", "--wait-timeout", "100"], env=env, check=True, timeout=140)
