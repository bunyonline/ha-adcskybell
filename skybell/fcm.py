"""Pure-stdlib Android FCM registration and Google MCS push listener.

Registers this bridge as a virtual Android FCM client using Alarm.com's Firebase
configuration (extracted from the official APK via `skybell extract-haiku`),
then maintains a persistent TLS connection to Google's Mobile Connection Server
(`mtalk.google.com:5228`) to receive instant doorbell push notifications with
zero external Python dependencies.
"""

from __future__ import annotations

import base64
import json
import logging
import secrets
import select
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from .apk_extract import DEFAULT_ANDROID_PACKAGE, FirebaseConfig
from .mws import DEFAULT_BUILD_NUMBER, DEFAULT_BUILD_STRING

log = logging.getLogger(__name__)

CHECKIN_URL = "https://android.clients.google.com/checkin"
REGISTER_URL = "https://android.clients.google.com/c2dm/register3"
FIS_URL_TEMPLATE = "https://firebaseinstallations.googleapis.com/v1/projects/{project_id}/installations"

MCS_HOST = "mtalk.google.com"
MCS_PORT = 5228
MCS_VERSION = 41

# MCS stanza tags
TAG_HEARTBEAT_PING = 0
TAG_HEARTBEAT_ACK = 1
TAG_LOGIN_REQUEST = 2
TAG_LOGIN_RESPONSE = 3
TAG_CLOSE = 4
TAG_IQ_STANZA = 7
TAG_DATA_MESSAGE_STANZA = 8
TAG_STREAM_ERROR_STANZA = 13

# Alarm.com push payload constants (from AlarmFirebaseMessagingService)
DEVICE_TYPE_DOORBELL = 11
EVENT_TYPE_DOORBELL_BUTTON = 136
EVENT_TYPE_MOTION = 15
EVENT_TYPE_MOTION_ANALYTICS = 302
PUSH_TYPE_NOTIFICATION = 1
PUSH_TYPE_VOIP = 6


class FcmError(RuntimeError):
    """Raised when FCM registration or MCS transport fails."""


# ---------------------------------------------------------------------------
# Minimal Protobuf wire encoder / decoder (stdlib-only)
# ---------------------------------------------------------------------------


def encode_varint(value: int) -> bytes:
    if value < 0:
        value += 1 << 64
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise FcmError("Truncated protobuf varint")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise FcmError("Malformed protobuf varint")


def pb_varint(field_num: int, value: int) -> bytes:
    return encode_varint((field_num << 3) | 0) + encode_varint(value)


def pb_bytes(field_num: int, value: bytes | str) -> bytes:
    raw = value.encode("utf-8") if isinstance(value, str) else value
    return encode_varint((field_num << 3) | 2) + encode_varint(len(raw)) + raw


def parse_protobuf(buf: bytes) -> dict[int, list[Any]]:
    pos = 0
    fields: dict[int, list[Any]] = {}
    while pos < len(buf):
        tag, pos = decode_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = decode_varint(buf, pos)
        elif wire_type == 1:
            if pos + 8 > len(buf):
                raise FcmError("Truncated fixed64 field")
            val = struct.unpack_from("<Q", buf, pos)[0]
            pos += 8
        elif wire_type == 2:
            length, pos = decode_varint(buf, pos)
            if pos + length > len(buf):
                raise FcmError("Truncated length-delimited field")
            val = buf[pos : pos + length]
            pos += length
        elif wire_type == 5:
            if pos + 4 > len(buf):
                raise FcmError("Truncated fixed32 field")
            val = struct.unpack_from("<I", buf, pos)[0]
            pos += 4
        else:
            raise FcmError(f"Unsupported protobuf wire type: {wire_type}")
        fields.setdefault(field_num, []).append(val)
    return fields


def _pb_str(fields: dict[int, list[Any]], field_num: int, default: str = "") -> str:
    vals = fields.get(field_num)
    if not vals:
        return default
    raw = vals[0]
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _pb_int(fields: dict[int, list[Any]], field_num: int, default: int = 0) -> int:
    vals = fields.get(field_num)
    if not vals:
        return default
    return int(vals[0])


