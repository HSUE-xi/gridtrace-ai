from datetime import datetime, timezone
from fastapi import HTTPException


def stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="microseconds")


def initial(reg, now):
    return dict(reg=reg, phase="running", last=now, seq=-1, stopped=None,
                down=False, seen={}, states={d["device_id"]: "PENDING"
                for d in reg["devices"] if d["kind"] != "switch"})


def transition(s, action, now):
    if action == "resume" and s["phase"] == "paused":
        gap = now - s["stopped"]
        s["last"] += gap
        for point in s["seen"].values():
            point["timer"] += gap
        s.update(phase="running", stopped=None)
    elif action == "pause" and s["phase"] == "running":
        s.update(phase="paused", stopped=now)
    elif action == "end" and s["phase"] != "ended":
        s.update(phase="ended", stopped=s["stopped"] or now)
    else:
        raise HTTPException(409, "invalid transition")


def tick(s, now, beat=None):
    if s["phase"] != "running":
        return []
    changes = []
    interval = s["reg"]["interval_seconds"]
    if beat and beat.sequence > s["seq"]:
        s.update(last=now, seq=beat.sequence)
        for d in beat.devices:
            if d.reporting and d.device_id in s["states"]:
                s["seen"][d.device_id] = dict(timer=now, time=stamp(now))

    down = now - s["last"] >= 3 * interval
    if down != s["down"]:
        changes.append((None, "SOURCE_DOWN" if down else "SOURCE_UP"))
        s["down"] = down
    if down:
        return changes
    for key, old in s["states"].items():
        if key not in s["seen"]:
            continue
        missed = (now - s["seen"][key]["timer"]) // interval
        status = "OFFLINE" if missed >= 3 else "DELAYED" if missed >= 2 else "ONLINE"
        if status != old:
            if status == "OFFLINE" or old == "OFFLINE":
                changes.append((key, status))
            s["states"][key] = status
    return changes
