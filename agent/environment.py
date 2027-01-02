"""Offline checks for the synthetic v0.2 snapshot and complete backend pages."""
import re
from datetime import datetime
from math import isfinite

# Demo freshness policy, independent of the server's connectivity state.
MAX_AGE_SECONDS = 15
POINTS = {"MT-01": "voltage_v", "WL-01": "water_m"}


def _number(value, label):
    if type(value) not in (int, float) or not isfinite(value) or value < 0:
        raise ValueError(f"{label}數值無效")
    return value


def _time(value, now=None):
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("查證時間格式無效") from exc
    if stamp.tzinfo is None:
        raise ValueError("時間必須含時區")
    if now is not None and not 0 <= (now - stamp).total_seconds() <= MAX_AGE_SECONDS:
        raise ValueError("快照或量測時間已過期或位於未來")
    return stamp


def _page(page):
    items = page["items"]
    if type(page["total"]) is not int or not isinstance(items, list) or len(items) != page["total"]:
        raise ValueError("查詢資料不完整，須先取得所有分頁")
    return items


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value):
        raise ValueError("事件或設備識別碼無效")
    return value


def _incident(ctx, events, observed):
    if not isinstance(events, list) or not events:
        raise ValueError("缺少事故事件")
    scope = (_id(ctx["run_id"]), _id(ctx["incident_id"]))
    seen, latest = set(), {}
    start = observed
    undervoltage = False
    for event in events:
        if (event["run_id"], event["incident_id"]) != scope or event["device_verified"] is not True:
            raise ValueError("事故不符或設備未驗證")
        key = (_id(event["source_id"]), _id(event["event_id"]))
        if key in seen:
            raise ValueError("同一來源的事件證據重複")
        seen.add(key)
        when = _time(event["occurred_at"])
        if when > observed:
            raise ValueError("快照早於事故事件")
        start = min(start, when)
        device = _id(event["device_id"])
        kind = _id(event["event_type"])
        readings = event["measurements"]
        for name, value in readings.items():
            _number(value, name)
        if device in POINTS:
            value = readings[POINTS[device]]
            if device == "MT-01" and kind == "UNDERVOLTAGE":
                undervoltage = True
            if device in latest and latest[device][0] == when and latest[device][1] != value:
                raise ValueError("同時量測值衝突")
            if device not in latest or when > latest[device][0]:
                latest[device] = (when, value)
    if not undervoltage or ctx["water_device_id"] != "WL-01" or "WL-01" not in latest:
        raise ValueError("缺少低電壓或水位事件")
    if latest["WL-01"][1] != ctx["water_m"]:
        raise ValueError("最新水位事件與快照不符")
    return start, latest


def _check_status(statuses, latest, now):
    seen = set()
    for row in _page(statuses):
        device = _id(row["device_id"])
        if device in seen:
            raise ValueError("設備狀態重複")
        seen.add(device)
        if device not in POINTS:
            continue
        if row["status"] != "ONLINE":
            raise ValueError(f"{device} 未在線")
        _time(row["last_seen_at"], now)
        measured = _time(row["measured_at"], now)
        reading = _number(row["last_measurement"][POINTS[device]], device)
        if (measured, reading) != latest[device]:
            raise ValueError(f"{device} 最新量測與事故證據不符")
    if not seen.issuperset(POINTS):
        raise ValueError("缺少關鍵量測點狀態")


def _history(ctx, history, start):
    records = {}
    for row in _page(history):
        if (row["run_id"] != ctx["run_id"] or row["incident_id"] == ctx["incident_id"]
                or row["device_id"] != "MT-01" or row["device_verified"] is not True):
            continue
        when = _time(row["occurred_at"])
        if when >= start:
            continue
        key = (_id(row["source_id"]), _id(row["event_id"]))
        record = dict(source_id=key[0], event_id=key[1], event_type=_id(row["event_type"]),
                      occurred_at=row["occurred_at"])
        if key in records and records[key] != record:
            raise ValueError("歷史事件識別碼衝突")
        records[key] = record
    return sorted(records.values(), key=lambda r: _time(r["occurred_at"]), reverse=True)


def inspect_environment(ctx, events, history, statuses, *, now, required_kw):
    """Check current evidence, keeping prior meter events out of the draft."""
    try:
        current = _time(now)
        observed = _time(ctx["observed_at"], current)
        rain = _number(ctx["rain_mm_h"], "雨量")
        water = _number(ctx["water_m"], "水位")
        spare = _number(ctx["spare_capacity_kw"], "供電餘裕")
        if not 0 < _number(required_kw, "轉供需求") <= spare:
            raise ValueError("轉供需求無效或供電餘裕不足")
        start, latest = _incident(ctx, events, observed)
        _check_status(statuses, latest, current)
        past = _history(ctx, history, start)
    except (KeyError, TypeError, AttributeError, OverflowError) as exc:
        raise ValueError("環境查證欄位缺漏或格式錯誤") from exc
    return dict(observed_at=ctx["observed_at"], rain_mm_h=rain, water_m=water,
                spare_capacity_kw=spare, required_kw=required_kw,
                history_scope="同批次 MT-01 量測點的事故前事件，僅供參考，未涵蓋整條線路",
                history_count=len(past), history_items=past)
