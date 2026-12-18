"""Alarm.com Mobile Web Services (MWS) client for SkyBell live video."""

from __future__ import annotations

import base64
import gzip
import json
import logging
import os
import stat
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as _xml_escape
from dataclasses import asdict, dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

MWS_ENDPOINT = "https://alarm-android-mobile.alarm.com/MobileServlet/SubmitRequest.aspx"
DEFAULT_BUILD_NUMBER = 2505
DEFAULT_BUILD_STRING = "5.11.4"
DEFAULT_DEVICE_TYPE = 2  # Android Phone


class StreamProtocol(IntEnum):
    UNKNOWN = -1
    RTSP = 0
    SRTP = 1
    WEBRTC = 3
    MJPEG = 4
    OESP = 5
    RTSPS = 6


class LiveVideoDeviceType(IntEnum):
    DOORBELL = 0
    BUTTERFLY_MX_PANEL = 1
    WEB_RTC = 2


class NotificationType(IntEnum):
    UNKNOWN = 0
    DOORBELL_CALL = 43
    CALL_OUT = 63
    VIDEO_DEVICE_LOW_BATTERY = 74
    INTERCOM_CALL = 82
    VIDEO_INTERCOM_CALL = 130


class MwsError(RuntimeError):
    """Base error for Alarm.com MWS operations."""


