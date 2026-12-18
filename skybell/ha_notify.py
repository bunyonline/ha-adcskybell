"""Home Assistant event publishers: pure-stdlib MQTT Discovery + Webhook.

Supports delivering Alarm.com SkyBell doorbell events into Home Assistant via:
1. MQTT Discovery (pure-stdlib MQTT 3.1.1 client, zero external dependencies):
   auto-creates `binary_sensor` (button + motion) and `event` (doorbell) entities.
2. Home Assistant Webhook (`POST` JSON directly to `/api/webhook/<id>`).
Both can be enabled simultaneously or independently.
"""

from __future__ import annotations

import json
import logging
import select
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from .fcm import AlarmPushEvent
from .mws import DoorbellCamera

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Pure-stdlib MQTT 3.1.1 minimal publisher (QoS 0 + LWT + keepalive)
# ---------------------------------------------------------------------------


def _mqtt_encode_remaining_length(length: int) -> bytes:
    out = bytearray()
    while True:
        byte = length % 128
        length //= 128
        if length > 0:
            byte |= 0x80
        out.append(byte)
        if length == 0:
            break
    return bytes(out)


def _mqtt_encode_str(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


def build_mqtt_connect_packet(
    client_id: str,
    *,
    username: str = "",
    password: str = "",
    keepalive: int = 60,
    will_topic: str = "",
    will_payload: str = "",
    will_retain: bool = True,
) -> bytes:
    flags = 0x02  # Clean Session
    payload = bytearray(_mqtt_encode_str(client_id))
    if will_topic:
        flags |= 0x04  # Will Flag
        if will_retain:
            flags |= 0x20  # Will Retain
        payload.extend(_mqtt_encode_str(will_topic))
        payload.extend(_mqtt_encode_str(will_payload))
    if username:
        flags |= 0x80
        payload.extend(_mqtt_encode_str(username))
        if password:
            flags |= 0x40
            payload.extend(_mqtt_encode_str(password))

    var_header = (
        _mqtt_encode_str("MQTT")
        + bytes([4, flags])  # Protocol level 4 = MQTT 3.1.1
        + struct.pack("!H", keepalive)
    )
    body = var_header + bytes(payload)
    return bytes([0x10]) + _mqtt_encode_remaining_length(len(body)) + body


def build_mqtt_publish_packet(
    topic: str,
    payload: bytes | str,
    *,
    retain: bool = False,
) -> bytes:
    raw_payload = payload.encode("utf-8") if isinstance(payload, str) else payload
    header = 0x30 | (0x01 if retain else 0x00)  # QoS 0
    body = _mqtt_encode_str(topic) + raw_payload
    return bytes([header]) + _mqtt_encode_remaining_length(len(body)) + body


@dataclass(frozen=True)
class MqttConfig:
    host: str
    port: int = 1883
    use_tls: bool = False
    username: str = ""
    password: str = ""
    discovery_prefix: str = "homeassistant"
    base_topic: str = "skybell"
    client_id: str = "adc_skybell_bridge"
    keepalive: int = 60


def parse_mqtt_url(
    url: str,
    *,
    username: str = "",
    password: str = "",
    discovery_prefix: str = "homeassistant",
    base_topic: str = "skybell",
) -> MqttConfig:
    parsed = urllib.parse.urlparse(url if "://" in url else f"mqtt://{url}")
    scheme = (parsed.scheme or "mqtt").lower()
    if scheme not in ("mqtt", "mqtts", "tcp", "ssl"):
        raise ValueError(f"Unsupported MQTT URL scheme: {scheme!r}")
    use_tls = scheme in ("mqtts", "ssl")
    host = parsed.hostname or ""
    if not host:
        raise ValueError(f"MQTT URL is missing a host: {url!r}")
    port = parsed.port or (8883 if use_tls else 1883)
    user = username or urllib.parse.unquote(parsed.username or "")
    pwd = password or urllib.parse.unquote(parsed.password or "")
    return MqttConfig(
        host=host,
        port=port,
        use_tls=use_tls,
        username=user,
        password=pwd,
        discovery_prefix=discovery_prefix.strip("/") or "homeassistant",
        base_topic=base_topic.strip("/") or "skybell",
    )


def build_discovery_payloads(
    *,
    device_id: int,
    device_name: str,
    model: str = "SkyBell Doorbell",
    discovery_prefix: str = "homeassistant",
    base_topic: str = "skybell",
) -> list[tuple[str, dict[str, Any]]]:
    """Return `(topic, payload_dict)` pairs for HA MQTT Discovery."""
    prefix = discovery_prefix.strip("/") or "homeassistant"
    base = base_topic.strip("/") or "skybell"
    node_id = f"adc_skybell_{device_id}"
    availability_topic = f"{base}/status"
    device_info = {
        "identifiers": [node_id],
        "name": device_name or f"SkyBell {device_id}",
        "manufacturer": "Alarm.com / SkyBell",
        "model": model or "SkyBell Doorbell",
    }

    button_cfg = {
        "name": "Doorbell",
        "unique_id": f"{node_id}_button",
        "icon": "mdi:doorbell",
        "state_topic": f"{base}/{device_id}/button/state",
        "payload_on": "ON",
        "payload_off": "OFF",
        "json_attributes_topic": f"{base}/{device_id}/button/attributes",
        "availability_topic": availability_topic,
        "payload_available": "online",
        "payload_not_available": "offline",
        "device": device_info,
    }
    motion_cfg = {
        "name": "Motion",
        "unique_id": f"{node_id}_motion",
        "device_class": "motion",
        "state_topic": f"{base}/{device_id}/motion/state",
        "payload_on": "ON",
        "payload_off": "OFF",
        "json_attributes_topic": f"{base}/{device_id}/motion/attributes",
        "availability_topic": availability_topic,
        "payload_available": "online",
        "payload_not_available": "offline",
        "device": device_info,
    }
    event_cfg = {
        "name": "Doorbell Event",
        "unique_id": f"{node_id}_event",
        "device_class": "doorbell",
        "event_types": ["press", "motion", "other"],
        "state_topic": f"{base}/{device_id}/event",
        "availability_topic": availability_topic,
        "payload_available": "online",
        "payload_not_available": "offline",
        "device": device_info,
    }

    return [
        (f"{prefix}/binary_sensor/{node_id}/button/config", button_cfg),
        (f"{prefix}/binary_sensor/{node_id}/motion/config", motion_cfg),
        (f"{prefix}/event/{node_id}/doorbell/config", event_cfg),
    ]


class MqttDiscoveryPublisher:
    """Thread-safe MQTT 3.1.1 publisher with Home Assistant MQTT Discovery."""

    def __init__(
        self,
        config: MqttConfig,
        *,
        cameras: list[DoorbellCamera] | None = None,
        button_reset_seconds: float = 5.0,
        motion_reset_seconds: float = 65.0,
    ) -> None:
        self.config = config
        self.button_reset_seconds = max(1.0, button_reset_seconds)
        self.motion_reset_seconds = max(1.0, motion_reset_seconds)
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._keepalive_thread: threading.Thread | None = None
        self._known_devices: dict[int, tuple[str, str]] = {}
        self._reset_timers: dict[tuple[int, str], threading.Timer] = {}

        for cam in cameras or []:
            self._known_devices[cam.device_id] = (
                cam.name or f"SkyBell {cam.device_id}",
                cam.model_display or cam.model or "SkyBell Doorbell",
            )

    @property
    def availability_topic(self) -> str:
        return f"{self.config.base_topic}/status"

    def _close_socket_locked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _connect_locked(self) -> None:
        self._close_socket_locked()
        raw = socket.create_connection((self.config.host, self.config.port), timeout=10.0)
        try:
            sock: socket.socket = raw
            if self.config.use_tls:
                ctx = ssl.create_default_context()
                sock = ctx.wrap_socket(raw, server_hostname=self.config.host)
            sock.settimeout(10.0)

            pkt = build_mqtt_connect_packet(
                self.config.client_id,
                username=self.config.username,
                password=self.config.password,
                keepalive=self.config.keepalive,
                will_topic=self.availability_topic,
                will_payload="offline",
                will_retain=True,
            )
            sock.sendall(pkt)
            connack = bytearray()
            while len(connack) < 4:
                chunk = sock.recv(4 - len(connack))
                if not chunk:
                    raise EOFError("MQTT broker closed connection during CONNACK")
                connack.extend(chunk)
            if connack[0] != 0x20 or connack[1] != 0x02:
                raise RuntimeError(f"Unexpected MQTT CONNACK: {connack.hex()}")
            rc = connack[3]
            if rc != 0:
                raise RuntimeError(f"MQTT broker refused connection (CONNACK rc={rc})")
            self._sock = sock
            log.info(
                "Connected to MQTT broker %s:%d (tls=%s)",
                self.config.host,
                self.config.port,
                self.config.use_tls,
            )
            self._publish_initial_state_locked()
        except Exception:
            try:
                raw.close()
            except OSError:
                pass
            self._sock = None
            raise

    def _send_locked(self, packet: bytes) -> None:
        if self._sock is None:
            self._connect_locked()
        assert self._sock is not None
        try:
            self._sock.sendall(packet)
        except OSError:
            log.warning("MQTT send failed; reconnecting to %s:%d", self.config.host, self.config.port)
            self._connect_locked()
            assert self._sock is not None
            self._sock.sendall(packet)

    def _publish_locked(self, topic: str, payload: str, *, retain: bool = False) -> None:
        self._send_locked(build_mqtt_publish_packet(topic, payload, retain=retain))

    def _publish_device_discovery_locked(self, device_id: int, name: str, model: str) -> None:
        for topic, cfg in build_discovery_payloads(
            device_id=device_id,
            device_name=name,
            model=model,
            discovery_prefix=self.config.discovery_prefix,
            base_topic=self.config.base_topic,
        ):
            self._publish_locked(topic, json.dumps(cfg), retain=True)
        # Initialize binary sensors to OFF so HA doesn't display Unknown
        self._publish_locked(f"{self.config.base_topic}/{device_id}/button/state", "OFF", retain=True)
        self._publish_locked(f"{self.config.base_topic}/{device_id}/motion/state", "OFF", retain=True)

    def _publish_initial_state_locked(self) -> None:
        self._publish_locked(self.availability_topic, "online", retain=True)
        for dev_id, (name, model) in self._known_devices.items():
            self._publish_device_discovery_locked(dev_id, name, model)

    def start(self) -> None:
        with self._lock:
            self._connect_locked()
        self._stop.clear()
        self._keepalive_thread = threading.Thread(
            target=self._keepalive_loop,
            name="skybell-mqtt-keepalive",
            daemon=True,
        )
        self._keepalive_thread.start()

    def _keepalive_loop(self) -> None:
        interval = max(10.0, self.config.keepalive / 2.0)
        while not self._stop.wait(interval):
            with self._lock:
                try:
                    if self._sock is None:
                        self._connect_locked()
                    else:
                        self._sock.sendall(b"\xc0\x00")  # PINGREQ
                        # Drain any pending PINGRESP bytes without blocking
                        readable, _, _ = select.select([self._sock], [], [], 0.25)
                        if readable:
                            self._sock.setblocking(False)
                            try:
                                self._sock.recv(64)
                            except (BlockingIOError, ssl.SSLWantReadError):
                                pass
                            finally:
                                self._sock.settimeout(10.0)
                except OSError as exc:
                    log.warning("MQTT keepalive failed (%s); will reconnect", exc)
                    self._close_socket_locked()

    def _schedule_reset(self, device_id: int, sensor: str, delay: float) -> None:
        key = (device_id, sensor)
        prev = self._reset_timers.pop(key, None)
        if prev is not None:
            prev.cancel()

        def _reset() -> None:
            with self._lock:
                self._reset_timers.pop(key, None)
                if self._stop.is_set():
                    return
                try:
                    self._publish_locked(
                        f"{self.config.base_topic}/{device_id}/{sensor}/state",
                        "OFF",
                        retain=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning("MQTT auto-reset for %s/%s failed: %s", device_id, sensor, exc)

        timer = threading.Timer(delay, _reset)
        timer.daemon = True
        self._reset_timers[key] = timer
        timer.start()

    def publish_event(self, event: AlarmPushEvent) -> None:
        dev_id = event.device_id
        if dev_id <= 0 and len(self._known_devices) == 1:
            dev_id = next(iter(self._known_devices))
        if dev_id <= 0:
            dev_id = 0

        payload = event.to_payload()
        event_payload = dict(payload)
        event_payload["event_type"] = event.kind

        with self._lock:
            if dev_id not in self._known_devices:
                name = event.device_name or f"SkyBell {dev_id}"
                self._known_devices[dev_id] = (name, "SkyBell Doorbell")
                self._publish_device_discovery_locked(dev_id, name, "SkyBell Doorbell")

            # Publish HA MQTT `event` entity payload
            self._publish_locked(
                f"{self.config.base_topic}/{dev_id}/event",
                json.dumps(event_payload),
                retain=False,
            )

            if event.kind == "press":
                self._publish_locked(
                    f"{self.config.base_topic}/{dev_id}/button/attributes",
                    json.dumps(payload),
                    retain=True,
                )
                self._publish_locked(
                    f"{self.config.base_topic}/{dev_id}/button/state",
                    "ON",
                    retain=True,
                )
                self._schedule_reset(dev_id, "button", self.button_reset_seconds)
            elif event.kind == "motion":
                self._publish_locked(
                    f"{self.config.base_topic}/{dev_id}/motion/attributes",
                    json.dumps(payload),
                    retain=True,
                )
                self._publish_locked(
                    f"{self.config.base_topic}/{dev_id}/motion/state",
                    "ON",
                    retain=True,
                )
                self._schedule_reset(dev_id, "motion", self.motion_reset_seconds)

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            for timer in self._reset_timers.values():
                timer.cancel()
            self._reset_timers.clear()
            if self._sock is not None:
                try:
                    self._publish_locked(self.availability_topic, "offline", retain=True)
                    self._sock.sendall(b"\xe0\x00")  # DISCONNECT
                except OSError:
                    pass
                self._close_socket_locked()


# ---------------------------------------------------------------------------
# Home Assistant Webhook publisher
# ---------------------------------------------------------------------------


class WebhookPublisher:
    """POSTs JSON Alarm.com doorbell events to a Home Assistant webhook URL."""

    def __init__(
        self,
        url: str,
        *,
        timeout: float = 10.0,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.url = url.strip()
        self.timeout = timeout
        self.headers = dict(headers or {})

    def publish_event(self, event: AlarmPushEvent) -> None:
        body = json.dumps(event.to_payload()).encode("utf-8")
        req_headers = {
            "Content-Type": "application/json",
            "User-Agent": "ha-adcskybell/0.1",
            **self.headers,
        }
        last_exc: Exception | None = None
        for attempt in range(3):
            req = urllib.request.Request(
                self.url,
                data=body,
                headers=req_headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    status = getattr(resp, "status", 200)
                    log.debug("Webhook POST %s -> HTTP %s", self.url, status)
                    return
            except (urllib.error.URLError, OSError) as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
        log.warning("Webhook POST failed after 3 attempts: %s", last_exc)
