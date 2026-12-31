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

import json
import socket
import struct
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

import httpx

DEFAULT_TOPIC_EVENTS = "gridtrace/v1/simulator/events"
DEFAULT_TOPIC_HEARTBEAT = "gridtrace/v1/simulator/heartbeat"
DEFAULT_HTTP_TIMEOUT_S = 5.0


def _utc_now_rfc3339() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _encode_utf8(value: str) -> bytes:
    raw = value.encode("utf-8")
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


def _read_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("MQTT Broker 提前關閉連線。")
        buf.extend(chunk)
    return bytes(buf)


def _read_remaining_length(sock: socket.socket) -> int:
    multiplier = 1
    value = 0
    for _ in range(4):
        encoded = _read_exact(sock, 1)[0]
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
        client_id: str = "gridtrace-sim-01",
        username: str | None = None,
        password: str | None = None,
        timeout_s: float = 5.0,
        keepalive_s: int = 30,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.client_id = client_id
        self._username = username
        self._password = password
        self.timeout_s = float(timeout_s)
        self.keepalive_s = int(keepalive_s)
        self._packet_id = 0

    def _next_packet_id(self) -> int:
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
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        packet_id = self._next_packet_id()

        with socket.create_connection((self.host, self.port), timeout=self.timeout_s) as sock:
            sock.settimeout(self.timeout_s)
            sock.sendall(self._build_connect_packet())

            # 等待 CONNACK (0x20, remaining length 2, ack_flags, return_code)
            header = _read_exact(sock, 1)[0]
            rem_len = _read_remaining_length(sock)
            connack = _read_exact(sock, rem_len)
            if header != 0x20 or len(connack) < 2:
                raise ConnectionError("收到無效的 MQTT CONNACK 封包。")
            if connack[1] != 0:
                raise PermissionError(f"MQTT Broker 拒絕連線（return code={connack[1]}）。")

            sock.sendall(self._build_publish_packet(topic, data, packet_id, qos))

            if qos == 1:
                pub_header = _read_exact(sock, 1)[0]
                pub_rem = _read_remaining_length(sock)
                puback = _read_exact(sock, pub_rem)
                if (pub_header & 0xF0) != 0x40 or len(puback) != 2:
                    raise ConnectionError("收到無效的 MQTT PUBACK 封包。")
                ack_id = struct.unpack("!H", puback)[0]
                if ack_id != packet_id:
                    raise ConnectionError(
                        f"MQTT PUBACK packet_id 不符（預期 {packet_id}，實得 {ack_id}）。"
                    )

            # 乾淨斷線 DISCONNECT (0xE0, 0x00)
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
        self._base_url = base_url.rstrip("/")
        self._client = httpx.Client(
            base_url=f"{self._base_url}/api/v1",
            timeout=timeout_s,
            transport=transport,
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

    def logout(self) -> None:
        """呼叫 POST /api/v1/auth/logout 撤銷工作階段並立即清除記憶體 token。"""
        token = self._access_token
        self._access_token = None
        if not token:
            return
        try:
            self._client.post(
                "/auth/logout",
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.HTTPError:
            # 清除本機 token 為最高優先，登出網路錯誤不再向上拋出覆蓋原例外
            pass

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


def build_rain002_bundle(
    *,
    run_id: str = "RAIN-002",
    source_id: str = "sim-01",
    incident_id: str = "INC-02",
    interval_seconds: int = 5,
    sequence: int = 1,
    timestamp_fn: Callable[[], str] = _utc_now_rfc3339,
) -> dict[str, Any]:
    """產生對齊 examples/v0.2 之 RAIN-002 註冊清單、兩筆告警事件與心跳 payload（合成模擬值）。"""
    ts = timestamp_fn()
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
            "event_id": "EV-201",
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
            "event_id": "EV-202",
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
    ) -> dict[str, Any]:
        """登入 → 註冊設備 → (選填)同步上下文 → 發送告警與心跳 → (選填)查回確認 → 登出。"""
        data = bundle if bundle is not None else build_rain002_bundle()
        run_id = str(data["register"]["run_id"])
        summary: dict[str, Any] = {
            "run_id": run_id,
            "events_published": 0,
            "heartbeat_published": False,
            "context_synced": False,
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

            self._mqtt.publish_json(self._heartbeat_topic, data["heartbeat"], qos=1)
            summary["heartbeat_published"] = True

            if query_after:
                summary["incidents"] = self._backend.get_incidents(run_id)
                summary["connectivity_summary"] = self._backend.get_connectivity_summary(run_id)
        finally:
            self._backend.logout()

        return summary
