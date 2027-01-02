"""Use only on the dedicated gtcross stack. No credentials in process arguments."""
import subprocess
import uuid
from pathlib import Path

lab = Path(__file__).resolve().parent
sim = "gtcross-simulator-1"
backend = "gtcross-backend-1"


def run(container, script, *args):
    subprocess.run(["docker","exec","-i",container,"python","-Bu","-",*args],
                   input=(lab/script).read_bytes(), check=True, timeout=40)


for name in ("simulator", "normal"):
    rid = ("RAIN-" if name == "simulator" else "NORMAL-") + uuid.uuid4().hex[:10]
    if name == "simulator":
        subprocess.run(["docker","exec",sim,"python","scripts/run_rain002_publisher.py",
                        "--run-id",rid,"--sync-context"], check=True, timeout=30)
    else:
        run(sim, "cross_publish.py", rid)
    run(backend, "cross_review.py", rid, name)
    run(sim, "cross_end.py", rid)