# ---------------------------------------------------------------------------
# Credentials & Push Event models
# ---------------------------------------------------------------------------


@dataclass
class FcmCredentials:
    android_id: int
    security_token: int
    fid: str
    fcm_token: str
    persistent_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "android_id": self.android_id,
            "security_token": self.security_token,
            "fid": self.fid,
            "fcm_token": self.fcm_token,
            "persistent_ids": list(self.persistent_ids[-100:]),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FcmCredentials | None:
        try:
            android_id = int(data.get("android_id") or 0)
            security_token = int(data.get("security_token") or 0)
            fid = str(data.get("fid") or "")
            fcm_token = str(data.get("fcm_token") or "")
        except (TypeError, ValueError):
            return None
        if not (android_id and security_token and fcm_token):
            return None
        raw_pids = data.get("persistent_ids")
        pids = [str(p) for p in raw_pids[-100:]] if isinstance(raw_pids, list) else []
        return cls(
            android_id=android_id,
            security_token=security_token,
            fid=fid,
            fcm_token=fcm_token,
            persistent_ids=pids,
        )


@dataclass(frozen=True)
class AlarmPushEvent:
    kind: str  # "press", "motion", "other"
    device_id: int
    device_type: int
    device_name: str
    event_type_id: int
    event_sub_type_id: int
    push_type: int
    doorbell_call_id: str
    subject: str
    body: str
    event_date: str
    event_guid: str
    image_url: str
    persistent_id: str
    received_at: str
    raw_data: dict[str, str]

    def to_payload(self) -> dict[str, Any]:
        return {
            "event": self.kind,
            "device_id": self.device_id,
            "device_type": self.device_type,
            "device_name": self.device_name,
            "event_type_id": self.event_type_id,
            "event_sub_type_id": self.event_sub_type_id,
            "push_type": self.push_type,
            "doorbell_call_id": self.doorbell_call_id,
            "subject": self.subject,
            "body": self.body,
            "event_date": self.event_date,
            "event_guid": self.event_guid,
            "image_url": self.image_url,
            "received_at": self.received_at,
        }


def _safe_int(val: str | None, default: int = -1) -> int:
    if val is None or val == "":
        return default
    try:
        return int(str(val).strip())
    except ValueError:
        return default


def _extract_image_url(data: dict[str, str]) -> str:
    raw = data.get("DownloadImageFromUrlPreAction", "")
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            for key in ("ImageUrl", "imageUrl", "Url", "url"):
                if parsed.get(key):
                    return str(parsed[key])
    except ValueError:
        pass
    return ""


def classify_alarm_push(
    data: dict[str, str],
    *,
    persistent_id: str = "",
) -> AlarmPushEvent:
    """Parse and classify an Alarm.com FCM `app_data` dictionary."""
    event_type_id = _safe_int(data.get("EventTypeId"), -1)
    event_sub_type_id = _safe_int(data.get("EventSubTypeId"), -1)
    device_type = _safe_int(data.get("DeviceType"), -1)
    device_id = _safe_int(data.get("DeviceId"), -1)
    push_type = _safe_int(data.get("PushType"), PUSH_TYPE_NOTIFICATION)
    device_name = data.get("DeviceDesc", "")
    doorbell_call_id = data.get("DoorbellCallId", "")
    subject = data.get("Subject", "")
    body = data.get("Body", "")
    event_date = data.get("Date", "")
    event_guid = data.get("EventGuid", "")
    image_url = _extract_image_url(data)
    text_lower = f"{subject} {body}".lower()

    if event_type_id == EVENT_TYPE_DOORBELL_BUTTON:
        kind = "press"
    elif event_type_id in (EVENT_TYPE_MOTION, EVENT_TYPE_MOTION_ANALYTICS):
        kind = "motion"
    elif doorbell_call_id or (push_type == PUSH_TYPE_VOIP and device_type == DEVICE_TYPE_DOORBELL):
        kind = "press"
    elif device_type == DEVICE_TYPE_DOORBELL:
        if any(tok in text_lower for tok in ("button", "rang", "ring", "pressed", "doorbell call")):
            kind = "press"
        elif any(tok in text_lower for tok in ("motion", "person", "animal", "vehicle", "detected")):
            kind = "motion"
        else:
            kind = "other"
    elif "doorbell" in text_lower and any(tok in text_lower for tok in ("button", "rang", "pressed", "call")):
        kind = "press"
    elif "doorbell" in text_lower and any(tok in text_lower for tok in ("motion", "person", "detected")):
        kind = "motion"
    else:
        kind = "other"

    return AlarmPushEvent(
        kind=kind,
        device_id=device_id,
        device_type=device_type,
        device_name=device_name,
        event_type_id=event_type_id,
        event_sub_type_id=event_sub_type_id,
        push_type=push_type,
        doorbell_call_id=doorbell_call_id,
        subject=subject,
        body=body,
        event_date=event_date,
        event_guid=event_guid,
        image_url=image_url,
        persistent_id=persistent_id,
        received_at=datetime.now(timezone.utc).isoformat(),
        raw_data=dict(data),
    )