class MwsAuthError(MwsError):
    """Raised when authentication fails or requires 2FA."""

    def __init__(
        self,
        message: str,
        *,
        login_result: int | None = None,
        two_factor_required: bool = False,
        setup_url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.login_result = login_result
        self.two_factor_required = two_factor_required
        self.setup_url = setup_url


class MwsTokenExpiredError(MwsError):
    """Raised when MWS returns TokenStatus=3 (expired session)."""


@dataclass
class SessionState:
    session_token: str = ""
    seamless_login_token: str = ""
    customer_id: int = -1
    login_id: int = -1
    two_factor_id: str = ""
    mobile_device_uid: str = field(default_factory=lambda: str(uuid.uuid4()))
    haiku: str = ""
    fcm: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> SessionState:
        if not path.exists():
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        raw_fcm = data.get("fcm")
        state = cls(
            session_token=data.get("session_token", ""),
            seamless_login_token=data.get("seamless_login_token", ""),
            customer_id=int(data.get("customer_id", -1)),
            login_id=int(data.get("login_id", -1)),
            two_factor_id=data.get("two_factor_id", ""),
            mobile_device_uid=data.get("mobile_device_uid") or str(uuid.uuid4()),
            haiku=data.get("haiku", ""),
            fcm=dict(raw_fcm) if isinstance(raw_fcm, dict) else {},
        )
        return state

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        tmp.replace(path)


@dataclass
class DoorbellCamera:
    device_id: int
    name: str
    model: str
    model_display: str
    mac: str
    firmware: str
    stream_connection_type: int
    stream_protocol: StreamProtocol
    supports_webrtc: bool
    supports_rtsp: bool
    supports_downstream_audio: bool
    supports_upstream_audio: bool
    supports_full_duplex: bool
    is_doorbell: bool


@dataclass
class SrtpEndpoint:
    video_host: str
    video_port: int
    video_key_b64: str
    video_key_hex: str
    video_cipher: str
    video_auth: str
    audio_host: str
    audio_port: int
    audio_key_b64: str
    audio_key_hex: str
    audio_cipher: str
    audio_auth: str
    audio_channels: int
    outgoing_audio_ssrc: int
    incoming_audio_ssrc: int
    incoming_video_ssrc: int
    sdp: str


@dataclass
class WebRtcEndpoint:
    signaling_server_url: str
    signaling_server_token: str
    camera_auth_token: str
    half_duplex_reenable_audio_delay_ms: int
    max_load_time_seconds: int


@dataclass
class RtspEndpoint:
    rtsp_url: str
    supports_downstream_audio: bool
    buffer_ms: int


@dataclass
class NotificationSubscription:
    name: str
    description: str
    notification_type: int
    notification_id: int
    edit_url: str = ""
    state_value: int = 0
    is_subscribed: bool = False
    num_recipients: int = 0
    is_read_only: bool = False
    can_be_deleted: bool = False
    can_be_paused: bool = False

    def to_xml(self, *, subscribed: bool | None = None) -> str:
        sub_flag = self.is_subscribed if subscribed is None else subscribed
        esc = lambda s: _xml_escape(s, {'"': "&quot;", "'": "&apos;"})
        return (
            f'<nsi n="{esc(self.name)}" d="{esc(self.description)}" '
            f'nt="{self.notification_type}" ni="{self.notification_id}" '
            f'eu="{esc(self.edit_url)}" nst="{self.state_value}" '
            f's="{str(sub_flag).lower()}" nr="{self.num_recipients}" '
            f'ro="{str(self.is_read_only).lower()}" '
            f'cbd="{str(self.can_be_deleted).lower()}" '
            f'cbp="{str(self.can_be_paused).lower()}"/>'
        )


@dataclass
class PushNotificationSettings:
    subscribed_to_push: bool
    push_paused: bool
    notifications_paused_bits: int
    subscriptions: list[NotificationSubscription] = field(default_factory=list)


@dataclass
class LiveVideoStream:
    mac: str
    stream_id: int
    resolution: str
    downstream_audio_volume: float
    protocol: StreamProtocol
    srtp: SrtpEndpoint | None = None
    webrtc: WebRtcEndpoint | None = None
    rtsp: RtspEndpoint | None = None


def load_dotenv(path: Path | None = None) -> None:
    """Minimal .env loader (does not overwrite existing environment variables)."""
    candidates = [path] if path else [Path(".env")]
    for env_path in candidates:
        if not env_path or not env_path.is_file():
            continue
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            os.environ.setdefault(key, val)


def _parse_bool(val: str | None, default: bool = False) -> bool:
    if val is None or val == "":
        return default
    return val.strip().lower() in ("true", "1", "yes")


def _parse_int(val: str | None, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(val.strip())
    except ValueError:
        return default


def _parse_float(val: str | None, default: float = 1.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val.strip())
    except ValueError:
        return default


def _b64_to_hex(b64_str: str) -> str:
    if not b64_str:
        return ""
    return base64.b64decode(b64_str).hex()


_SENSITIVE_KEYS = frozenset(
    {
        "Password",
        "SessionToken",
        "SeamlessLoginToken",
        "TwoFactorId",
        "Haiku",
        "DevicePushToken",
    }
)


class MwsClient:
    """Client for Alarm.com's Mobile Web Services XML endpoint."""

    def __init__(
        self,
        *,
        state_path: Path,
        username: str = "",
        password: str = "",
        haiku: str = "",
        two_factor_id: str = "",
        endpoint: str = MWS_ENDPOINT,
        timeout: float = 30.0,
    ) -> None:
        self.state_path = state_path
        self.state = SessionState.load(state_path)
        self.username = username
        self.password = password
        self.endpoint = endpoint
        self.timeout = timeout

        if haiku:
            self.state.haiku = haiku
        if two_factor_id:
            self.state.two_factor_id = two_factor_id

    def _formatted_two_factor_id(self) -> str:
        tfa = self.state.two_factor_id.strip()
        if not tfa:
            return f"{self.state.mobile_device_uid}:"
        if ":" in tfa:
            return tfa
        return f"{self.state.mobile_device_uid}:{tfa}"

    def _base_device_params(self) -> dict[str, str]:
        return {
            "UseNewSessionManager": "true",
            "MobileDeviceUid": self.state.mobile_device_uid,
            "MobileDeviceOsVersion": "34",
            "MobileManufacturer": "Google",
            "MobileDeviceModel": "Pixel 8",
            "MobileDeviceType": str(DEFAULT_DEVICE_TYPE),
            "ApplicationBuildNumber": str(DEFAULT_BUILD_NUMBER),
            "Culture": "en-US",
            "Haiku": self.state.haiku,
            "TwoFactorId": self._formatted_two_factor_id(),
            "BuildString": DEFAULT_BUILD_STRING,
            "IncludeAlarmModeEventsFilter": "false",
            "ui-preferences": "00",
        }

    def _token_params(self) -> dict[str, str]:
        params = {
            "CustomerId": str(self.state.customer_id),
            "SessionToken": self.state.session_token,
            "TwoFactorId": self._formatted_two_factor_id(),
            "UseNewSessionManager": "true",
            "ForceServerError": "false",
            "MobileDeviceUid": self.state.mobile_device_uid,
            "ApplicationBuildNumber": str(DEFAULT_BUILD_NUMBER),
            "Haiku": self.state.haiku,
            "IncludeAlarmModeEventsFilter": "false",
        }
        if self.state.seamless_login_token:
            params.update(
                {
                    "SeamlessLoginToken": self.state.seamless_login_token,
                    "MobileDeviceOsVersion": "34",
                    "MobileDeviceModel": "Pixel 8",
                    "Culture": "en-US",
                    "MobileBuildString": DEFAULT_BUILD_STRING,
                    "MobileManufacturer": "Google",
                    "SuppressTwoFactorCodeIfNecessary": "false",
                }
            )
        return params

    def _post(self, action: str, params: dict[str, str]) -> ET.Element:
        if not self.state.haiku:
            raise MwsError(
                "ALARM_HAIKU is not set (and not present in state.json). "
                "Run `python3 -m skybell extract-haiku <alarm.apkm>` to extract it from "
                "the official Alarm.com Android APK and add it to .env. See DEPLOY.md."
            )
        payload = dict(params)
        payload["Action"] = action
        if log.isEnabledFor(logging.DEBUG):
            redacted = {
                k: ("***" if k in _SENSITIVE_KEYS and v else v)
                for k, v in payload.items()
            }
            log.debug("MWS POST %s params=%s", action, redacted)

        encoded = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint,
            data=encoded,
            method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": f"AlarmMobile/{DEFAULT_BUILD_STRING} (Android 14)",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:500]
            raise MwsError(f"MWS HTTP {exc.code} on {action}: {body}") from exc
        except urllib.error.URLError as exc:
            raise MwsError(f"MWS network error on {action}: {exc}") from exc

        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)

        try:
            root = ET.fromstring(raw)
        except ET.ParseError as exc:
            snippet = raw.decode("utf-8", errors="replace")[:400]
            raise MwsError(f"Invalid XML response from {action}: {snippet}") from exc

        log.debug("MWS %s root=<%s> attrs=%s", action, root.tag, _redact_attrs(root.attrib))
        return root

    def _check_mws_response(self, root: ET.Element, action: str) -> None:
        # Check inline seamless login refresh (<sld>) if present
        sld = root.find("sld")
        if sld is not None:
            new_token = sld.attrib.get("st")
            if new_token:
                self.state.session_token = new_token
                self.state.save(self.state_path)
                log.info("Refreshed SessionToken from inline <sld> response")

        ts = _parse_int(root.attrib.get("ts"), default=0)
        if ts == 3:
            raise MwsTokenExpiredError(
                f"MWS session token expired (ts=3) on {action}"
            )
        if ts == 2:
            raise MwsError(f"Insufficient permissions (ts=2) on {action}")

        em = root.attrib.get("em", "")
        success = _parse_bool(root.attrib.get("s"), default=True)
        if not success and em:
            raise MwsError(f"MWS {action} failed: {em}")

    def login(self, username: str | None = None, password: str | None = None) -> SessionState:
        """Authenticate via UberLoginNew and persist session state."""
        user = username if username is not None else self.username
        pwd = password if password is not None else self.password
        if not user or not pwd:
            raise MwsAuthError("Username and password are required to log in.")

        params = self._base_device_params()
        params.update(
            {
                "Username": user,
                "Password": pwd,
                "RememberMe": "true",
                "IncludeDealerBranding": "false",
                "IncludePushSettings": "false",
                "IncludeDashboard": "false",
                "DashboardFeaturesToExclude": "",
                "IncludeRealTimeUpdates": "false",
                "ForceLoadSafetyButton": "false",
            }
        )

        root = self._post("UberLoginNew", params)
        login_result = _parse_int(root.attrib.get("lr"), default=2)
        cvs = _parse_int(root.attrib.get("cvs"), default=0)
        session_token = root.attrib.get("st", "")
        seamless_token = root.attrib.get("slt", "")
        default_customer_id = _parse_int(root.attrib.get("dcid"), default=-1)
        login_id = _parse_int(root.attrib.get("lid"), default=-1)
        setup_url = root.attrib.get("asu", "")
        two_factor_status = _parse_int(root.attrib.get("tfs"), default=0)

        log.debug(
            "UberLoginNew lr=%s cvs=%s dcid=%s lid=%s tfs=%s has_st=%s has_slt=%s has_asu=%s",
            login_result,
            cvs,
            default_customer_id,
            login_id,
            two_factor_status,
            bool(session_token),
            bool(seamless_token),
            bool(setup_url),
        )

        if cvs == 2:
            raise MwsAuthError(
                "Alarm.com rejected client build version (cvs=2); update DEFAULT_BUILD_NUMBER."
            )

        if login_result == 1:
            raise MwsAuthError("Invalid username or password (lr=1).", login_result=1)
        if login_result == 4:
            raise MwsAuthError("Account locked or disabled (lr=4).", login_result=4)
        if login_result == 9 or (login_result != 0 and setup_url):
            raise MwsAuthError(
                "Two-factor authentication or account setup is required "
                f"(lr={login_result}). Provide ALARM_TWO_FACTOR_ID "
                "(the 'twoFactorAuthenticationId' cookie from a trusted Alarm.com browser session).",
                login_result=login_result,
                two_factor_required=True,
                setup_url=setup_url or None,
            )
        if login_result != 0 or not session_token:
            raise MwsAuthError(
                f"Login failed (lr={login_result}, cvs={cvs}, root=<{root.tag}>, "
                f"attrs={_redact_attrs(root.attrib)}).",
                login_result=login_result,
            )

        self.state.session_token = session_token
        if seamless_token:
            self.state.seamless_login_token = seamless_token
        if default_customer_id != -1:
            self.state.customer_id = default_customer_id
        if login_id != -1:
            self.state.login_id = login_id
        self.state.save(self.state_path)
        return self.state

    def ensure_authenticated(self) -> None:
        if self.state.session_token and self.state.customer_id > 0:
            return
        self.login()

    def _authenticated_post(self, action: str, extra_params: dict[str, str]) -> ET.Element:
        self.ensure_authenticated()
        for attempt in range(2):
            params = self._token_params()
            params.update(extra_params)
            root = self._post(action, params)
            try:
                self._check_mws_response(root, action)
                return root
            except MwsTokenExpiredError:
                if attempt == 0 and self.username and self.password:
                    log.info("Session expired; re-authenticating via UberLoginNew...")
                    self.login()
                    continue
                raise
        raise MwsError(f"Failed to execute {action} after re-authentication")

    def get_doorbell_cameras(
        self, *, max_width: int = 1920, max_height: int = 1080
    ) -> list[DoorbellCamera]:
        """List doorbell cameras via GetDoorbellCameraList."""
        root = self._authenticated_post(
            "GetDoorbellCameraList",
            {"MaxWidth": str(max_width), "MaxHeight": str(max_height)},
        )
        cameras: list[DoorbellCamera] = []
        dcl = root.find("dcl")
        if dcl is None:
            return cameras
        for cli in dcl.findall("cli"):
            a = cli.attrib
            proto_val = _parse_int(a.get("StreamProtocol"), default=0)
            try:
                proto = StreamProtocol(proto_val)
            except ValueError:
                proto = StreamProtocol.UNKNOWN
            cameras.append(
                DoorbellCamera(
                    device_id=_parse_int(a.get("did"), default=-1),
                    name=a.get("cd", ""),
                    model=a.get("model", ""),
                    model_display=a.get("modelForDisplay", ""),
                    mac=a.get("ma", ""),
                    firmware=a.get("Firmware", ""),
                    stream_connection_type=_parse_int(a.get("sct"), default=0),
                    stream_protocol=proto,
                    supports_webrtc=_parse_bool(a.get("SupportsWebRTC"), False),
                    supports_rtsp=_parse_bool(a.get("srt"), True),
                    supports_downstream_audio=_parse_bool(a.get("sdsa"), False),
                    supports_upstream_audio=_parse_bool(a.get("susa"), False),
                    supports_full_duplex=_parse_bool(a.get("sfd"), False),
                    is_doorbell=_parse_bool(a.get("idc"), False),
                )
            )
        return cameras

    def get_live_video_stream(
        self,
        device_id: int,
        *,
        for_device: LiveVideoDeviceType = LiveVideoDeviceType.DOORBELL,
    ) -> LiveVideoStream:
        """Request live video stream parameters via GetLiveVideoStream."""
        root = self._authenticated_post(
            "GetLiveVideoStream",
            {
                "DeviceId": str(device_id),
                "ForDevice": str(int(for_device)),
            },
        )
        if _parse_bool(root.attrib.get("he"), False):
            err = root.attrib.get("e", "Unknown live stream error")
            raise MwsError(f"GetLiveVideoStream returned error: {err}")

        vsel = root.find("vsel")
        vsei = vsel.find("vsei") if vsel is not None else None
        if vsei is None:
            raise MwsError("GetLiveVideoStream response missing <vsel><vsei> endpoint")

        st_val = _parse_int(vsei.attrib.get("st"), default=-1)
        try:
            protocol = StreamProtocol(st_val)
        except ValueError:
            protocol = StreamProtocol.UNKNOWN

        srtp_ep: SrtpEndpoint | None = None
        webrtc_ep: WebRtcEndpoint | None = None
        rtsp_ep: RtspEndpoint | None = None

        srtp_el = vsei.find("srtp")
        if srtp_el is not None:
            sa = srtp_el.attrib
            vck = sa.get("vck", "")
            ack = sa.get("ack", "")
            srtp_ep = SrtpEndpoint(
                video_host=sa.get("vip", ""),
                video_port=_parse_int(sa.get("vp"), 5004),
                video_key_b64=vck,
                video_key_hex=_b64_to_hex(vck),
                video_cipher=sa.get("vcc", "AES_CM_128"),
                video_auth=sa.get("vca", "HMAC_SHA1_80"),
                audio_host=sa.get("aip", ""),
                audio_port=_parse_int(sa.get("ap"), 5006),
                audio_key_b64=ack,
                audio_key_hex=_b64_to_hex(ack),
                audio_cipher=sa.get("acc", "AES_CM_128"),
                audio_auth=sa.get("aca", "HMAC_SHA1_80"),
                audio_channels=_parse_int(sa.get("ac"), 1),
                outgoing_audio_ssrc=_parse_int(sa.get("oassrc"), 3735928559),
                incoming_audio_ssrc=_parse_int(sa.get("iassrc"), 3405692433),
                incoming_video_ssrc=_parse_int(sa.get("ivssrc"), 3405692433),
                sdp=sa.get("sdp", ""),
            )

        webrtc_el = vsei.find("webrtc")
        if webrtc_el is not None:
            wa = webrtc_el.attrib
            webrtc_ep = WebRtcEndpoint(
                signaling_server_url=wa.get("SignalingServerUrl", ""),
                signaling_server_token=wa.get("SignalingServerToken", ""),
                camera_auth_token=wa.get("CameraAuthToken", ""),
                half_duplex_reenable_audio_delay_ms=_parse_int(
                    wa.get("HalfDuplexReenableAudioDelayInMs"), 0
                ),
                max_load_time_seconds=_parse_int(wa.get("MaxLoadTimeSeconds"), -1),
            )

        rtsp_el = vsei.find("rtsp")
        if rtsp_el is not None:
            ra = rtsp_el.attrib
            rtsp_ep = RtspEndpoint(
                rtsp_url=ra.get("rtspurl", ""),
                supports_downstream_audio=_parse_bool(ra.get("csda"), False),
                buffer_ms=_parse_int(ra.get("bfmrs"), 200),
            )

        return LiveVideoStream(
            mac=root.attrib.get("ma", ""),
            stream_id=_parse_int(root.attrib.get("StreamId"), 1),
            resolution=root.attrib.get("Resolution", ""),
            downstream_audio_volume=_parse_float(root.attrib.get("duav"), 1.0),
            protocol=protocol,
            srtp=srtp_ep,
            webrtc=webrtc_ep,
            rtsp=rtsp_ep,
        )

    def end_live_stream(
        self,
        device_id: int,
        *,
        for_device: LiveVideoDeviceType = LiveVideoDeviceType.DOORBELL,
    ) -> None:
        """Close the active live stream relay session via EndLiveStream."""
        self._authenticated_post(
            "EndLiveStream",
            {
                "DeviceId": str(device_id),
                "ForDevice": str(int(for_device)),
            },
        )

    @staticmethod
    def _parse_push_notification_settings(root: ET.Element) -> PushNotificationSettings:
        subs: list[NotificationSubscription] = []
        nssl = root.find("nssl")
        if nssl is not None:
            for item in nssl.findall("nsi"):
                a = item.attrib
                subs.append(
                    NotificationSubscription(
                        name=a.get("n", ""),
                        description=a.get("d", ""),
                        notification_type=_parse_int(a.get("nt"), -1),
                        notification_id=_parse_int(a.get("ni"), -1),
                        edit_url=a.get("eu", ""),
                        state_value=_parse_int(a.get("nst"), 0),
                        is_subscribed=_parse_bool(a.get("s"), False),
                        num_recipients=_parse_int(a.get("nr"), 0),
                        is_read_only=_parse_bool(a.get("ro"), False),
                        can_be_deleted=_parse_bool(a.get("cbd"), False),
                        can_be_paused=_parse_bool(a.get("cbp"), False),
                    )
                )
        return PushNotificationSettings(
            subscribed_to_push=_parse_bool(root.attrib.get("stpn"), False),
            push_paused=_parse_bool(root.attrib.get("pnp"), False),
            notifications_paused_bits=_parse_int(root.attrib.get("npb"), 0),
            subscriptions=subs,
        )

    def get_push_notification_settings(
        self,
        *,
        get_updated: bool = True,
    ) -> PushNotificationSettings:
        """Fetch push device subscription status and available notification rules."""
        root = self._authenticated_post(
            "GetPushNotificationSettings",
            {"GetUpdatedNotifications": str(get_updated).lower()},
        )
        return self._parse_push_notification_settings(root)

    def subscribe_push_device(
        self,
        fcm_token: str,
        *,
        contact_description: str = "Home Assistant SkyBell",
        turn_on: bool = True,
        get_updated: bool = True,
    ) -> PushNotificationSettings:
        """Register or toggle this virtual device's FCM push token with Alarm.com."""
        params: dict[str, str] = {
            "TurnOn": str(turn_on).lower(),
            "GetUpdatedNotifications": str(get_updated).lower(),
        }
        if fcm_token:
            params["DevicePushToken"] = fcm_token
        if contact_description:
            params["ContactDescription"] = contact_description
        root = self._authenticated_post("UberSubscribeToPushNotifications", params)
        return self._parse_push_notification_settings(root)

    def update_push_device_token(self, fcm_token: str) -> PushNotificationSettings:
        """Refresh this virtual device's FCM push token with Alarm.com."""
        root = self._authenticated_post(
            "UberUpdatePushDeviceToken",
            {
                "GetUpdatedNotifications": "false",
                "DevicePushToken": fcm_token,
            },
        )
        return self._parse_push_notification_settings(root)

    def subscribe_notifications(
        self,
        *,
        to_subscribe: list[NotificationSubscription] | None = None,
        to_unsubscribe: list[NotificationSubscription] | None = None,
    ) -> None:
        """Subscribe or unsubscribe this push device from specific Alarm.com rules."""
        sub_xml = "".join(item.to_xml(subscribed=True) for item in (to_subscribe or []))
        unsub_xml = "".join(item.to_xml(subscribed=False) for item in (to_unsubscribe or []))
        self._authenticated_post(
            "SubscribeToNotifications",
            {
                "NotificationSubscriptionsList": f"<nss><nssl>{sub_xml}</nssl></nss>",
                "NotificationUnsubscriptionsList": f"<nss><nssl>{unsub_xml}</nssl></nss>",
            },
        )


def _redact_attrs(attrs: dict[str, Any]) -> dict[str, Any]:
    secret_attr_keys = {"st", "slt", "vck", "ack", "SignalingServerToken", "CameraAuthToken"}
    return {
        k: ("***" if k in secret_attr_keys and v else v)
        for k, v in attrs.items()
    }
