"""Read an incident locally: python -m agent.query USER RAIN-002 INC-02"""
import argparse
import getpass
import json
import sys
import warnings

from .backend import BackendError, agent_session
from .main import read_page, run_path


def read_incident(get, run_id, incident_id):
    path = run_path(run_id, incident_id) + f"/incidents/{incident_id}"
    info = get(path)
    events = read_page(get, path + "/events")
    count = info.get("event_count")
    rows = events["items"]
    if (info.get("run_id") != run_id or info.get("incident_id") != incident_id
            or type(count) is not int or count < 1 or count != events["total"]
            or any(row["run_id"] != run_id or row["incident_id"] != incident_id for row in rows)
            or len({(row["source_id"], row["event_id"]) for row in rows}) != count):
        raise ValueError("事故與事件清單不一致")
    return dict(run_id=run_id, incident_id=incident_id, event_count=count, events=rows)


def main():
    parser = argparse.ArgumentParser(description="唯讀查詢本機 GridTrace 事故及事件，不提交方案")
    parser.add_argument("username")
    parser.add_argument("run_id")
    parser.add_argument("incident_id")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.exit(1, "請使用互動終端機輸入 Agent 密碼。\n")
    try:
        run_path(args.run_id, args.incident_id)
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("Agent 密碼：")
        with agent_session(args.username, password, port=args.port) as get:
            result = read_incident(get, args.run_id, args.incident_id)
    except BackendError as exc:
        parser.exit(1, f"{exc}\n")
    except (EOFError, getpass.GetPassWarning, OSError):
        parser.exit(1, "無法安全讀取密碼。\n")
    except (ValueError, KeyError, TypeError, AttributeError):
        parser.exit(1, "事故識別碼或回傳資料不符，停止查詢。\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
