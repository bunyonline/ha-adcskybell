"""CLI entry point for the Alarm.com SkyBell bridge."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import re
import signal
import sys
import threading
from pathlib import Path

from .apk_extract import (
    ApkExtractError,
    FirebaseConfig,
    extract_apk_config,
    extract_haiku_from_apk,
)
from .backchannel import (
    DEFAULT_BACKCHANNEL_SOCK,
    forward_stdin_to_backchannel,
    send_test_tone_to_backchannel,
)
from .fcm import (
    AlarmPushEvent,
    FcmCredentials,
    FcmError,
    McsClient,
    register_fcm_credentials,
)
from .ha_notify import MqttDiscoveryPublisher, WebhookPublisher, parse_mqtt_url
from .mws import (
    LiveVideoDeviceType,
    MwsAuthError,
    MwsClient,
    MwsError,
    NotificationSubscription,
    NotificationType,
    SessionState,
    StreamProtocol,
    load_dotenv,
)
from .prewarm import DEFAULT_PREWARM_URL, PersistentStreamKeeper, StreamPrewarmer
from .srtp_pipeline import run_srtp_stream
from .stream_lock import (
    DEFAULT_LOCK_ACQUIRE_TIMEOUT_SECONDS,
    DEFAULT_MAX_SESSION_SECONDS,
    DEFAULT_REOPEN_COOLDOWN_SECONDS,
    StreamLockTimeoutError,
    StreamSessionLock,
)


def _default_state_path() -> Path:
    return Path(os.environ.get("SKYBELL_STATE_FILE", "data/state.json"))


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _build_client(args: argparse.Namespace) -> MwsClient:
    return MwsClient(
        state_path=Path(args.state),
        username=os.environ.get("ALARM_USERNAME", ""),
        password=os.environ.get("ALARM_PASSWORD", ""),
        haiku=os.environ.get("ALARM_HAIKU", ""),
        two_factor_id=os.environ.get("ALARM_TWO_FACTOR_ID", ""),
    )


def cmd_login(args: argparse.Namespace) -> int:
    client = _build_client(args)
    username = args.username or client.username or input("Alarm.com / Telus username: ").strip()
    password = args.password or client.password or getpass.getpass("Password: ")
    if args.two_factor_id:
        client.state.two_factor_id = args.two_factor_id
    if args.haiku:
        client.state.haiku = args.haiku

    state = client.login(username=username, password=password)
    print(
        f"Login succeeded! CustomerId={state.customer_id}, "
        f"LoginId={state.login_id}, state saved to {client.state_path}"
    )
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    client = _build_client(args)
    cameras = client.get_doorbell_cameras()
    if not cameras:
        print("No doorbell cameras found on this account.")
        return 0
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "device_id": c.device_id,
                        "name": c.name,
                        "model": c.model,
                        "model_display": c.model_display,
                        "mac": c.mac,
                        "firmware": c.firmware,
                        "stream_connection_type": c.stream_connection_type,
                        "stream_protocol": c.stream_protocol.name,
                        "supports_webrtc": c.supports_webrtc,
                        "supports_rtsp": c.supports_rtsp,
                        "supports_downstream_audio": c.supports_downstream_audio,
                        "supports_upstream_audio": c.supports_upstream_audio,
                        "supports_full_duplex": c.supports_full_duplex,
                    }
                    for c in cameras
                ],
                indent=2,
            )
        )
        return 0

    for cam in cameras:
        print(
            f"- DeviceId={cam.device_id}  Name={cam.name!r}  "
            f"Model={cam.model} ({cam.model_display})  MAC={cam.mac}  "
            f"FW={cam.firmware}  SCT={cam.stream_connection_type}  "
            f"Proto={cam.stream_protocol.name}  "
            f"WebRTC={cam.supports_webrtc}  AudioDown={cam.supports_downstream_audio}"
        )
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    client = _build_client(args)
    device_id = args.device_id
    if device_id is None:
        cameras = client.get_doorbell_cameras()
        if not cameras:
            print("No doorbell cameras found.", file=sys.stderr)
            return 1
        device_id = cameras[0].device_id
        print(f"Auto-selected doorbell DeviceId={device_id} ({cameras[0].name} / {cameras[0].model})")

    for_device = LiveVideoDeviceType(args.for_device)
    stream = client.get_live_video_stream(device_id, for_device=for_device)
    try:
        summary: dict[str, object] = {
            "device_id": device_id,
            "mac": stream.mac,
            "stream_id": stream.stream_id,
            "resolution": stream.resolution,
            "protocol": stream.protocol.name,
            "protocol_id": int(stream.protocol),
            "downstream_audio_volume": stream.downstream_audio_volume,
        }
        if stream.srtp:
            s = stream.srtp
            summary["srtp"] = {
                "video_host": s.video_host,
                "video_port": s.video_port,
                "video_key_bytes": len(s.video_key_hex) // 2,
                "video_cipher": s.video_cipher,
                "video_auth": s.video_auth,
                "audio_host": s.audio_host,
                "audio_port": s.audio_port,
                "audio_key_bytes": len(s.audio_key_hex) // 2,
                "audio_cipher": s.audio_cipher,
                "audio_auth": s.audio_auth,
                "audio_channels": s.audio_channels,
                "incoming_video_ssrc": s.incoming_video_ssrc,
                "incoming_audio_ssrc": s.incoming_audio_ssrc,
                "outgoing_audio_ssrc": s.outgoing_audio_ssrc,
                "sdp": re.sub(r"inline:\S+", "inline:***", s.sdp),
            }
        if stream.webrtc:
            w = stream.webrtc
            summary["webrtc"] = {
                "signaling_server_url": w.signaling_server_url,
                "has_signaling_token": bool(w.signaling_server_token),
                "has_camera_auth_token": bool(w.camera_auth_token),
                "max_load_time_seconds": w.max_load_time_seconds,
            }
        if stream.rtsp:
            r = stream.rtsp
            summary["rtsp"] = {
                "has_url": bool(r.rtsp_url),
                "supports_downstream_audio": r.supports_downstream_audio,
                "buffer_ms": r.buffer_ms,
            }
        print(json.dumps(summary, indent=2))
    finally:
        try:
            client.end_live_stream(device_id, for_device=for_device)
            print("Sent EndLiveStream cleanly.", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"Warning: EndLiveStream failed: {exc}", file=sys.stderr)
    return 0


def _thermal_protection_enabled() -> bool:
    return _env_bool("SKYBELL_THERMAL_PROTECTION", default=True)


def _resolve_thermal_seconds(
    cli_value: float | None,
    env_name: str,
    default_seconds: float,
) -> float:
    if cli_value is not None:
        return max(0.0, float(cli_value))
    if not _thermal_protection_enabled():
        return 0.0
    raw = os.environ.get(env_name, "").strip()
    return max(0.0, float(raw) if raw else default_seconds)


def _resolve_max_session_seconds(cli_duration: float | None) -> float | None:
    val = _resolve_thermal_seconds(
        cli_duration, "SKYBELL_MAX_SESSION_SECONDS", DEFAULT_MAX_SESSION_SECONDS
    )
    return val if val > 0 else None


def _resolve_reopen_cooldown_seconds(cli_cooldown: float | None) -> float:
    if cli_cooldown is not None:
        return max(0.0, float(cli_cooldown))
    raw = os.environ.get("SKYBELL_REOPEN_COOLDOWN_SECONDS", "").strip()
    return max(0.0, float(raw) if raw else DEFAULT_REOPEN_COOLDOWN_SECONDS)


def cmd_stream(args: argparse.Namespace) -> int:
    logger = logging.getLogger(__name__)
    client = _build_client(args)
    device_id = args.device_id
    if device_id is None:
        env_id = os.environ.get("SKYBELL_DEVICE_ID", "").strip()
        if env_id:
            device_id = int(env_id)
        else:
            cameras = client.get_doorbell_cameras()
            if not cameras:
                print("No doorbell cameras found.", file=sys.stderr)
                return 1
            device_id = cameras[0].device_id
            logger.info(
                "Auto-selected doorbell DeviceId=%d (%s / %s)",
                device_id,
                cameras[0].name,
                cameras[0].model,
            )

    for_device = LiveVideoDeviceType(args.for_device)
    max_duration = _resolve_max_session_seconds(args.duration)
    reopen_cooldown = _resolve_reopen_cooldown_seconds(args.reopen_cooldown)
    raw_lock_timeout = os.environ.get("SKYBELL_LOCK_TIMEOUT_SECONDS", "").strip()
    lock_timeout = (
        float(raw_lock_timeout) if raw_lock_timeout else DEFAULT_LOCK_ACQUIRE_TIMEOUT_SECONDS
    )

    session_lock = StreamSessionLock(
        device_id,
        reopen_cooldown_seconds=reopen_cooldown,
        acquire_timeout_seconds=lock_timeout,
    )
    session_lock.acquire()
    stream_opened = False
    ended = False

    def cleanup() -> None:
        nonlocal ended
        if ended or not stream_opened:
            return
        ended = True
        try:
            client.end_live_stream(device_id, for_device=for_device)
            logger.info("Sent EndLiveStream for DeviceId=%d", device_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("EndLiveStream failed: %s", exc)
        finally:
            session_lock.mark_closed()

    try:
        logger.info(
            "Opening stream for DeviceId=%d (max_session=%s, reopen_cooldown=%.1fs)",
            device_id,
            f"{max_duration:.0f}s" if max_duration is not None else "disabled",
            reopen_cooldown,
        )
        stream = client.get_live_video_stream(device_id, for_device=for_device)
        stream_opened = True

        if stream.protocol != StreamProtocol.SRTP or stream.srtp is None:
            cleanup()
            print(
                f"Doorbell returned protocol {stream.protocol.name}, which is not SRTP.",
                file=sys.stderr,
            )
            return 1

        backchannel_sock = (
            args.backchannel_sock
            if args.backchannel_sock is not None
            else os.environ.get("SKYBELL_BACKCHANNEL_SOCK", "").strip() or None
        )

        return run_srtp_stream(
            stream.srtp,
            enable_audio=not args.video_only,
            audio_channels_override=args.audio_channels,
            base_port=args.base_port,
            bind_address=args.bind_address,
            output_path=args.output,
            timeout_seconds=args.timeout,
            max_duration_seconds=max_duration,
            backend=args.backend,
            backchannel_sock=backchannel_sock,
            talk_gain=args.talk_gain,
            duck_on_talk=args.duck_on_talk,
            talk_keepalive_silence=args.talk_keepalive_silence,
            on_stop=cleanup,
        )
    finally:
        cleanup()
        session_lock.release(record_close=stream_opened)


def cmd_talk(args: argparse.Namespace) -> int:
    sock_path = (
        args.sock
        or os.environ.get("SKYBELL_BACKCHANNEL_SOCK", "").strip()
        or DEFAULT_BACKCHANNEL_SOCK
    )
    if args.test_tone:
        return send_test_tone_to_backchannel(
            sock_path,
            duration_seconds=args.tone_duration,
            freq_hz=args.tone_freq,
            amplitude=args.tone_amplitude,
            connect_timeout=args.connect_timeout,
        )
    return forward_stdin_to_backchannel(
        sock_path,
        connect_timeout=args.connect_timeout,
    )


def cmd_extract_haiku(args: argparse.Namespace) -> int:
    if args.save:
        apk_cfg = extract_apk_config(args.apk_path)
        client = _build_client(args)
        client.state.haiku = apk_cfg.haiku
        fb = apk_cfg.firebase
        fcm_state = dict(client.state.fcm) if isinstance(client.state.fcm, dict) else {}
        fcm_state["firebase"] = {
            "api_key": fb.api_key,
            "app_id": fb.app_id,
            "gcm_sender_id": fb.gcm_sender_id,
            "project_id": fb.project_id,
            "cert_sha1": fb.cert_sha1,
            "package_name": fb.package_name,
        }
        client.state.fcm = fcm_state
        client.state.save(client.state_path)
        print(
            f"Extracted ALARM_HAIKU ({len(apk_cfg.haiku)} chars) and Firebase FCM config "
            f"into {client.state_path}"
        )
        return 0
    haiku = extract_haiku_from_apk(args.apk_path)
    print(f"ALARM_HAIKU={haiku}")
    return 0


def _firebase_config_from_state(client: MwsClient, apk_path: str = "") -> FirebaseConfig:
    raw_fb = (client.state.fcm or {}).get("firebase") if isinstance(client.state.fcm, dict) else None
    if isinstance(raw_fb, dict) and all(
        raw_fb.get(k) for k in ("api_key", "app_id", "gcm_sender_id", "project_id", "cert_sha1")
    ):
        return FirebaseConfig(
            api_key=str(raw_fb["api_key"]),
            app_id=str(raw_fb["app_id"]),
            gcm_sender_id=str(raw_fb["gcm_sender_id"]),
            project_id=str(raw_fb["project_id"]),
            cert_sha1=str(raw_fb["cert_sha1"]),
            package_name=str(raw_fb.get("package_name") or "com.alarm.alarmmobile.android"),
        )
    if apk_path:
        apk_cfg = extract_apk_config(apk_path)
        fb = apk_cfg.firebase
        fcm_state = dict(client.state.fcm) if isinstance(client.state.fcm, dict) else {}
        fcm_state["firebase"] = {
            "api_key": fb.api_key,
            "app_id": fb.app_id,
            "gcm_sender_id": fb.gcm_sender_id,
            "project_id": fb.project_id,
            "cert_sha1": fb.cert_sha1,
            "package_name": fb.package_name,
        }
        if not client.state.haiku:
            client.state.haiku = apk_cfg.haiku
        client.state.fcm = fcm_state
        client.state.save(client.state_path)
        return fb
    raise ApkExtractError(
        "Firebase FCM config is not in state.json yet. Run "
        "`python3 -m skybell extract-haiku <alarm.apkm> --save` first (or pass --apk-path)."
    )


def _select_rules_to_subscribe(
    subscriptions: list[NotificationSubscription],
    mode: str,
) -> list[NotificationSubscription]:
    if mode == "none":
        return []
    selected: list[NotificationSubscription] = []
    for sub in subscriptions:
        if sub.is_subscribed or sub.notification_id <= 0:
            continue
        if mode == "all":
            selected.append(sub)
        elif mode == "doorbell":
            text = f"{sub.name} {sub.description}".lower()
            if sub.notification_type == int(NotificationType.DOORBELL_CALL) or any(
                kw in text for kw in ("doorbell", "skybell", "video doorbell")
            ):
                selected.append(sub)
    return selected


def cmd_notifications(args: argparse.Namespace) -> int:
    client = _build_client(args)
    settings = client.get_push_notification_settings()
    if args.json:
        print(
            json.dumps(
                {
                    "subscribed_to_push": settings.subscribed_to_push,
                    "push_paused": settings.push_paused,
                    "subscriptions": [
                        {
                            "notification_id": s.notification_id,
                            "notification_type": s.notification_type,
                            "name": s.name,
                            "description": s.description,
                            "is_subscribed": s.is_subscribed,
                            "num_recipients": s.num_recipients,
                        }
                        for s in settings.subscriptions
                    ],
                },
                indent=2,
            )
        )
        return 0

    print(
        f"Push enabled for this bridge device: {settings.subscribed_to_push} "
        f"(paused={settings.push_paused})"
    )
    for sub in settings.subscriptions:
        mark = "[x]" if sub.is_subscribed else "[ ]"
        print(
            f"  {mark} id={sub.notification_id} type={sub.notification_type} "
            f"name={sub.name!r} desc={sub.description!r}"
        )
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    logger = logging.getLogger(__name__)
    client = _build_client(args)
    firebase_cfg = _firebase_config_from_state(client, apk_path=args.apk_path)

    cameras = []
    try:
        cameras = client.get_doorbell_cameras()
    except MwsError as exc:
        logger.warning("Could not fetch doorbell camera list for discovery metadata: %s", exc)

    fcm_state = dict(client.state.fcm) if isinstance(client.state.fcm, dict) else {}
    creds = None if args.force_reregister else FcmCredentials.from_dict(fcm_state)
    fresh_token = False
    if creds is None:
        logger.info("Registering new headless Android FCM device with Google...")
        creds = register_fcm_credentials(firebase_cfg)
        fcm_state.update(creds.to_dict())
        client.state.fcm = fcm_state
        client.state.save(client.state_path)
        fresh_token = True
        logger.info("Registered FCM device cleanly (state saved to %s)", client.state_path)

    device_name = (
        args.device_name
        or os.environ.get("SKYBELL_PUSH_DEVICE_NAME", "").strip()
        or "Home Assistant SkyBell"
    )
    settings = client.get_push_notification_settings()
    if not settings.subscribed_to_push:
        logger.info("Registering push device %r with Alarm.com...", device_name)
        settings = client.subscribe_push_device(
            creds.fcm_token,
            contact_description=device_name,
            turn_on=True,
        )
    elif fresh_token:
        logger.info("Updating Alarm.com push device token...")
        settings = client.update_push_device_token(creds.fcm_token)

    subscribe_mode = (
        args.subscribe
        or os.environ.get("SKYBELL_PUSH_SUBSCRIBE", "").strip()
        or "doorbell"
    )
    to_sub = _select_rules_to_subscribe(settings.subscriptions, subscribe_mode)
    if to_sub:
        names = [s.name or str(s.notification_id) for s in to_sub]
        logger.info("Subscribing bridge push device to Alarm.com rule(s): %s", ", ".join(names))
        client.subscribe_notifications(to_subscribe=to_sub)

    mqtt_url = args.mqtt_url or os.environ.get("SKYBELL_MQTT_URL", "").strip()
    webhook_url = args.webhook_url or os.environ.get("SKYBELL_WEBHOOK_URL", "").strip()
    prewarm_url = args.prewarm_url or os.environ.get("SKYBELL_PREWARM_URL", "").strip()

    button_reset = (
        args.button_reset_seconds
        if args.button_reset_seconds is not None
        else float(os.environ.get("SKYBELL_BUTTON_RESET_SECONDS", "5"))
    )
    motion_reset = (
        args.motion_reset_seconds
        if args.motion_reset_seconds is not None
        else float(os.environ.get("SKYBELL_MOTION_RESET_SECONDS", "65"))
    )

    mqtt_pub: MqttDiscoveryPublisher | None = None
    if mqtt_url:
        mqtt_cfg = parse_mqtt_url(
            mqtt_url,
            username=args.mqtt_username or os.environ.get("SKYBELL_MQTT_USERNAME", ""),
            password=args.mqtt_password or os.environ.get("SKYBELL_MQTT_PASSWORD", ""),
            discovery_prefix=(
                args.mqtt_prefix
                or os.environ.get("SKYBELL_MQTT_DISCOVERY_PREFIX", "homeassistant")
            ),
            base_topic=(
                args.mqtt_topic
                or os.environ.get("SKYBELL_MQTT_BASE_TOPIC", "skybell")
            ),
        )
        mqtt_pub = MqttDiscoveryPublisher(
            mqtt_cfg,
            cameras=cameras,
            button_reset_seconds=button_reset,
            motion_reset_seconds=motion_reset,
        )
        mqtt_pub.start()

    webhook_pub: WebhookPublisher | None = None
    if webhook_url:
        webhook_pub = WebhookPublisher(webhook_url)
        logger.info("Webhook notifications enabled -> %s", webhook_url)

    prewarmer: StreamPrewarmer | None = None
    if _env_bool("SKYBELL_PERSISTENT_STREAM"):
        logger.info("SKYBELL_PERSISTENT_STREAM is enabled; skipping redundant motion/press pre-warming.")
    elif prewarm_url:
        raw_prewarm_sec = os.environ.get("SKYBELL_PREWARM_SECONDS", "").strip()
        prewarm_seconds = (
            args.prewarm_seconds
            if args.prewarm_seconds is not None
            else (float(raw_prewarm_sec) if raw_prewarm_sec else motion_reset)
        )
        prewarm_max_seconds = _resolve_thermal_seconds(
            args.prewarm_max_seconds, "SKYBELL_PREWARM_MAX_SECONDS", 180.0
        )
        prewarm_cooldown_seconds = _resolve_thermal_seconds(
            args.prewarm_cooldown_seconds, "SKYBELL_PREWARM_COOLDOWN_SECONDS", 120.0
        )
        raw_events = (
            args.prewarm_events
            or os.environ.get("SKYBELL_PREWARM_EVENTS", "").strip()
            or "motion,press"
        )
        trigger_events = tuple(e.strip().lower() for e in raw_events.split(",") if e.strip())
        prewarmer = StreamPrewarmer(
            prewarm_url,
            hold_seconds=prewarm_seconds,
            max_session_seconds=prewarm_max_seconds,
            cooldown_seconds=prewarm_cooldown_seconds,
            trigger_events=trigger_events,
            retry_delay_seconds=args.prewarm_retry_seconds,
        )
        logger.info(
            "Stream pre-warming enabled -> %s (events=%s, hold=%.0fs, max=%.0fs, cooldown=%.0fs)",
            prewarmer.safe_url,
            ",".join(sorted(prewarmer.trigger_events)),
            prewarmer.hold_seconds,
            prewarmer.max_session_seconds,
            prewarmer.cooldown_seconds,
        )

    if mqtt_pub is None and webhook_pub is None and prewarmer is None:
        logger.info(
            "Neither MQTT, Webhook, nor Pre-warm URL is configured; printing received events as JSON to stdout."
        )

    state_lock = threading.Lock()

    def _on_persistent_id(_pid: str) -> None:
        with state_lock:
            # Reload state.json first so we never clobber MWS tokens refreshed by `skybell stream`.
            latest = SessionState.load(client.state_path)
            cur = dict(latest.fcm) if isinstance(latest.fcm, dict) else {}
            cur.update(creds.to_dict())
            latest.fcm = cur
            latest.save(client.state_path)
            client.state.fcm = cur

    def _on_event(event: AlarmPushEvent) -> None:
        if args.print_raw:
            print(json.dumps({"persistent_id": event.persistent_id, "raw": event.raw_data}), file=sys.stderr, flush=True)
        if args.doorbell_only and event.kind not in ("press", "motion"):
            logger.debug("Ignoring non-doorbell event (kind=%s, event_type=%d)", event.kind, event.event_type_id)
            return
        if prewarmer is not None:
            prewarmer.trigger(event)
        if mqtt_pub is not None:
            mqtt_pub.publish_event(event)
        if webhook_pub is not None:
            webhook_pub.publish_event(event)
        if mqtt_pub is None and webhook_pub is None:
            print(json.dumps(event.to_payload()), flush=True)

    stop_event = threading.Event()

    def _handle_sig(signum: int, _frame: object) -> None:
        logger.info("Received signal %d; shutting down push listener...", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    mcs = McsClient(
        creds,
        on_event=_on_event,
        on_persistent_id=_on_persistent_id,
    )
    try:
        mcs.run_forever(stop_event)
    finally:
        if prewarmer is not None:
            prewarmer.close()
        if mqtt_pub is not None:
            mqtt_pub.close()
    return 0


def cmd_keepalive(args: argparse.Namespace) -> int:
    logger = logging.getLogger(__name__)
    url = (
        args.url
        or os.environ.get("SKYBELL_PERSISTENT_STREAM_URL", "").strip()
        or os.environ.get("SKYBELL_PREWARM_URL", "").strip()
        or DEFAULT_PREWARM_URL
    )
    retry_seconds = (
        args.retry_seconds
        if args.retry_seconds is not None
        else float(os.environ.get("SKYBELL_PERSISTENT_RETRY_SECONDS", "10"))
    )
    max_retry_seconds = (
        args.max_retry_seconds
        if args.max_retry_seconds is not None
        else float(os.environ.get("SKYBELL_PERSISTENT_MAX_RETRY_SECONDS", "60"))
    )
    cooldown_seconds = _resolve_thermal_seconds(
        args.cooldown_seconds, "SKYBELL_PERSISTENT_COOLDOWN_SECONDS", 120.0
    )
    keeper = PersistentStreamKeeper(
        url,
        startup_delay_seconds=args.startup_delay,
        retry_delay_seconds=retry_seconds,
        max_retry_delay_seconds=max_retry_seconds,
        cooldown_seconds=cooldown_seconds,
    )
    logger.info(
        "Starting persistent stream keeper -> %s (cooldown=%.0fs after healthy session, error_retry=%.0fs..%.0fs). "
        "Note: ADC-VDB105 thermally overheats under continuous streaming; event-driven pre-warming is recommended.",
        keeper.safe_url,
        keeper.cooldown_seconds,
        keeper.retry_delay_seconds,
        keeper.max_retry_delay_seconds,
    )

    stop_event = threading.Event()

    def _handle_sig(signum: int, _frame: object) -> None:
        logger.info("Received signal %d; stopping persistent stream keeper...", signum)
        stop_event.set()
        keeper.close_active()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)
    keeper.run_forever(stop_event)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="skybell",
        description="Headless Alarm.com SkyBell live-stream bridge for Home Assistant",
    )
    parser.add_argument(
        "--state",
        default=str(_default_state_path()),
        help="Path to persisted session state JSON (default: $SKYBELL_STATE_FILE or data/state.json)",
    )
    parser.add_argument(
        "--env-file",
        default=".env",
        help="Optional .env file to load (default: .env)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")

    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", help="Authenticate and save session state")
    p_login.add_argument("--username", default="", help="Alarm.com / Telus username")
    p_login.add_argument("--password", default="", help="Alarm.com / Telus password")
    p_login.add_argument("--two-factor-id", default="", help="Trusted device TwoFactorId cookie value")
    p_login.add_argument("--haiku", default="", help="MWS client Haiku parameter")
    p_login.set_defaults(func=cmd_login)

    p_list = sub.add_parser("list", help="List doorbell cameras on the account")
    p_list.add_argument("--json", action="store_true", help="Output JSON")
    p_list.set_defaults(func=cmd_list)

    p_probe = sub.add_parser(
        "probe",
        help="Request GetLiveVideoStream, print stream parameters (keys redacted), and EndLiveStream",
    )
    p_probe.add_argument("--device-id", type=int, default=None, help="Doorbell DeviceId (auto-picks first if omitted)")
    p_probe.add_argument(
        "--for-device",
        type=int,
        default=int(LiveVideoDeviceType.DOORBELL),
        help="LiveVideoDeviceType (0=DOORBELL, 2=WEB_RTC)",
    )
    p_probe.set_defaults(func=cmd_probe)

    p_stream = sub.add_parser(
        "stream",
        help="Stream live SkyBell SRTP video (+ 1-way audio) as MPEG-TS to stdout or a file",
    )
    p_stream.add_argument(
        "--device-id",
        type=int,
        default=None,
        help="Doorbell DeviceId (default: $SKYBELL_DEVICE_ID or first doorbell)",
    )
    p_stream.add_argument(
        "--for-device",
        type=int,
        default=int(LiveVideoDeviceType.DOORBELL),
        help="LiveVideoDeviceType (default: 0=DOORBELL)",
    )
    p_stream.add_argument(
        "--video-only",
        action="store_true",
        help="Disable 1-way audio and stream H.264 video only",
    )
    p_stream.add_argument(
        "--audio-channels",
        type=int,
        default=None,
        help="Override audio channel count (default: value from MWS/SDP)",
    )
    p_stream.add_argument(
        "--base-port",
        type=int,
        default=5004,
        help="Local base UDP port (uses base..base+3; default: 5004)",
    )
    p_stream.add_argument(
        "--bind-address",
        default="0.0.0.0",
        help="Local IPv4 bind address for UDP sockets (default: 0.0.0.0)",
    )
    p_stream.add_argument(
        "-o",
        "--output",
        default=None,
        help="Write MPEG-TS output to a file path instead of stdout",
    )
    p_stream.add_argument(
        "--timeout",
        type=int,
        default=15,
        help="Exit if no SRTP video packets arrive within N seconds (default: 15)",
    )
    p_stream.add_argument(
        "--duration",
        type=float,
        default=None,
        help="Max stream session duration in seconds (default: $SKYBELL_MAX_SESSION_SECONDS or 180; 0 disables cap)",
    )
    p_stream.add_argument(
        "--reopen-cooldown",
        type=float,
        default=None,
        help="Minimum settle seconds after the previous stream closed before reopening (default: $SKYBELL_REOPEN_COOLDOWN_SECONDS or 2.0)",
    )
    p_stream.add_argument(
        "--backend",
        choices=("auto", "gstreamer", "ffmpeg"),
        default="auto",
        help="SRTP media backend (default: auto; prefers GStreamer for S16LE audio)",
    )
    p_stream.add_argument(
        "--backchannel-sock",
        default=None,
        help=(
            "Unix socket path to accept raw S16LE 8 kHz PCM for 2-way SRTP talkback "
            "(default: $SKYBELL_BACKCHANNEL_SOCK; disabled if unset)"
        ),
    )
    p_stream.add_argument(
        "--talk-gain",
        type=float,
        default=1.0,
        help="Software gain multiplier for outbound 2-way talk audio (default: 1.0)",
    )
    p_stream.add_argument(
        "--duck-on-talk",
        action="store_true",
        help="Mute downstream listen-in audio while speaking (helps reduce echo on half-duplex doorbells)",
    )
    p_stream.add_argument(
        "--talk-keepalive-silence",
        action="store_true",
        help="Send encrypted 20 ms silence frames when idle on the talkback channel",
    )
    p_stream.set_defaults(func=cmd_stream)

    p_talk = sub.add_parser(
        "talk",
        help="Forward raw S16LE 8 kHz mono PCM from stdin (or a test tone) to an active stream's backchannel socket",
    )
    p_talk.add_argument(
        "--sock",
        default="",
        help=f"Unix socket path opened by `skybell stream --backchannel-sock` (default: $SKYBELL_BACKCHANNEL_SOCK or {DEFAULT_BACKCHANNEL_SOCK})",
    )
    p_talk.add_argument(
        "--connect-timeout",
        type=float,
        default=15.0,
        help="Seconds to wait for `skybell stream` to open the backchannel socket (default: 15.0)",
    )
    p_talk.add_argument(
        "--test-tone",
        action="store_true",
        help="Send a sine-wave test tone instead of reading stdin (useful for testing the doorbell speaker)",
    )
    p_talk.add_argument(
        "--tone-duration",
        type=float,
        default=2.0,
        help="Duration in seconds for --test-tone (default: 2.0)",
    )
    p_talk.add_argument(
        "--tone-freq",
        type=float,
        default=440.0,
        help="Frequency in Hz for --test-tone (default: 440.0)",
    )
    p_talk.add_argument(
        "--tone-amplitude",
        type=float,
        default=0.25,
        help="Amplitude 0.0..1.0 for --test-tone (default: 0.25)",
    )
    p_talk.set_defaults(func=cmd_talk)

    p_haiku = sub.add_parser(
        "extract-haiku",
        help="Extract ALARM_HAIKU (and with --save, Firebase FCM config) from an Alarm.com .apk/.apkm",
    )
    p_haiku.add_argument(
        "apk_path",
        help="Path to the downloaded Alarm.com Android .apk or .apkm bundle",
    )
    p_haiku.add_argument(
        "--save",
        action="store_true",
        help="Save extracted ALARM_HAIKU and Firebase FCM config directly into state.json",
    )
    p_haiku.set_defaults(func=cmd_extract_haiku)

    p_notif = sub.add_parser(
        "notifications",
        help="List Alarm.com push notification status and rules for this bridge device",
    )
    p_notif.add_argument("--json", action="store_true", help="Output JSON")
    p_notif.set_defaults(func=cmd_notifications)

    p_events = sub.add_parser(
        "events",
        help="Listen for instant Alarm.com doorbell push notifications and publish to Home Assistant (MQTT and/or Webhook)",
    )
    p_events.add_argument(
        "--device-name",
        default="",
        help="Name shown in Alarm.com's push recipients list (default: $SKYBELL_PUSH_DEVICE_NAME or 'Home Assistant SkyBell')",
    )
    p_events.add_argument(
        "--apk-path",
        default="",
        help="Optional Alarm.com .apk/.apkm path if Firebase config has not been saved to state.json yet",
    )
    p_events.add_argument(
        "--subscribe",
        choices=("doorbell", "all", "none"),
        default=None,
        help="Which Alarm.com notification rules to auto-subscribe this bridge device to (default: $SKYBELL_PUSH_SUBSCRIBE or doorbell)",
    )
    p_events.add_argument(
        "--mqtt-url",
        default="",
        help="MQTT broker URL, e.g. mqtt://user:pass@127.0.0.1:1883 (default: $SKYBELL_MQTT_URL)",
    )
    p_events.add_argument(
        "--mqtt-username",
        default="",
        help="Optional MQTT username override (default: $SKYBELL_MQTT_USERNAME)",
    )
    p_events.add_argument(
        "--mqtt-password",
        default="",
        help="Optional MQTT password override (default: $SKYBELL_MQTT_PASSWORD)",
    )
    p_events.add_argument(
        "--mqtt-prefix",
        default="",
        help="Home Assistant MQTT discovery prefix (default: $SKYBELL_MQTT_DISCOVERY_PREFIX or homeassistant)",
    )
    p_events.add_argument(
        "--mqtt-topic",
        default="",
        help="Base MQTT topic for state/event payloads (default: $SKYBELL_MQTT_BASE_TOPIC or skybell)",
    )
    p_events.add_argument(
        "--webhook-url",
        default="",
        help="Home Assistant webhook URL to POST JSON events to (default: $SKYBELL_WEBHOOK_URL)",
    )
    p_events.add_argument(
        "--button-reset-seconds",
        type=float,
        default=None,
        help="Seconds before MQTT doorbell button binary_sensor resets to OFF (default: $SKYBELL_BUTTON_RESET_SECONDS or 5)",
    )
    p_events.add_argument(
        "--motion-reset-seconds",
        type=float,
        default=None,
        help="Seconds before MQTT motion binary_sensor resets to OFF (default: $SKYBELL_MOTION_RESET_SECONDS or 65)",
    )
    p_events.add_argument(
        "--prewarm-url",
        default="",
        help=(
            "Optional go2rtc stream URL to hold warm on motion/press events, e.g. "
            "http://127.0.0.1:1984/api/stream.mp4?src=skybell_doorbell (default: $SKYBELL_PREWARM_URL)"
        ),
    )
    p_events.add_argument(
        "--prewarm-seconds",
        type=float,
        default=None,
        help="Seconds to keep the pre-warmed stream open after the last event (default: $SKYBELL_PREWARM_SECONDS or motion reset timeout)",
    )
    p_events.add_argument(
        "--prewarm-max-seconds",
        type=float,
        default=None,
        help="Max continuous seconds for a single pre-warm session (default: $SKYBELL_PREWARM_MAX_SECONDS or 180; 0 disables cap)",
    )
    p_events.add_argument(
        "--prewarm-cooldown-seconds",
        type=float,
        default=None,
        help="Thermal cooldown seconds after pre-warm hits its max cap before motion pre-warming resumes (default: $SKYBELL_PREWARM_COOLDOWN_SECONDS or 120; press bypasses)",
    )
    p_events.add_argument(
        "--prewarm-events",
        default="",
        help="Comma-separated event kinds that trigger pre-warming (default: $SKYBELL_PREWARM_EVENTS or motion,press)",
    )
    p_events.add_argument(
        "--prewarm-retry-seconds",
        type=float,
        default=5.0,
        help="Seconds to wait before retrying if go2rtc closes a pre-warm stream early (default: 5.0)",
    )
    p_events.add_argument(
        "--doorbell-only",
        action="store_true",
        help="Only forward doorbell button press and motion events (ignore unrelated Alarm.com notifications)",
    )
    p_events.add_argument(
        "--force-reregister",
        action="store_true",
        help="Force a fresh Google Android checkin + FCM token registration",
    )
    p_events.add_argument(
        "--print-raw",
        action="store_true",
        help="Log raw Alarm.com FCM payload JSON to stderr (useful for inspecting event fields)",
    )
    p_events.set_defaults(func=cmd_events)

    p_keep = sub.add_parser(
        "keepalive",
        help="Hold a go2rtc SkyBell stream open 24/7 (used when SKYBELL_PERSISTENT_STREAM=true)",
    )
    p_keep.add_argument(
        "--url",
        default="",
        help=f"go2rtc stream URL to hold open (default: $SKYBELL_PERSISTENT_STREAM_URL or {DEFAULT_PREWARM_URL})",
    )
    p_keep.add_argument(
        "--startup-delay",
        type=float,
        default=3.0,
        help="Seconds to wait before opening the initial stream so go2rtc finishes binding (default: 3.0)",
    )
    p_keep.add_argument(
        "--retry-seconds",
        type=float,
        default=None,
        help="Initial reconnect delay after a stream drop (default: $SKYBELL_PERSISTENT_RETRY_SECONDS or 10)",
    )
    p_keep.add_argument(
        "--max-retry-seconds",
        type=float,
        default=None,
        help="Maximum exponential backoff reconnect delay (default: $SKYBELL_PERSISTENT_MAX_RETRY_SECONDS or 60)",
    )
    p_keep.add_argument(
        "--cooldown-seconds",
        type=float,
        default=None,
        help="Thermal cooldown seconds after a healthy stream session closes before reconnecting (default: $SKYBELL_PERSISTENT_COOLDOWN_SECONDS or 120)",
    )
    p_keep.set_defaults(func=cmd_keepalive)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    load_dotenv(Path(args.env_file))

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    try:
        return args.func(args)
    except MwsAuthError as exc:
        print(f"Authentication error: {exc}", file=sys.stderr)
        return 2
    except (MwsError, ApkExtractError, FcmError, StreamLockTimeoutError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
