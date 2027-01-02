"""GridTrace AI 模擬器 MQTT 3.1.1 QoS 1 發送端與 Phase 4 認證 HTTP 用戶端。

設計原則：
1. 零新增第三方依賴：內建純 Python 標準庫實作之 MQTT 3.1.1 QoS 1 輕量發送器（支援帳密認證、
   等待 PUBACK 確認與乾淨 DISCONNECT），亦可注入自訂 publisher 供測試或 paho-mqtt 擴充。
2. 嚴格遵守 PHASE4.md 憑證安全：
   - 帳密一律由呼叫端或環境變數傳入，絕不寫死。
   - 絕不記錄（log）密碼、登入完整回應或 Authorization Header。
   - access_token 僅存於記憶體，`close()` / `logout()` 或 context manager 離開時主動撤銷並清除。
3. 所有預設參數（topic、interval、timeout）均對齊 CONTRACT.md v0.2。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import socket
import struct
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

import httpx

DEFAULT_TOPIC_EVENTS = "gridtrace/v1/simulator/events"
DEFAULT_TOPIC_HEARTBEAT = "gridtrace/v1/simulator/heartbeat"
DEFAULT_HTTP_TIMEOUT_S = 5.0
MAX_MQTT_TOPIC_BYTES = 65535
MAX_MQTT_PAYLOAD_BYTES = 262144


def _utc_now_rfc3339() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _encode_utf8(value: str) -> bytes:
    raw = value.encode("utf-8")
    if len(raw) > 65535:
        raise ValueError(f"MQTT UTF-8 字串長度超出上限（{len(raw)} > 65535 bytes）。")
    return struct.pack("!H", len(raw)) + raw


def _encode_remaining_length(length: int) -> bytes:
    if length < 0 or length > 268435455:
        raise ValueError("MQTT Remaining Length 超出協定範圍。")
    out = bytearray()
    while True:
        encoded = length % 128
        length //= 128
        if length > 0:
            encoded |= 0x80
        out.append(encoded)
        if length == 0:
            break
    return bytes(out)


def _validate_mqtt_topic(topic: str) -> bytes:
    if not isinstance(topic, str) or not topic:
        raise ValueError("MQTT topic 不可為空字串。")
    if any(ch in topic for ch in ("+", "#", "\x00")):
        raise ValueError("MQTT 發布 topic 不可包含萬用字元（+ / #）或 NUL。")
    raw = topic.encode("utf-8")
    if len(raw) > MAX_MQTT_TOPIC_BYTES:
        raise ValueError(f"MQTT topic 長度超出上限（{len(raw)} > {MAX_MQTT_TOPIC_BYTES} bytes）。")
    return raw


def _remaining_timeout(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("MQTT 連線或確認逾時。")
    return remaining


def _read_exact(sock: socket.socket, n: int, deadline: float | None = None) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        if deadline is not None:
            sock.settimeout(_remaining_timeout(deadline))
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("MQTT Broker 提前關閉連線。")
        buf.extend(chunk)
    return bytes(buf)


def _read_remaining_length(sock: socket.socket, deadline: float | None = None) -> int:
    multiplier = 1
    value = 0
    for _ in range(4):
        encoded = _read_exact(sock, 1, deadline=deadline)[0]
        value += (encoded & 127) * multiplier
        if (encoded & 128) == 0:
            return value
        multiplier *= 128
    raise ValueError("無效的 MQTT Remaining Length。")


class MqttPublisherProtocol(Protocol):
    """MQTT 發送端最小介面契約（相容內建發送器與外部 mock / paho-mqtt 包裝）。"""

    def publish_json(self, topic: str, payload: dict[str, Any], qos: int = 1) -> None: ...


class MqttQoS1Publisher:
    """純 Python 標準庫 MQTT 3.1.1 QoS 1 輕量發送器（等待 Broker 回傳 PUBACK）。"""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 1883,
        *,
        client_id: str | None = None,
        username: str | None = None,
        password: str | None = None,
        timeout_s: float = 5.0,
        keepalive_s: int = 30,
    ) -> None:
        if password is not None and username is None:
            raise ValueError("設定 MQTT password 時必須同時提供 username。")
        self.host = host
        self.port = int(port)
        self.client_id = (
            client_id if client_id is not None else f"gridtrace-sim-{secrets.token_hex(4)}"
        )
        self._username = username
        self._password = password
        self.timeout_s = float(timeout_s)
        self.keepalive_s = int(keepalive_s)
        self._packet_id = 0
        self._packet_id_lock = threading.Lock()

    def _next_packet_id(self) -> int:
        with self._packet_id_lock:
            self._packet_id = (self._packet_id % 65535) + 1
            return self._packet_id

    def _build_connect_packet(self) -> bytes:
        flags = 0x02  # Clean Session
        payload = _encode_utf8(self.client_id)
        if self._username is not None:
            flags |= 0x80
            payload += _encode_utf8(self._username)
            if self._password is not None:
                flags |= 0x40
                payload += _encode_utf8(self._password)
        var_header = _encode_utf8("MQTT") + bytes([4, flags]) + struct.pack("!H", self.keepalive_s)
        body = var_header + payload
        return bytes([0x10]) + _encode_remaining_length(len(body)) + body

    def _build_publish_packet(self, topic: str, data: bytes, packet_id: int, qos: int) -> bytes:
        if qos not in (0, 1):
            raise ValueError("僅支援 QoS 0 或 QoS 1。")
        fixed_header_type = 0x30 | (qos << 1)
        var_header = _encode_utf8(topic)
        if qos == 1:
            var_header += struct.pack("!H", packet_id)
        body = var_header + data
        return bytes([fixed_header_type]) + _encode_remaining_length(len(body)) + body

    def publish_json(self, topic: str, payload: dict[str, Any], qos: int = 1) -> None:
        """連線至 MQTT Broker，以指定 QoS 發佈 JSON 訊息並於 QoS 1 時確認 PUBACK。"""
        _validate_mqtt_topic(topic)
        data = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        if len(data) > MAX_MQTT_PAYLOAD_BYTES:
            raise ValueError(
                f"MQTT JSON payload 超過契約上限（{len(data)} > {MAX_MQTT_PAYLOAD_BYTES} bytes）。"
            )
        packet_id = self._next_packet_id()
        deadline = time.monotonic() + self.timeout_s

        with socket.create_connection(
            (self.host, self.port), timeout=_remaining_timeout(deadline)
        ) as sock:
            sock.settimeout(_remaining_timeout(deadline))
            sock.sendall(self._build_connect_packet())

            # 嚴格驗證 CONNACK (0x20, Remaining Length == 2, ack_flags, return_code)
            header = _read_exact(sock, 1, deadline=deadline)[0]
            rem_len = _read_remaining_length(sock, deadline=deadline)
            if header != 0x20 or rem_len != 2:
                raise ConnectionError(
                    f"收到無效的 MQTT CONNACK 標頭或長度（header=0x{header:02x}, len={rem_len}）。"
                )
            connack = _read_exact(sock, 2, deadline=deadline)
            if connack[0] not in (0, 1):
                raise ConnectionError(f"收到無效的 MQTT CONNACK flags（0x{connack[0]:02x}）。")
            if connack[1] != 0:
                raise PermissionError(f"MQTT Broker 拒絕連線（return code={connack[1]}）。")

            sock.settimeout(_remaining_timeout(deadline))
            sock.sendall(self._build_publish_packet(topic, data, packet_id, qos))

            if qos == 1:
                pub_header = _read_exact(sock, 1, deadline=deadline)[0]
                pub_rem = _read_remaining_length(sock, deadline=deadline)
                if pub_header != 0x40 or pub_rem != 2:
                    raise ConnectionError(
                        f"收到無效的 MQTT PUBACK 標頭或長度（header=0x{pub_header:02x}, len={pub_rem}）。"
                    )
                puback = _read_exact(sock, 2, deadline=deadline)
                ack_id = struct.unpack("!H", puback)[0]
                if ack_id != packet_id:
                    raise ConnectionError(
                        f"MQTT PUBACK packet_id 不符（預期 {packet_id}，實得 {ack_id}）。"
                    )

            # 乾淨斷線 DISCONNECT (0xE0, 0x00)
            sock.settimeout(_remaining_timeout(deadline))
            sock.sendall(b"\xE0\x00")


class BackendAuthClient:
    """GridTrace AI 後端 Phase 4 認證 HTTP 用戶端（預設單次逾時 5 秒）。"""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        *,
        timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        normalized = base_url.rstrip("/")
        if normalized.endswith("/api/v1"):
            normalized = normalized[: -len("/api/v1")]
        self._base_url = normalized
        self._client = httpx.Client(
            base_url=f"{self._base_url}/api/v1",
            timeout=timeout_s,
            transport=transport,
            trust_env=False,
        )
        self._access_token: str | None = None

    @property
    def is_authenticated(self) -> bool:
        return self._access_token is not None

    def _auth_headers(self) -> dict[str, str]:
        if not self._access_token:
            raise RuntimeError("尚未登入，請先呼叫 login() 取得工作階段 token。")
        return {"Authorization": f"Bearer {self._access_token}"}

    def login(self, username: str, password: str) -> dict[str, Any]:
        """呼叫 POST /api/v1/auth/login，僅於記憶體暫存 access_token（不回傳／不記錄密碼）。"""
        resp = self._client.post(
            "/auth/login",
            json={"username": username, "password": password},
        )
        if resp.status_code in (404, 405):
            raise httpx.HTTPStatusError(
                f"後端不支援 Phase 4 認證端點 /api/v1/auth/login（HTTP {resp.status_code}），"
                "請確認後端版本是否已合併 Phase 4。",
                request=resp.request,
                response=resp,
            )
        if resp.status_code != 200:
            raise httpx.HTTPStatusError(
                f"後端登入失敗（HTTP {resp.status_code}）。",
                request=resp.request,
                response=resp,
            )
        data = resp.json()
        token = data.get("access_token")
        if not isinstance(token, str) or not token:
            raise ValueError("登入回應缺少有效的 access_token。")
        self._access_token = token
        return {
            "token_type": data.get("token_type", "bearer"),
            "role": data.get("role"),
            "expires_in": data.get("expires_in"),
        }

    def logout(self) -> bool:
        """呼叫 POST /api/v1/auth/logout 撤銷工作階段並立即清除記憶體 token。

        回傳 True 表示後端確認撤銷（HTTP 2xx）；False 表示撤銷請求失敗（本地 token 已清除）。
        """
        token = self._access_token
        self._access_token = None
        if not token:
            return True
        try:
            resp = self._client.post(
                "/auth/logout",
                headers={"Authorization": f"Bearer {token}"},
            )
            return 200 <= resp.status_code < 300
        except httpx.HTTPError:
            # 清除本機 token 為最高優先，登出網路錯誤不覆蓋呼叫端原例外
            return False

    def register_devices(self, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        resp = self._client.post(
            f"/runs/{run_id}/devices",
            headers=self._auth_headers(),
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()

    def sync_context(self, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        resp = self._client.put(
            f"/runs/{run_id}/context",
            headers=self._auth_headers(),
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()

    def get_incidents(self, run_id: str) -> Any:
        resp = self._client.get(
            "/incidents",
            headers=self._auth_headers(),
            params={"run_id": run_id},
        )
        resp.raise_for_status()
        return resp.json()

    def get_connectivity_summary(self, run_id: str) -> Any:
        resp = self._client.get(
            f"/runs/{run_id}/connectivity-summary",
            headers=self._auth_headers(),
        )
        resp.raise_for_status()
        return resp.json()

    def close(self) -> None:
        self.logout()
        self._client.close()

    def __enter__(self) -> BackendAuthClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def derive_rain_event_ids(run_id: str) -> tuple[str, str]:
    """由 run_id 衍生穩定、大小寫敏感、合法 SafeId（<= 80 字元）且跨批次不撞鍵的兩筆事件 ID。"""
    if run_id == "RAIN-002":
        return "EV-201", "EV-202"
    safe_prefix = (
        "".join(ch for ch in run_id if ch.isascii() and (ch.isalnum() or ch == "-"))[:24]
        or "RUN"
    )
    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:10]
    return f"EV-{safe_prefix}-{digest}-01", f"EV-{safe_prefix}-{digest}-02"


def build_rain002_bundle(
    *,
    run_id: str = "RAIN-002",
    source_id: str = "sim-01",
    incident_id: str = "INC-02",
    interval_seconds: int = 5,
    sequence: int = 1,
    event_ids: tuple[str, str] | None = None,
    occurred_at: str | None = None,
    timestamp_fn: Callable[[], str] = _utc_now_rfc3339,
) -> dict[str, Any]:
    """產生對齊 examples/v0.2 之 RAIN-002 註冊清單、兩筆告警事件與心跳 payload（合成模擬值）。"""
    ts = occurred_at if occurred_at is not None else timestamp_fn()
    if event_ids is not None:
        ev1_id, ev2_id = event_ids
    else:
        ev1_id, ev2_id = derive_rain_event_ids(run_id)
    register = {
        "schema_version": "1.0",
        "run_id": run_id,
        "source_id": source_id,
        "interval_seconds": interval_seconds,
        "devices": [
            {"device_id": "SW-01", "kind": "switch", "location": "A1"},
            {"device_id": "SW-02", "kind": "switch", "location": "B1"},
            {"device_id": "SW-03", "kind": "switch", "location": "B3"},
            {"device_id": "MT-01", "kind": "meter", "location": "B2"},
            {"device_id": "WL-01", "kind": "water", "location": "B3"},
        ],
    }
    events = [
        {
            "schema_version": "1.0",
            "run_id": run_id,
            "source_id": source_id,
            "event_id": ev1_id,
            "incident_id": incident_id,
            "device_id": "MT-01",
            "event_type": "UNDERVOLTAGE",
            "severity": "HIGH",
            "occurred_at": ts,
            "measurements": {"voltage_v": 165.2, "current_a": 32.8},
            "waveform_ref": "WAVE-02",
        },
        {
            "schema_version": "1.0",
            "run_id": run_id,
            "source_id": source_id,
            "event_id": ev2_id,
            "incident_id": incident_id,
            "device_id": "WL-01",
            "event_type": "HIGH_WATER",
            "severity": "HIGH",
            "occurred_at": ts,
            "measurements": {"water_m": 0.82},
            "waveform_ref": None,
        },
    ]
    heartbeat = {
        "schema_version": "1.0",
        "run_id": run_id,
        "source_id": source_id,
        "sequence": sequence,
        "sent_at": ts,
        "devices": [
            {"device_id": "MT-01", "reporting": True},
            {"device_id": "WL-01", "reporting": True},
        ],
    }
    return {"register": register, "events": events, "heartbeat": heartbeat}


def _is_query_ready(
    incidents: Any,
    connectivity: Any,
    expected_event_count: int = 1,
) -> bool:
    """判斷後端是否已完成 MQTT 事件與心跳入庫（對齊 examples/v0.2/responses.json 與既有 mock）。"""
    items: list[Any] | None = None
    if isinstance(incidents, list):
        items = incidents
    elif isinstance(incidents, dict):
        if isinstance(incidents.get("items"), list):
            items = incidents["items"]
        elif isinstance(incidents.get("incidents"), list):
            items = incidents["incidents"]

    if items is not None:
        event_counts = [
            item["event_count"]
            for item in items
            if isinstance(item, dict)
            and isinstance(item.get("event_count"), (int, float))
            and not isinstance(item.get("event_count"), bool)
        ]
        if event_counts:
            incidents_ready = sum(event_counts) >= max(1, int(expected_event_count))
        else:
            incidents_ready = len(items) > 0
    else:
        incidents_ready = bool(incidents)

    if isinstance(connectivity, dict):
        counts = connectivity.get("counts")
        if isinstance(counts, dict):
            raw_online = counts.get("ONLINE", 0)
            conn_ready = (
                isinstance(raw_online, (int, float))
                and not isinstance(raw_online, bool)
                and int(raw_online) > 0
            )
        elif str(connectivity.get("status", "")).upper() == "PENDING":
            conn_ready = False
        elif "online" in connectivity and isinstance(connectivity["online"], (int, float)):
            conn_ready = connectivity["online"] > 0
        elif "reporting" in connectivity and isinstance(connectivity["reporting"], (int, float)):
            conn_ready = connectivity["reporting"] > 0
        else:
            conn_ready = bool(connectivity)
    else:
        conn_ready = bool(connectivity)

    return incidents_ready and conn_ready


class Rain002PublisherService:
    """串接 Phase 4 認證 HTTP 用戶端與 MQTT QoS 1 發送端，執行 RAIN-002 第一交付流程。"""

    def __init__(
        self,
        backend_client: BackendAuthClient,
        mqtt_publisher: MqttPublisherProtocol,
        *,
        events_topic: str = DEFAULT_TOPIC_EVENTS,
        heartbeat_topic: str = DEFAULT_TOPIC_HEARTBEAT,
    ) -> None:
        self._backend = backend_client
        self._mqtt = mqtt_publisher
        self._events_topic = events_topic
        self._heartbeat_topic = heartbeat_topic

    def run_once(
        self,
        *,
        username: str,
        password: str,
        bundle: dict[str, Any] | None = None,
        context_payload: dict[str, Any] | None = None,
        query_after: bool = True,
        heartbeat_rounds: int = 1,
        heartbeat_interval_s: float = 0.0,
        query_poll_attempts: int = 5,
        query_poll_interval_s: float = 0.25,
        sleep_fn: Callable[[float], None] = time.sleep,
        timestamp_fn: Callable[[], str] = _utc_now_rfc3339,
    ) -> dict[str, Any]:
        """登入 → 註冊設備 → (選填)同步上下文 → 發送告警與心跳 → (選填)查回確認 → 登出。"""
        if heartbeat_rounds < 1:
            raise ValueError("heartbeat_rounds 必須 >= 1。")
        data = bundle if bundle is not None else build_rain002_bundle()
        run_id = str(data["register"]["run_id"])
        summary: dict[str, Any] = {
            "run_id": run_id,
            "events_published": 0,
            "heartbeat_published": False,
            "heartbeats_sent": 0,
            "context_synced": False,
            "logout_ok": False,
            "is_simulated": True,
        }

        try:
            self._backend.login(username, password)
            summary["register_response"] = self._backend.register_devices(run_id, data["register"])

            if context_payload is not None:
                summary["context_response"] = self._backend.sync_context(run_id, context_payload)
                summary["context_synced"] = True

            for ev in data["events"]:
                self._mqtt.publish_json(self._events_topic, ev, qos=1)
                summary["events_published"] += 1

            base_hb = dict(data["heartbeat"])
            start_seq = int(base_hb.get("sequence", 1))
            for idx in range(heartbeat_rounds):
                hb_msg = dict(base_hb)
                hb_msg["sequence"] = start_seq + idx
                if idx > 0:
                    if heartbeat_interval_s > 0:
                        sleep_fn(heartbeat_interval_s)
                    hb_msg["sent_at"] = timestamp_fn()
                self._mqtt.publish_json(self._heartbeat_topic, hb_msg, qos=1)
                summary["heartbeats_sent"] += 1
            summary["heartbeat_published"] = summary["heartbeats_sent"] > 0

            if query_after:
                attempts = max(1, int(query_poll_attempts))
                expected_events = len(data["events"])
                incidents: Any = None
                connectivity: Any = None
                for attempt in range(attempts):
                    incidents = self._backend.get_incidents(run_id)
                    connectivity = self._backend.get_connectivity_summary(run_id)
                    if (
                        _is_query_ready(incidents, connectivity, expected_event_count=expected_events)
                        or attempt + 1 >= attempts
                    ):
                        break
                    if query_poll_interval_s > 0:
                        sleep_fn(query_poll_interval_s)
                summary["incidents"] = incidents
                summary["connectivity_summary"] = connectivity
        finally:
            summary["logout_ok"] = self._backend.logout()

        return summary