class EventDeduplicator:
    """Suppress duplicate pushes for the same doorbell ring (e.g., VoIP + Notification)."""

    def __init__(self, window_seconds: float = 4.0) -> None:
        self.window_seconds = window_seconds
        self._seen: dict[str, float] = {}

    def is_duplicate(self, event: AlarmPushEvent, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        # Prune expired keys
        cutoff = t - self.window_seconds
        self._seen = {k: ts for k, ts in self._seen.items() if ts >= cutoff}

        keys: list[str] = []
        if event.doorbell_call_id:
            keys.append(f"call:{event.doorbell_call_id}")
        if event.event_guid:
            keys.append(f"guid:{event.event_guid}")
        if event.kind in ("press", "motion"):
            keys.append(f"kind:{event.kind}:dev:{event.device_id}")

        if any(k in self._seen for k in keys):
            return True
        for k in keys:
            self._seen[k] = t
        return False


# ---------------------------------------------------------------------------
# Google Android Checkin + Firebase Installations + c2dm/register3
# ---------------------------------------------------------------------------


def _generate_fid() -> str:
    """Generate a valid 22-char Firebase Installation ID (RFC 4648 base64url, prefix 0x7)."""
    raw = bytearray(secrets.token_bytes(17))
    raw[0] = 0x70 | (raw[0] & 0x0F)
    return base64.urlsafe_b64encode(bytes(raw)).decode("ascii")[:22]


def android_checkin(
    *,
    android_id: int = 0,
    security_token: int = 0,
    timeout: float = 15.0,
) -> tuple[int, int]:
    """Perform Google Android GCM checkin and return `(android_id, security_token)`."""
    # AndroidCheckinProto: type=12 (DEVICE_ANDROID_OS=1)
    checkin_proto = pb_varint(12, 1)
    payload = (
        pb_varint(2, android_id)
        + pb_bytes(4, checkin_proto)
        + (pb_varint(13, security_token) if security_token else b"")
        + pb_varint(14, 3)
        + pb_varint(20, 0)
    )
    req = urllib.request.Request(
        CHECKIN_URL,
        data=payload,
        headers={
            "Content-Type": "application/x-protobuf",
            "User-Agent": "Android-Checkin/2.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            pb = parse_protobuf(resp.read())
    except (urllib.error.URLError, OSError) as exc:
        raise FcmError(f"Google Android checkin failed: {exc}") from exc

    new_android_id = _pb_int(pb, 7, 0)
    new_security_token = _pb_int(pb, 8, 0)
    if not new_android_id or not new_security_token:
        raise FcmError("Google Android checkin did not return android_id/security_token")
    return new_android_id, new_security_token


def firebase_install(
    firebase_cfg: FirebaseConfig,
    *,
    fid: str = "",
    timeout: float = 15.0,
) -> tuple[str, str]:
    """Create a Firebase Installation and return `(fid, fis_auth_token)`."""
    req_fid = fid or _generate_fid()
    url = FIS_URL_TEMPLATE.format(project_id=firebase_cfg.project_id)
    body = json.dumps(
        {
            "fid": req_fid,
            "appId": firebase_cfg.app_id,
            "authVersion": "FIS_v2",
            "sdkVersion": "a:18.0.0",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": firebase_cfg.api_key,
            "X-Android-Package": firebase_cfg.package_name or DEFAULT_ANDROID_PACKAGE,
            "X-Android-Cert": firebase_cfg.cert_sha1.upper(),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise FcmError(f"Firebase Installations HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise FcmError(f"Firebase Installations failed: {exc}") from exc

    token = str((data.get("authToken") or {}).get("token") or "")
    actual_fid = str(data.get("fid") or req_fid)
    if not token:
        raise FcmError("Firebase Installations response did not include authToken.token")
    return actual_fid, token


def register_fcm_token(
    firebase_cfg: FirebaseConfig,
    *,
    android_id: int,
    security_token: int,
    fid: str,
    fis_token: str,
    timeout: float = 15.0,
) -> str:
    """Register with `c2dm/register3` and return the Android FCM registration token."""
    pkg = firebase_cfg.package_name or DEFAULT_ANDROID_PACKAGE
    params = urllib.parse.urlencode(
        {
            "X-subtype": firebase_cfg.gcm_sender_id,
            "sender": firebase_cfg.gcm_sender_id,
            "X-app_ver": str(DEFAULT_BUILD_NUMBER),
            "X-app_ver_name": DEFAULT_BUILD_STRING,
            "X-osv": "34",
            "X-cliv": "fcm-24.1.1",
            "X-gmsv": "240914000",
            "X-appid": fid,
            "X-scope": "*",
            "X-gmp_app_id": firebase_cfg.app_id,
            "X-Goog-Firebase-Installations-Auth": fis_token,
            "app": pkg,
            "device": str(android_id),
            "cert": firebase_cfg.cert_sha1.lower(),
            "app_ver": str(DEFAULT_BUILD_NUMBER),
            "gcm_ver": "240914000",
            "plat": "0",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        REGISTER_URL,
        data=params,
        headers={
            "Authorization": f"AidLogin {android_id}:{security_token}",
            "app": pkg,
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "Android-GCM/1.5",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", errors="replace").strip()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise FcmError(f"Google c2dm/register3 HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise FcmError(f"Google c2dm/register3 failed: {exc}") from exc

    if not text.startswith("token="):
        raise FcmError(f"Google c2dm/register3 rejected registration: {text[:200]}")
    return text.split("token=", 1)[1].strip()


def register_fcm_credentials(
    firebase_cfg: FirebaseConfig,
    *,
    timeout: float = 15.0,
) -> FcmCredentials:
    """Run Checkin -> Firebase Installations -> c2dm/register3 and return fresh credentials."""
    android_id, security_token = android_checkin(timeout=timeout)
    fid, fis_token = firebase_install(firebase_cfg, timeout=timeout)
    fcm_token = register_fcm_token(
        firebase_cfg,
        android_id=android_id,
        security_token=security_token,
        fid=fid,
        fis_token=fis_token,
        timeout=timeout,
    )
    return FcmCredentials(
        android_id=android_id,
        security_token=security_token,
        fid=fid,
        fcm_token=fcm_token,
    )


# ---------------------------------------------------------------------------
# Google MCS persistent TLS client (mtalk.google.com:5228)
# ---------------------------------------------------------------------------


def build_mcs_login_request(creds: FcmCredentials) -> bytes:
    """Build an MCS `LoginRequest` protobuf payload."""
    setting_pb = pb_bytes(1, "new_vc") + pb_bytes(2, "1")
    parts = [
        pb_bytes(1, "android-1"),
        pb_bytes(2, "mcs.android.com"),
        pb_bytes(3, str(creds.android_id)),
        pb_bytes(4, str(creds.android_id)),
        pb_bytes(5, str(creds.security_token)),
        pb_bytes(6, f"android-{creds.android_id:x}"),
        pb_bytes(8, setting_pb),
    ]
    for pid in creds.persistent_ids[-100:]:
        parts.append(pb_bytes(10, pid))
    parts.extend(
        [
            pb_varint(12, 0),  # adaptive_heartbeat = false
            pb_varint(14, 1),  # use_rmq2 = true
            pb_varint(16, 2),  # auth_service = ANDROID_ID
        ]
    )
    return b"".join(parts)


def parse_data_message_stanza(body: bytes) -> tuple[dict[str, str], str, str, int]:
    """Decode an MCS `DataMessageStanza` into `(app_data, persistent_id, category, stream_id)`."""
    fields = parse_protobuf(body)
    category = _pb_str(fields, 5, "")
    persistent_id = _pb_str(fields, 9, "")
    stream_id = _pb_int(fields, 10, 0)
    app_data: dict[str, str] = {}
    for entry_raw in fields.get(7, []):
        if isinstance(entry_raw, bytes):
            entry = parse_protobuf(entry_raw)
            key = _pb_str(entry, 1, "")
            val = _pb_str(entry, 2, "")
            if key:
                app_data[key] = val
    return app_data, persistent_id, category, stream_id


class McsClient:
    """Persistent TLS listener for Google's Mobile Connection Server (FCM)."""

    def __init__(
        self,
        creds: FcmCredentials,
        *,
        on_event: Callable[[AlarmPushEvent], None],
        on_persistent_id: Callable[[str], None] | None = None,
        heartbeat_interval: float = 180.0,
        host: str = MCS_HOST,
        port: int = MCS_PORT,
    ) -> None:
        self.creds = creds
        self.on_event = on_event
        self.on_persistent_id = on_persistent_id
        self.heartbeat_interval = max(30.0, heartbeat_interval)
        self.host = host
        self.port = port
        self._dedup = EventDeduplicator()

    @staticmethod
    def _recv_exact(sock: ssl.SSLSocket, count: int) -> bytes:
        chunks = bytearray()
        while len(chunks) < count:
            chunk = sock.recv(count - len(chunks))
            if not chunk:
                raise EOFError("MCS socket closed by peer")
            chunks.extend(chunk)
        return bytes(chunks)

    def _recv_varint(self, sock: ssl.SSLSocket) -> int:
        result = 0
        shift = 0
        while True:
            b = self._recv_exact(sock, 1)[0]
            result |= (b & 0x7F) << shift
            if not (b & 0x80):
                return result
            shift += 7
            if shift > 35:
                raise FcmError("Malformed MCS frame length varint")

    def _recv_stanza(self, sock: ssl.SSLSocket) -> tuple[int, bytes]:
        tag = self._recv_exact(sock, 1)[0]
        length = self._recv_varint(sock)
        body = self._recv_exact(sock, length) if length else b""
        return tag, body

    @staticmethod
    def _send_stanza(sock: ssl.SSLSocket, tag: int, body: bytes = b"") -> None:
        sock.sendall(bytes([tag]) + encode_varint(len(body)) + body)

    def _run_connection(self, stop_event: threading.Event) -> None:
        ctx = ssl.create_default_context()
        raw_sock = socket.create_connection((self.host, self.port), timeout=20.0)
        try:
            with ctx.wrap_socket(raw_sock, server_hostname=self.host) as sock:
                login_pb = build_mcs_login_request(self.creds)
                sock.sendall(bytes([MCS_VERSION, TAG_LOGIN_REQUEST]) + encode_varint(len(login_pb)) + login_pb)

                server_ver = self._recv_exact(sock, 1)[0]
                if server_ver < 38:
                    raise FcmError(f"Unexpected MCS server version: {server_ver}")

                tag, body = self._recv_stanza(sock)
                if tag != TAG_LOGIN_RESPONSE:
                    raise FcmError(f"Expected MCS LoginResponse (3), got tag={tag}")
                login_resp = parse_protobuf(body)
                if 3 in login_resp:
                    raise FcmError("MCS LoginResponse returned an authentication error")

                log.info("Connected to Google MCS (%s:%d, ver=%d); waiting for Alarm.com pushes...", self.host, self.port, server_ver)
                last_stream_id = 0
                last_activity = time.monotonic()
                awaiting_hb_ack = False

                while not stop_event.is_set():
                    wait = 1.0
                    # Check if TLS layer already has buffered plaintext
                    has_buffered = sock.pending() > 0
                    if not has_buffered:
                        readable, _, _ = select.select([sock], [], [], wait)
                    else:
                        readable = [sock]

                    now = time.monotonic()
                    if readable:
                        tag, body = self._recv_stanza(sock)
                        last_activity = now
                        last_stream_id += 1

                        if tag == TAG_HEARTBEAT_PING:
                            ack = pb_varint(2, last_stream_id)
                            self._send_stanza(sock, TAG_HEARTBEAT_ACK, ack)
                            log.debug("MCS: replied HeartbeatAck (stream_id=%d)", last_stream_id)
                        elif tag == TAG_HEARTBEAT_ACK:
                            awaiting_hb_ack = False
                            log.debug("MCS: received HeartbeatAck")
                        elif tag == TAG_CLOSE:
                            log.warning("MCS: server sent Close stanza; will reconnect")
                            return
                        elif tag == TAG_STREAM_ERROR_STANZA:
                            log.warning("MCS: received StreamError; will reconnect")
                            return
                        elif tag == TAG_DATA_MESSAGE_STANZA:
                            app_data, pid, category, stanza_stream_id = parse_data_message_stanza(body)
                            if stanza_stream_id > 0:
                                last_stream_id = max(last_stream_id, stanza_stream_id)
                            # Acknowledge receipt promptly so Google clears the queued push
                            self._send_stanza(sock, TAG_HEARTBEAT_ACK, pb_varint(2, last_stream_id))
                            if pid:
                                if pid in self.creds.persistent_ids:
                                    log.debug("MCS: skipping already-seen persistent_id=%s", pid)
                                    continue
                                self.creds.persistent_ids.append(pid)
                                if len(self.creds.persistent_ids) > 100:
                                    self.creds.persistent_ids = self.creds.persistent_ids[-100:]
                                if self.on_persistent_id is not None:
                                    try:
                                        self.on_persistent_id(pid)
                                    except Exception:  # noqa: BLE001
                                        log.debug("Failed to persist MCS persistent_id", exc_info=True)
                            event = classify_alarm_push(app_data, persistent_id=pid)
                            log.info(
                                "FCM push received: kind=%s device_id=%d device=%r event_type=%d push_type=%d call_id=%r subject=%r",
                                event.kind,
                                event.device_id,
                                event.device_name,
                                event.event_type_id,
                                event.push_type,
                                event.doorbell_call_id,
                                event.subject,
                            )
                            if self._dedup.is_duplicate(event):
                                log.debug(
                                    "Suppressing duplicate push (kind=%s call_id=%r guid=%r)",
                                    event.kind,
                                    event.doorbell_call_id,
                                    event.event_guid,
                                )
                                continue
                            try:
                                self.on_event(event)
                            except Exception:  # noqa: BLE001
                                log.exception("Error handling Alarm.com push event")
                        else:
                            log.debug("MCS: ignoring stanza tag=%d (%d bytes)", tag, len(body))
                    else:
                        idle = now - last_activity
                        if awaiting_hb_ack and idle >= 30.0:
                            raise TimeoutError("MCS heartbeat ack timed out")
                        if not awaiting_hb_ack and idle >= self.heartbeat_interval:
                            ping = pb_varint(2, last_stream_id)
                            self._send_stanza(sock, TAG_HEARTBEAT_PING, ping)
                            awaiting_hb_ack = True
                            last_activity = now
                            log.debug("MCS: sent HeartbeatPing (stream_id=%d)", last_stream_id)
        finally:
            try:
                raw_sock.close()
            except OSError:
                pass

    def run_forever(self, stop_event: threading.Event) -> None:
        """Maintain the MCS connection with exponential backoff until `stop_event` is set."""
        backoff = 2.0
        while not stop_event.is_set():
            started = time.monotonic()
            try:
                self._run_connection(stop_event)
            except (FcmError, EOFError, OSError, TimeoutError) as exc:
                if stop_event.is_set():
                    break
                log.warning("MCS connection lost: %s (reconnecting in %.0fs)", exc, backoff)
            if stop_event.is_set():
                break
            if time.monotonic() - started > 60.0:
                backoff = 2.0
            stop_event.wait(backoff)
            backoff = min(backoff * 2.0, 60.0)
