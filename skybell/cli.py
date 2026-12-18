"""CLI entry point for the Alarm.com SkyBell bridge."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import re
import sys
from pathlib import Path

from .apk_extract import ApkExtractError, extract_haiku_from_apk
from .backchannel import (
    DEFAULT_BACKCHANNEL_SOCK,
    forward_stdin_to_backchannel,
    send_test_tone_to_backchannel,
)
from .mws import (
    LiveVideoDeviceType,
    MwsAuthError,
    MwsClient,
    MwsError,
    StreamProtocol,
    load_dotenv,
)
from .srtp_pipeline import run_srtp_stream


def _default_state_path() -> Path:
    return Path(os.environ.get("SKYBELL_STATE_FILE", "data/state.json"))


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


def cmd_stream(args: argparse.Namespace) -> int:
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
            logging.getLogger(__name__).info(
                "Auto-selected doorbell DeviceId=%d (%s / %s)",
                device_id,
                cameras[0].name,
                cameras[0].model,
            )

    for_device = LiveVideoDeviceType(args.for_device)
    stream = client.get_live_video_stream(device_id, for_device=for_device)

    ended = False

    def cleanup() -> None:
        nonlocal ended
        if ended:
            return
        ended = True
        try:
            client.end_live_stream(device_id, for_device=for_device)
            logging.getLogger(__name__).info("Sent EndLiveStream for DeviceId=%d", device_id)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).warning("EndLiveStream failed: %s", exc)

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

    try:
        return run_srtp_stream(
            stream.srtp,
            enable_audio=not args.video_only,
            audio_channels_override=args.audio_channels,
            base_port=args.base_port,
            bind_address=args.bind_address,
            output_path=args.output,
            timeout_seconds=args.timeout,
            max_duration_seconds=args.duration,
            backend=args.backend,
            backchannel_sock=backchannel_sock,
            talk_gain=args.talk_gain,
            duck_on_talk=args.duck_on_talk,
            talk_keepalive_silence=args.talk_keepalive_silence,
            on_stop=cleanup,
        )
    finally:
        cleanup()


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
    haiku = extract_haiku_from_apk(args.apk_path)
    if args.save:
        client = _build_client(args)
        client.state.haiku = haiku
        client.state.save(client.state_path)
        print(f"Extracted ALARM_HAIKU ({len(haiku)} chars) and saved to {client.state_path}")
        return 0
    print(f"ALARM_HAIKU={haiku}")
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
        help="Optional max stream duration in seconds (useful for testing)",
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
        help="Extract ALARM_HAIKU from an official Alarm.com Android .apk or .apkm file",
    )
    p_haiku.add_argument(
        "apk_path",
        help="Path to the downloaded Alarm.com Android .apk or .apkm bundle",
    )
    p_haiku.add_argument(
        "--save",
        action="store_true",
        help="Save the extracted Haiku directly into the state JSON file instead of printing it",
    )
    p_haiku.set_defaults(func=cmd_extract_haiku)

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
    except (MwsError, ApkExtractError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
