"""Clients for the isolated synthetic lab. No fixed credentials."""
from pathlib import Path


def lab_login(api, name):
    r = api.post("auth/login", json={"username": name,
                 "password": (Path("/run/testusers") / name).read_text()})
    r.raise_for_status()
    return {"Authorization": "Bearer " + r.json()["access_token"]}


def services(api):
    sim = lab_login(api, "simulator")
    agent = lab_login(api, "agent")

    def attach(request):
        if request.url.host != "127.0.0.1":
            raise ValueError("lab requests must stay on loopback")
        request.headers.update(agent if request.url.path.endswith("/drafts") else sim)

    api.event_hooks["request"].append(attach)
