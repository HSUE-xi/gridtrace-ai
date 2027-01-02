import os
import sys
import httpx

with httpx.Client(base_url="http://backend:8000/api/v1/", trust_env=False) as api:
    r = api.post("auth/login", json={"username":"simulator","password":os.environ["GRIDTRACE_SIM_PASSWORD"]})
    headers = {"Authorization": "Bearer " + r.raise_for_status().json()["access_token"]}
    try:
        api.post("runs/" + sys.argv[1] + "/end", headers=headers).raise_for_status()
    finally:
        api.post("auth/logout", headers=headers).raise_for_status()
