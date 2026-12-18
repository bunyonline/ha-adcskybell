"""Unit tests for MWS XML parsing, SDP parsing, and GStreamer SRTP caps."""

from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import os
import socket
import struct
import threading
import time
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
import tempfile

from skybell.apk_extract import (
    _classify_firebase_values,
    decode_obfuscated_longs,
    encode_obfuscated_longs,
    extract_apk_cert_sha1,
)
from skybell.backchannel import (
    BackchannelSocketServer,
    forward_stdin_to_backchannel,
    generate_test_tone_pcm,
    scale_pcm_s16le,
)
from skybell.cli import (
    _env_bool,
    _resolve_max_session_seconds,
    _resolve_reopen_cooldown_seconds,
    _resolve_thermal_seconds,
    _select_rules_to_subscribe,
    build_parser,
)
from skybell.stream_lock import StreamLockTimeoutError, StreamSessionLock
from skybell.fcm import (
    EventDeduplicator,
    FcmCredentials,
    build_mcs_login_request,
    classify_alarm_push,
    parse_data_message_stanza,
    parse_protobuf,
    pb_bytes,
    pb_varint,
)
from skybell.ha_notify import (
    MqttDiscoveryPublisher,
    WebhookPublisher,
    build_discovery_payloads,
    parse_mqtt_url,
)
from skybell.mws import (
    DoorbellCamera,
    LiveVideoDeviceType,
    MwsClient,
    SessionState,
    StreamProtocol,
    _redact_attrs,
)
from skybell.prewarm import PersistentStreamKeeper, StreamPrewarmer
from skybell.srtp_pipeline import (
    ParsedSdpMedia,
    _PadHold,
    _build_srtp_audio_caps,
    _build_srtp_video_caps,
    _build_tx_audio_caps,
    parse_sdp_media,
)


SAMPLE_DOORBELL_LIST_XML = """
<gdclr ts="0" dsl="false" s="true">
  <dcl>
    <cli did="1001" cd="Doorbell" model="ADC-VDB105" modelForDisplay="ADC-VDB105"
         ma="001122334455" Firmware="3067" sct="2" StreamProtocol="0"
         SupportsWebRTC="false" srt="true" sdsa="true" susa="true" sfd="false" idc="true" />
  </dcl>
</gdclr>
"""

SAMPLE_KEY_B64 = base64.b64encode(bytes(range(30))).decode("ascii")
SAMPLE_KEY_HEX = bytes(range(30)).hex()

SAMPLE_LIVE_STREAM_XML = f"""
<lvsr ts="0" dsl="false" s="true" he="false" ma="001122334455" duav="3" StreamId="0">
  <vsel>
    <vsei st="1">
      <srtp vip="198.51.100.10" vp="16684" vck="{SAMPLE_KEY_B64}" vcc="AES_CM_128" vca="HMAC_SHA1_80"
            aip="198.51.100.10" ap="16686" ack="{SAMPLE_KEY_B64}" acc="AES_CM_128" aca="HMAC_SHA1_80"
            ac="1" oassrc="111111111" iassrc="222222222" ivssrc="333333333"
            sdp="v=0&#10;m=video 16684 RTP/SAVP 96&#10;a=rtpmap:96 H264/90000&#10;m=audio 16686 RTP/SAVP 97&#10;a=rtpmap:97 S16LE/8000/2&#10;" />
    </vsei>
  </vsel>
</lvsr>
"""


class SkybellTests(unittest.TestCase):
    def test_parse_doorbell_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = MwsClient(state_path=Path(tmp) / "state.json")
            client.state.session_token = "tok"
            client.state.customer_id = 12345
            with patch.object(
                client, "_post", return_value=ET.fromstring(SAMPLE_DOORBELL_LIST_XML)
            ):
                cams = client.get_doorbell_cameras()
            self.assertEqual(len(cams), 1)
            self.assertEqual(cams[0].device_id, 1001)
            self.assertEqual(cams[0].model, "ADC-VDB105")
            self.assertEqual(cams[0].stream_connection_type, 2)
            self.assertTrue(cams[0].supports_downstream_audio)

    def test_parse_srtp_live_stream_and_caps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = MwsClient(state_path=Path(tmp) / "state.json")
            client.state.session_token = "tok"
            client.state.customer_id = 12345
            with patch.object(
                client, "_post", return_value=ET.fromstring(SAMPLE_LIVE_STREAM_XML)
            ):
                stream = client.get_live_video_stream(
                    1001, for_device=LiveVideoDeviceType.DOORBELL
                )

            self.assertEqual(stream.protocol, StreamProtocol.SRTP)
            assert stream.srtp is not None
            self.assertEqual(stream.srtp.video_host, "198.51.100.10")
            self.assertEqual(stream.srtp.video_port, 16684)
            self.assertEqual(stream.srtp.video_key_hex, SAMPLE_KEY_HEX)
            self.assertEqual(stream.srtp.audio_channels, 1)

            media = parse_sdp_media(
                stream.srtp.sdp, fallback_audio_channels=stream.srtp.audio_channels
            )
            self.assertEqual(media.video_pt, 96)
            self.assertEqual(media.audio_pt, 97)
            self.assertEqual(media.audio_codec, "S16LE")
            self.assertEqual(media.audio_clock_rate, 8000)
            # Prefers XML ac=1 over SDP's S16LE/8000/2
            self.assertEqual(media.audio_channels, 1)

            v_caps = _build_srtp_video_caps(stream.srtp, media)
            self.assertIn(f"srtp-key=(buffer){SAMPLE_KEY_HEX}", v_caps)
            self.assertIn("encoding-name=(string)H264", v_caps)
            self.assertIn("srtp-cipher=(string)aes-128-icm", v_caps)

            a_caps = _build_srtp_audio_caps(stream.srtp, media, channels=1)
            self.assertIn("encoding-name=(string)L16", a_caps)
            self.assertIn("clock-rate=(int)8000", a_caps)
            self.assertIn("channels=(int)1", a_caps)

    def test_redact_attrs(self) -> None:
        redacted = _redact_attrs({"st": "secret", "vck": "key", "ts": "0"})
        self.assertEqual(redacted, {"st": "***", "vck": "***", "ts": "0"})

    def test_pad_hold_thread_safe_release_and_timeout_cleanup(self) -> None:
        class FakePad:
            def __init__(self) -> None:
                self.removed: list[int] = []
                self._lock = threading.Lock()

            def add_probe(self, _ptype: object, _cb: object) -> int:
                return 42

            def remove_probe(self, probe_id: int) -> None:
                with self._lock:
                    self.removed.append(probe_id)

        pad = FakePad()
        removed_sources: list[int] = []
        scheduled_cb: list[object] = []

        def fake_timeout_add(_ms: int, cb: object) -> int:
            scheduled_cb.append(cb)
            return 99

        hold = _PadHold(pad, source_remove=removed_sources.append)
        hold.arm("BLOCK_DOWNSTREAM", lambda _p, _i: "OK", timeout_ms=3000, timeout_add=fake_timeout_add)

        barrier = threading.Barrier(8)
        results: list[bool] = []
        results_lock = threading.Lock()

        def worker() -> None:
            barrier.wait()
            released = hold.release()
            with results_lock:
                results.append(released)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(results.count(True), 1)
        self.assertEqual(pad.removed, [42])
        self.assertEqual(removed_sources, [99])
        # Late timeout callback after release is a no-op and returns False.
        self.assertFalse(scheduled_cb[0]())  # type: ignore[operator]
        self.assertEqual(pad.removed, [42])

    def test_pad_hold_timeout_and_unarmed_release(self) -> None:
        class FakePad:
            def __init__(self) -> None:
                self.removed: list[int] = []

            def add_probe(self, _ptype: object, _cb: object) -> int:
                return 7

            def remove_probe(self, probe_id: int) -> None:
                self.removed.append(probe_id)

        pad = FakePad()
        removed_sources: list[int] = []
        scheduled_cb: list[object] = []

        hold = _PadHold(pad, source_remove=removed_sources.append)
        # Unarmed release is a no-op (e.g. --no-audio teardown).
        self.assertFalse(hold.release())

        hold.arm(
            "BLOCK_DOWNSTREAM",
            lambda _p, _i: "OK",
            timeout_ms=3000,
            timeout_add=lambda _ms, cb: (scheduled_cb.append(cb), 123)[1],
        )
        # Timeout releases probe without calling source_remove on itself.
        self.assertFalse(scheduled_cb[0]())  # type: ignore[operator]
        self.assertEqual(pad.removed, [7])
        self.assertEqual(removed_sources, [])
        # Teardown release afterwards is a no-op.
        self.assertFalse(hold.release())

    def test_tx_audio_caps_l16_and_opus(self) -> None:
        l16_media = ParsedSdpMedia(
            video_pt=96, audio_pt=97, audio_codec="S16LE", audio_clock_rate=8000, audio_channels=1
        )
        l16_caps = _build_tx_audio_caps(l16_media, channels=1)
        # S16LE bytes are tagged S16BE so stock rtpL16pay transmits them without byte-swapping.
        self.assertIn("format=(string)S16BE", l16_caps)
        self.assertIn("rate=(int)8000", l16_caps)
        self.assertIn("channels=(int)1", l16_caps)

        opus_media = ParsedSdpMedia(
            video_pt=96, audio_pt=111, audio_codec="OPUS", audio_clock_rate=48000, audio_channels=1
        )
        opus_caps = _build_tx_audio_caps(opus_media, channels=1)
        self.assertIn("format=(string)S16LE", opus_caps)
        self.assertIn("rate=(int)8000", opus_caps)

    def test_scale_pcm_and_test_tone(self) -> None:
        pcm = struct.pack("<4h", 1000, -1000, 20000, -25000)
        self.assertEqual(scale_pcm_s16le(pcm, 1.0), pcm)
        scaled = struct.unpack("<4h", scale_pcm_s16le(pcm, 2.0))
        self.assertEqual(scaled, (2000, -2000, 32767, -32768))

        tone = generate_test_tone_pcm(0.1, freq_hz=440.0, rate=8000, channels=1, amplitude=0.5)
        self.assertEqual(len(tone), 1600)  # 800 samples * 2 bytes

    def test_backchannel_socket_server_framing_ducking_and_forward(self) -> None:
        frames: list[bytes] = []
        frame_evt = threading.Event()
        talking_states: list[bool] = []
        duck_released = threading.Event()

        def on_frame(frame: bytes) -> None:
            frames.append(frame)
            if len(frames) >= 3:
                frame_evt.set()

        def on_talking(active: bool) -> None:
            talking_states.append(active)
            if not active and True in talking_states:
                duck_released.set()

        # Use a short path inside /tmp to avoid AF_UNIX 104-byte path limit on macOS.
        sock_path = Path(tempfile.gettempdir()) / f"skybell-test-{os.getpid()}.sock"
        srv = BackchannelSocketServer(
            sock_path,
            on_frame=on_frame,
            sample_rate=8000,
            channels=1,
            frame_ms=20,
            on_talking_changed=on_talking,
            duck_release_seconds=0.1,
        )
        srv.start()
        try:
            self.assertTrue(sock_path.exists())

            # Pipe 2.5 frames (800 bytes) via forward_stdin_to_backchannel -> expect 3x 320B frames
            # (third frame silence-padded on disconnect).
            r_fd, w_fd = os.pipe()
            payload = (b"\x01\x02" * 160) + (b"\x03\x04" * 160) + (b"\x05\x06" * 80)

            def writer() -> None:
                try:
                    # Send in uneven chunks to verify reassembly into exact 320B frames.
                    os.write(w_fd, payload[:100])
                    time.sleep(0.01)
                    os.write(w_fd, payload[100:500])
                    time.sleep(0.01)
                    os.write(w_fd, payload[500:])
                finally:
                    os.close(w_fd)

            t = threading.Thread(target=writer)
            t.start()
            try:
                rc = forward_stdin_to_backchannel(sock_path, stdin_fd=r_fd, connect_timeout=2.0)
            finally:
                os.close(r_fd)
                t.join(timeout=2.0)

            self.assertEqual(rc, 0)
            self.assertTrue(frame_evt.wait(timeout=2.0))
            self.assertEqual(len(frames), 3)
            self.assertEqual(frames[0], b"\x01\x02" * 160)
            self.assertEqual(frames[1], b"\x03\x04" * 160)
            self.assertEqual(frames[2], (b"\x05\x06" * 80) + (b"\x00" * 160))

            self.assertTrue(duck_released.wait(timeout=1.0))
            self.assertEqual(talking_states, [True, False])
        finally:
            srv.stop()

        self.assertFalse(sock_path.exists())

    def test_backchannel_keepalive_silence_while_talker_idle(self) -> None:
        """A connected talker that sends nothing still gets silence frames after the grace period."""
        frames: list[bytes] = []
        got_silence = threading.Event()

        def on_frame(frame: bytes) -> None:
            frames.append(frame)
            if len(frames) >= 3:
                got_silence.set()

        sock_path = Path(tempfile.gettempdir()) / f"skybell-idle-{os.getpid()}.sock"
        srv = BackchannelSocketServer(
            sock_path,
            on_frame=on_frame,
            sample_rate=8000,
            channels=1,
            frame_ms=20,
            keepalive_silence=True,
        )
        srv.start()
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.connect(str(sock_path))
            time.sleep(0.1)
            frames.clear()
            got_silence.clear()
            self.assertTrue(got_silence.wait(2.0))
            self.assertTrue(all(f == b"\x00" * 320 for f in frames))
        finally:
            client.close()
            srv.stop()

    def test_backchannel_socket_server_keepalive_silence(self) -> None:
        frames: list[bytes] = []
        done = threading.Event()

        def on_frame(frame: bytes) -> None:
            frames.append(frame)
            if len(frames) >= 2:
                done.set()

        sock_path = Path(tempfile.gettempdir()) / f"skybell-silence-{os.getpid()}.sock"
        srv = BackchannelSocketServer(
            sock_path,
            on_frame=on_frame,
            sample_rate=8000,
            channels=1,
            frame_ms=20,
            keepalive_silence=True,
        )
        srv.start()
        try:
            self.assertTrue(done.wait(timeout=1.0))
            self.assertEqual(frames[0], b"\x00" * 320)
            self.assertEqual(frames[1], b"\x00" * 320)
        finally:
            srv.stop()

    def test_cli_parses_stream_backchannel_and_talk_args(self) -> None:
        parser = build_parser()
        s_args = parser.parse_args(
            [
                "stream",
                "--backchannel-sock",
                "/tmp/s.sock",
                "--talk-gain",
                "1.5",
                "--duck-on-talk",
                "--talk-keepalive-silence",
            ]
        )
        self.assertEqual(s_args.backchannel_sock, "/tmp/s.sock")
        self.assertEqual(s_args.talk_gain, 1.5)
        self.assertTrue(s_args.duck_on_talk)
        self.assertTrue(s_args.talk_keepalive_silence)

        t_args = parser.parse_args(["talk", "--sock", "/tmp/s.sock", "--test-tone", "--tone-duration", "1.5"])
        self.assertEqual(t_args.sock, "/tmp/s.sock")
        self.assertTrue(t_args.test_tone)
        self.assertEqual(t_args.tone_duration, 1.5)

        h_args = parser.parse_args(["extract-haiku", "/tmp/app.apkm", "--save"])
        self.assertEqual(h_args.apk_path, "/tmp/app.apkm")
        self.assertTrue(h_args.save)

    def test_obfuscated_longs_roundtrip(self) -> None:
        sample = "SyntheticExampleHaikuValue-0123456789!@#$"
        encoded = encode_obfuscated_longs(sample, seed=-3039755574977998332)
        self.assertEqual(decode_obfuscated_longs(encoded), sample)

    def test_classify_firebase_values_and_apk_sig_block_cert_sha1(self) -> None:
        fb = _classify_firebase_values(
            [
                "https://example-project.firebaseio.com",
                "AIzaSyDummySyntheticApiKey01234567890123",
                "1:123456789012:android:0123456789abcdef",
                "123456789012",
                "example-project-1234",
                "example-project.appspot.com",
            ],
            cert_sha1="a" * 40,
        )
        self.assertEqual(fb.api_key, "AIzaSyDummySyntheticApiKey01234567890123")
        self.assertEqual(fb.app_id, "1:123456789012:android:0123456789abcdef")
        self.assertEqual(fb.gcm_sender_id, "123456789012")
        self.assertEqual(fb.project_id, "example-project-1234")
        self.assertEqual(fb.cert_sha1, "a" * 40)

        # Build a synthetic ZIP with an APK Signature Block v2 containing a fake X.509 cert.
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("classes.dex", b"dummy")
        zip_bytes = buf.getvalue()
        eocd_off = zip_bytes.rfind(b"PK\x05\x06")
        cd_off = struct.unpack_from("<I", zip_bytes, eocd_off + 16)[0]

        fake_cert = b"FAKE_DER_CERTIFICATE_BYTES_1234567890"
        certs = struct.pack("<I", len(fake_cert)) + fake_cert
        signed_data = struct.pack("<I", 0) + struct.pack("<I", len(certs)) + certs
        signer = struct.pack("<I", len(signed_data)) + signed_data
        signers = struct.pack("<I", len(signer)) + signer
        pair_val = struct.pack("<I", len(signers)) + signers
        pair = struct.pack("<QI", 4 + len(pair_val), 0x7109871A) + pair_val
        block_size = len(pair) + 8 + 16
        sig_block = struct.pack("<Q", block_size) + pair + struct.pack("<Q", block_size) + b"APK Sig Block 42"

        patched_eocd = bytearray(zip_bytes[eocd_off:])
        struct.pack_into("<I", patched_eocd, 16, cd_off + len(sig_block))
        apk_bytes = zip_bytes[:cd_off] + sig_block + zip_bytes[cd_off:eocd_off] + bytes(patched_eocd)

        expected_sha1 = hashlib.sha1(fake_cert).hexdigest().lower()
        self.assertEqual(extract_apk_cert_sha1(apk_bytes), expected_sha1)

    def test_mws_push_settings_parsing_and_subscription_xml(self) -> None:
        xml = """
        <gpnsr ts="0" s="true" stpn="true" pnp="false" npb="0">
          <nssl>
            <nsi n="Doorbell Call &amp; Video" d="Button press" nt="43" ni="1001"
                 eu="/edit" nst="4" s="false" nr="1" ro="false" cbd="true" cbp="true"/>
            <nsi n="System Disarmed" d="Panel event" nt="8" ni="1002"
                 eu="/edit2" nst="4" s="false" nr="1" ro="false" cbd="true" cbp="true"/>
          </nssl>
        </gpnsr>
        """
        settings = MwsClient._parse_push_notification_settings(ET.fromstring(xml))
        self.assertTrue(settings.subscribed_to_push)
        self.assertEqual(len(settings.subscriptions), 2)
        self.assertEqual(settings.subscriptions[0].notification_type, 43)
        self.assertEqual(settings.subscriptions[0].name, "Doorbell Call & Video")

        selected = _select_rules_to_subscribe(settings.subscriptions, "doorbell")
        self.assertEqual([s.notification_id for s in selected], [1001])

        out_xml = settings.subscriptions[0].to_xml(subscribed=True)
        parsed_el = ET.fromstring(out_xml)
        self.assertEqual(parsed_el.attrib["ni"], "1001")
        self.assertEqual(parsed_el.attrib["s"], "true")
        self.assertEqual(parsed_el.attrib["n"], "Doorbell Call & Video")

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "state.json"
            st = SessionState(customer_id=42, fcm={"android_id": 123, "fcm_token": "tok"})
            st.save(p)
            loaded = SessionState.load(p)
            self.assertEqual(loaded.customer_id, 42)
            self.assertEqual(loaded.fcm["android_id"], 123)

    def test_fcm_protobuf_mcs_and_alarm_event_classification(self) -> None:
        creds = FcmCredentials(
            android_id=1234567890,
            security_token=9876543210,
            fid="fDummyFidValue12345678",
            fcm_token="dummy:fcm_token",
            persistent_ids=["0:1001"],
        )
        login_pb = build_mcs_login_request(creds)
        parsed = parse_protobuf(login_pb)
        self.assertEqual(parsed[3][0], b"1234567890")
        self.assertEqual(parsed[5][0], b"9876543210")
        self.assertEqual(parsed[10][0], b"0:1001")

        # Build a synthetic MCS DataMessageStanza
        app_entries = (
            pb_bytes(7, pb_bytes(1, "EventTypeId") + pb_bytes(2, "136"))
            + pb_bytes(7, pb_bytes(1, "DeviceType") + pb_bytes(2, "11"))
            + pb_bytes(7, pb_bytes(1, "DeviceId") + pb_bytes(2, "5001"))
            + pb_bytes(7, pb_bytes(1, "DeviceDesc") + pb_bytes(2, "Front Door"))
            + pb_bytes(7, pb_bytes(1, "DoorbellCallId") + pb_bytes(2, "call-abc"))
            + pb_bytes(7, pb_bytes(1, "Subject") + pb_bytes(2, "Front Door"))
            + pb_bytes(7, pb_bytes(1, "Body") + pb_bytes(2, "Someone is at your door"))
            + pb_bytes(
                7,
                pb_bytes(1, "DownloadImageFromUrlPreAction")
                + pb_bytes(2, json.dumps({"ImageUrl": "https://example.invalid/snap.jpg"})),
            )
        )
        stanza = (
            pb_bytes(5, "com.alarm.alarmmobile.android")
            + app_entries
            + pb_bytes(9, "0:9999")
            + pb_varint(10, 42)
        )
        app_data, pid, cat, sid = parse_data_message_stanza(stanza)
        self.assertEqual(pid, "0:9999")
        self.assertEqual(cat, "com.alarm.alarmmobile.android")
        self.assertEqual(sid, 42)

        ev = classify_alarm_push(app_data, persistent_id=pid)
        self.assertEqual(ev.kind, "press")
        self.assertEqual(ev.device_id, 5001)
        self.assertEqual(ev.device_name, "Front Door")
        self.assertEqual(ev.doorbell_call_id, "call-abc")
        self.assertEqual(ev.image_url, "https://example.invalid/snap.jpg")

        motion_ev = classify_alarm_push(
            {"EventTypeId": "15", "DeviceType": "11", "DeviceId": "5001", "Body": "Motion detected"}
        )
        self.assertEqual(motion_ev.kind, "motion")

        dedup = EventDeduplicator(window_seconds=4.0)
        self.assertFalse(dedup.is_duplicate(ev, now=10.0))
        self.assertTrue(dedup.is_duplicate(ev, now=11.0))
        self.assertFalse(dedup.is_duplicate(ev, now=15.0))

    def test_mqtt_discovery_and_webhook_publishers(self) -> None:
        cfg = parse_mqtt_url("mqtt://user:pass%21@127.0.0.1:1884")
        self.assertEqual(cfg.host, "127.0.0.1")
        self.assertEqual(cfg.port, 1884)
        self.assertEqual(cfg.username, "user")
        self.assertEqual(cfg.password, "pass!")

        disc = build_discovery_payloads(device_id=5001, device_name="Front Door", model="ADC-VDB105")
        topics = [t for t, _ in disc]
        self.assertEqual(
            topics,
            [
                "homeassistant/binary_sensor/adc_skybell_5001/button/config",
                "homeassistant/binary_sensor/adc_skybell_5001/motion/config",
                "homeassistant/event/adc_skybell_5001/doorbell/config",
            ],
        )

        # Spin up a tiny in-process mock MQTT broker to verify CONNECT + PUBLISH packets.
        published: list[tuple[str, str]] = []
        got_on = threading.Event()
        got_off = threading.Event()
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv_sock.bind(("127.0.0.1", 0))
        mqtt_port = srv_sock.getsockname()[1]
        srv_sock.listen(1)

        def mock_broker() -> None:
            conn, _ = srv_sock.accept()
            with conn:
                conn.settimeout(3.0)
                buf = bytearray()
                sent_connack = False
                while True:
                    try:
                        chunk = conn.recv(4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf.extend(chunk)
                    while len(buf) >= 2:
                        pkt_type = buf[0] >> 4
                        rem = 0
                        mult = 1
                        idx = 1
                        while idx < len(buf):
                            b = buf[idx]
                            rem += (b & 0x7F) * mult
                            idx += 1
                            if not (b & 0x80):
                                break
                            mult *= 128
                        if len(buf) < idx + rem:
                            break
                        body = bytes(buf[idx : idx + rem])
                        del buf[: idx + rem]
                        if pkt_type == 1 and not sent_connack:  # CONNECT
                            conn.sendall(b"\x20\x02\x00\x00")
                            sent_connack = True
                        elif pkt_type == 3:  # PUBLISH
                            tlen = struct.unpack_from("!H", body, 0)[0]
                            topic = body[2 : 2 + tlen].decode("utf-8")
                            payload = body[2 + tlen :].decode("utf-8")
                            published.append((topic, payload))
                            if topic == "skybell/5001/button/state" and payload == "ON":
                                got_on.set()
                            elif got_on.is_set() and topic == "skybell/5001/button/state" and payload == "OFF":
                                got_off.set()
                        elif pkt_type == 14:  # DISCONNECT
                            return

        broker_t = threading.Thread(target=mock_broker, daemon=True)
        broker_t.start()

        cam = DoorbellCamera(
            device_id=5001,
            name="Front Door",
            model="ADC-VDB105",
            model_display="SkyBell Slim Line",
            mac="001122334455",
            firmware="1.0",
            stream_connection_type=1,
            stream_protocol=StreamProtocol.SRTP,
            supports_webrtc=False,
            supports_rtsp=False,
            supports_downstream_audio=True,
            supports_upstream_audio=True,
            supports_full_duplex=False,
            is_doorbell=True,
        )
        mqtt_pub = MqttDiscoveryPublisher(
            parse_mqtt_url(f"mqtt://127.0.0.1:{mqtt_port}"),
            cameras=[cam],
            button_reset_seconds=1.0,
        )
        ev = classify_alarm_push(
            {"EventTypeId": "136", "DeviceType": "11", "DeviceId": "5001", "DeviceDesc": "Front Door"}
        )
        try:
            mqtt_pub.start()
            mqtt_pub.publish_event(ev)
            self.assertTrue(got_on.wait(2.0))
            self.assertTrue(got_off.wait(2.5))
        finally:
            mqtt_pub.close()
            srv_sock.close()
            broker_t.join(timeout=2.0)

        self.assertIn(("skybell/status", "online"), published)
        self.assertIn(("skybell/5001/button/state", "ON"), published)

        # Verify WebhookPublisher POSTs valid JSON payload
        received_webhooks: list[dict[str, object]] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                ln = int(self.headers.get("Content-Length", "0"))
                received_webhooks.append(json.loads(self.rfile.read(ln).decode("utf-8")))
                self.send_response(200)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        wh_port = httpd.server_address[1]
        wh_t = threading.Thread(target=httpd.serve_forever, daemon=True)
        wh_t.start()
        try:
            wh = WebhookPublisher(f"http://127.0.0.1:{wh_port}/api/webhook/skybell")
            wh.publish_event(ev)
        finally:
            httpd.shutdown()
            httpd.server_close()
            wh_t.join(timeout=2.0)

        self.assertEqual(len(received_webhooks), 1)
        self.assertEqual(received_webhooks[0]["event"], "press")
        self.assertEqual(received_webhooks[0]["device_id"], 5001)

        # Verify CLI parses `events` and `notifications` subcommands
        parser = build_parser()
        e_args = parser.parse_args(
            [
                "events",
                "--mqtt-url",
                "mqtt://127.0.0.1:1883",
                "--webhook-url",
                "http://127.0.0.1:8123/api/webhook/skybell",
                "--subscribe",
                "doorbell",
                "--doorbell-only",
            ]
        )
        self.assertEqual(e_args.mqtt_url, "mqtt://127.0.0.1:1883")
        self.assertEqual(e_args.webhook_url, "http://127.0.0.1:8123/api/webhook/skybell")
        self.assertEqual(e_args.subscribe, "doorbell")
        self.assertTrue(e_args.doorbell_only)
        n_args = parser.parse_args(["notifications", "--json"])
        self.assertTrue(n_args.json)

    def test_stream_prewarmer_sliding_window_cap_and_retry(self) -> None:
        # Local mock go2rtc streaming server: fails the 1st request (500 settling),
        # then streams continuous chunks until the client disconnects.
        state = {"requests": 0, "connected": threading.Event(), "closed": threading.Event()}

        class StreamHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                state["requests"] += 1
                if state["requests"] == 1:
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(b"settling")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.end_headers()
                state["connected"].set()
                try:
                    for _ in range(100):
                        self.wfile.write(b"0123456789abcdef" * 64)
                        self.wfile.flush()
                        time.sleep(0.05)
                except OSError:
                    pass
                finally:
                    state["closed"].set()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StreamHandler)
        port = httpd.server_address[1]
        srv_t = threading.Thread(target=httpd.serve_forever, daemon=True)
        srv_t.start()

        prewarmer = StreamPrewarmer(
            f"http://127.0.0.1:{port}/api/stream.mp4?src=skybell_doorbell",
            hold_seconds=1.1,
            max_session_seconds=2.0,
            trigger_events=("motion", "press"),
            retry_delay_seconds=0.5,
        )
        motion_ev = classify_alarm_push({"EventTypeId": "15", "DeviceType": "11", "DeviceId": "5001"})
        other_ev = classify_alarm_push({"EventTypeId": "999", "DeviceType": "1", "DeviceId": "1"})

        try:
            # Unrelated event should not trigger pre-warm
            self.assertFalse(prewarmer.trigger(other_ev))
            self.assertFalse(prewarmer.is_active)

            # Motion triggers pre-warm; 1st request returns 500, retry connects on request #2
            self.assertTrue(prewarmer.trigger(motion_ev))
            self.assertTrue(state["connected"].wait(2.0))
            self.assertEqual(state["requests"], 2)

            # Extend window on a second motion push -> should reuse same single connection
            time.sleep(0.4)
            self.assertTrue(prewarmer.trigger(motion_ev))
            self.assertEqual(state["requests"], 2)

            # Session should close cleanly by max_session_seconds (2.0s from start)
            self.assertTrue(state["closed"].wait(2.5))
            time.sleep(0.15)
            self.assertFalse(prewarmer.is_active)
            self.assertEqual(state["requests"], 2)
        finally:
            prewarmer.close()
            httpd.shutdown()
            httpd.server_close()
            srv_t.join(timeout=2.0)

        parser = build_parser()
        p_args = parser.parse_args(
            [
                "events",
                "--prewarm-url",
                "http://127.0.0.1:1984/api/stream.mp4?src=skybell_doorbell",
                "--prewarm-seconds",
                "65",
                "--prewarm-max-seconds",
                "300",
                "--prewarm-events",
                "motion,press",
            ]
        )
        self.assertEqual(p_args.prewarm_url, "http://127.0.0.1:1984/api/stream.mp4?src=skybell_doorbell")
        self.assertEqual(p_args.prewarm_seconds, 65.0)
        self.assertEqual(p_args.prewarm_max_seconds, 300.0)
        self.assertEqual(p_args.prewarm_events, "motion,press")

    def test_persistent_stream_keeper_reconnect_and_stop(self) -> None:
        state = {
            "requests": 0,
            "connected_twice": threading.Event(),
        }

        class KeeperHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                state["requests"] += 1
                req_no = state["requests"]
                if req_no == 1:
                    self.send_response(503)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.end_headers()
                if req_no == 2:
                    # Send one chunk then drop to simulate relay reset
                    self.wfile.write(b"0123456789abcdef" * 16)
                    self.wfile.flush()
                    return
                state["connected_twice"].set()
                try:
                    for _ in range(100):
                        self.wfile.write(b"0123456789abcdef" * 16)
                        self.wfile.flush()
                        time.sleep(0.05)
                except OSError:
                    pass

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), KeeperHandler)
        port = httpd.server_address[1]
        srv_t = threading.Thread(target=httpd.serve_forever, daemon=True)
        srv_t.start()

        keeper = PersistentStreamKeeper(
            f"http://127.0.0.1:{port}/api/stream.mp4?src=skybell_doorbell",
            startup_delay_seconds=0.0,
            retry_delay_seconds=0.5,
            max_retry_delay_seconds=1.0,
        )
        stop_event = threading.Event()
        t = threading.Thread(target=keeper.run_forever, args=(stop_event,), daemon=True)
        t.start()
        try:
            self.assertTrue(state["connected_twice"].wait(4.0))
            self.assertEqual(state["requests"], 3)
            stop_event.set()
            keeper.close_active()
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive())
        finally:
            stop_event.set()
            keeper.close_active()
            httpd.shutdown()
            httpd.server_close()
            srv_t.join(timeout=2.0)

        with patch.dict(os.environ, {"SKYBELL_PERSISTENT_STREAM": "true"}):
            self.assertTrue(_env_bool("SKYBELL_PERSISTENT_STREAM"))
        with patch.dict(os.environ, {"SKYBELL_PERSISTENT_STREAM": "false"}):
            self.assertFalse(_env_bool("SKYBELL_PERSISTENT_STREAM"))

        parser = build_parser()
        k_args = parser.parse_args(
            [
                "keepalive",
                "--url",
                "http://127.0.0.1:1985/api/stream.mp4?src=skybell_doorbell",
                "--retry-seconds",
                "15",
                "--cooldown-seconds",
                "120",
            ]
        )
        self.assertEqual(k_args.url, "http://127.0.0.1:1985/api/stream.mp4?src=skybell_doorbell")
        self.assertEqual(k_args.retry_seconds, 15.0)
        self.assertEqual(k_args.cooldown_seconds, 120.0)

    def test_stream_session_lock_serialization_cooldown_and_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_dir = Path(td)
            # 1. Verify timeout when another holder keeps the lock
            holder = StreamSessionLock(
                5001, lock_dir=lock_dir, reopen_cooldown_seconds=0.0, acquire_timeout_seconds=1.0
            )
            contender = StreamSessionLock(
                5001, lock_dir=lock_dir, reopen_cooldown_seconds=0.0, acquire_timeout_seconds=0.2
            )
            holder.acquire()
            try:
                with self.assertRaises(StreamLockTimeoutError):
                    contender.acquire()
            finally:
                holder.release(record_close=False)

            # 2. Verify record_close=False does NOT trigger cooldown
            quick = StreamSessionLock(
                5001, lock_dir=lock_dir, reopen_cooldown_seconds=0.5, acquire_timeout_seconds=1.0
            )
            waited_no_close = quick.acquire()
            self.assertEqual(waited_no_close, 0.0)
            quick.release(record_close=True)

            # 3. Immediately reopening after a recorded close waits out the settle cooldown
            t0 = time.monotonic()
            reopen = StreamSessionLock(
                5001, lock_dir=lock_dir, reopen_cooldown_seconds=0.35, acquire_timeout_seconds=2.0
            )
            waited = reopen.acquire()
            elapsed = time.monotonic() - t0
            try:
                self.assertGreater(waited, 0.2)
                self.assertGreaterEqual(elapsed, 0.25)
            finally:
                reopen.release(record_close=False)

            # 4. Concurrent waiter unblocks cleanly once holder releases + settles
            events: list[str] = []
            h1 = StreamSessionLock(
                5002, lock_dir=lock_dir, reopen_cooldown_seconds=0.25, acquire_timeout_seconds=2.0
            )
            h1.acquire()

            def waiter() -> None:
                h2 = StreamSessionLock(
                    5002,
                    lock_dir=lock_dir,
                    reopen_cooldown_seconds=0.25,
                    acquire_timeout_seconds=2.0,
                )
                with h2:
                    events.append("h2_acquired")

            t = threading.Thread(target=waiter, daemon=True)
            t.start()
            time.sleep(0.15)
            self.assertEqual(events, [])
            events.append("h1_releasing")
            h1.release(record_close=True)
            t.join(timeout=2.0)
            self.assertEqual(events, ["h1_releasing", "h2_acquired"])

    def test_stream_cap_and_reopen_cooldown_resolution(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SKYBELL_THERMAL_PROTECTION", None)
            os.environ.pop("SKYBELL_MAX_SESSION_SECONDS", None)
            os.environ.pop("SKYBELL_REOPEN_COOLDOWN_SECONDS", None)
            os.environ.pop("SKYBELL_PREWARM_MAX_SECONDS", None)
            os.environ.pop("SKYBELL_PREWARM_COOLDOWN_SECONDS", None)
            os.environ.pop("SKYBELL_PERSISTENT_COOLDOWN_SECONDS", None)
            self.assertEqual(_resolve_max_session_seconds(None), 180.0)
            self.assertEqual(_resolve_reopen_cooldown_seconds(None), 2.0)
            self.assertEqual(
                _resolve_thermal_seconds(None, "SKYBELL_PREWARM_COOLDOWN_SECONDS", 120.0),
                120.0,
            )

        # Master toggle SKYBELL_THERMAL_PROTECTION=false disables all thermal caps/cooldowns
        # unless an explicit CLI flag is passed, while leaving reopen settle lock intact.
        with patch.dict(
            os.environ,
            {
                "SKYBELL_THERMAL_PROTECTION": "false",
                "SKYBELL_MAX_SESSION_SECONDS": "180",
                "SKYBELL_PREWARM_MAX_SECONDS": "180",
                "SKYBELL_PREWARM_COOLDOWN_SECONDS": "120",
                "SKYBELL_PERSISTENT_COOLDOWN_SECONDS": "120",
            },
        ):
            self.assertIsNone(_resolve_max_session_seconds(None))
            self.assertEqual(_resolve_max_session_seconds(10.0), 10.0)
            self.assertEqual(
                _resolve_thermal_seconds(None, "SKYBELL_PREWARM_MAX_SECONDS", 180.0), 0.0
            )
            self.assertEqual(
                _resolve_thermal_seconds(None, "SKYBELL_PREWARM_COOLDOWN_SECONDS", 120.0), 0.0
            )
            self.assertEqual(
                _resolve_thermal_seconds(None, "SKYBELL_PERSISTENT_COOLDOWN_SECONDS", 120.0), 0.0
            )
            self.assertEqual(
                _resolve_thermal_seconds(90.0, "SKYBELL_PREWARM_COOLDOWN_SECONDS", 120.0), 90.0
            )
            self.assertEqual(_resolve_reopen_cooldown_seconds(None), 2.0)

        with patch.dict(
            os.environ,
            {
                "SKYBELL_THERMAL_PROTECTION": "true",
                "SKYBELL_MAX_SESSION_SECONDS": "240",
                "SKYBELL_REOPEN_COOLDOWN_SECONDS": "3.5",
            },
        ):
            self.assertEqual(_resolve_max_session_seconds(None), 240.0)
            self.assertEqual(_resolve_max_session_seconds(90.0), 90.0)
            self.assertIsNone(_resolve_max_session_seconds(0.0))
            self.assertEqual(_resolve_reopen_cooldown_seconds(None), 3.5)
            self.assertEqual(_resolve_reopen_cooldown_seconds(0.0), 0.0)

        with patch.dict(os.environ, {"SKYBELL_MAX_SESSION_SECONDS": "0"}):
            self.assertIsNone(_resolve_max_session_seconds(None))

        parser = build_parser()
        s_args = parser.parse_args(["stream", "--duration", "120", "--reopen-cooldown", "4"])
        self.assertEqual(s_args.duration, 120.0)
        self.assertEqual(s_args.reopen_cooldown, 4.0)

    def test_stream_prewarmer_thermal_cooldown_and_press_bypass(self) -> None:
        state = {"requests": 0, "connected": threading.Event(), "closed": threading.Event()}

        class CooldownHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                state["requests"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.end_headers()
                state["connected"].set()
                try:
                    for _ in range(100):
                        self.wfile.write(b"0123456789abcdef" * 32)
                        self.wfile.flush()
                        time.sleep(0.05)
                except OSError:
                    pass
                finally:
                    state["closed"].set()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CooldownHandler)
        port = httpd.server_address[1]
        srv_t = threading.Thread(target=httpd.serve_forever, daemon=True)
        srv_t.start()

        prewarmer = StreamPrewarmer(
            f"http://127.0.0.1:{port}/api/stream.mp4?src=skybell_doorbell",
            hold_seconds=1.0,
            max_session_seconds=1.0,
            cooldown_seconds=5.0,
            cooldown_bypass_events=("press",),
            trigger_events=("motion", "press"),
            retry_delay_seconds=0.5,
        )
        motion_ev = classify_alarm_push({"EventTypeId": "15", "DeviceType": "11", "DeviceId": "5001"})
        press_ev = classify_alarm_push({"EventTypeId": "136", "DeviceType": "11", "DeviceId": "5001"})

        try:
            # First motion hits the 1.0s max cap and finishes -> enters 5.0s thermal cooldown
            self.assertTrue(prewarmer.trigger(motion_ev))
            self.assertTrue(state["connected"].wait(2.0))
            self.assertTrue(state["closed"].wait(2.5))
            time.sleep(0.15)
            self.assertFalse(prewarmer.is_active)
            self.assertGreater(prewarmer.cooldown_remaining_seconds, 2.0)

            # Another motion event during cooldown is skipped
            self.assertFalse(prewarmer.trigger(motion_ev))
            self.assertEqual(state["requests"], 1)

            # A real doorbell button press bypasses cooldown immediately
            state["connected"].clear()
            self.assertTrue(prewarmer.trigger(press_ev))
            self.assertTrue(state["connected"].wait(2.0))
            self.assertEqual(state["requests"], 2)
        finally:
            prewarmer.close()
            httpd.shutdown()
            httpd.server_close()
            srv_t.join(timeout=2.0)

    def test_persistent_stream_keeper_thermal_cooldown_after_healthy_session(self) -> None:
        timestamps: list[float] = []
        second_connected = threading.Event()

        class HealthyCloseHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                timestamps.append(time.monotonic())
                req_no = len(timestamps)
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.end_headers()
                if req_no == 1:
                    # Stay connected for 0.35s (> healthy_session_threshold_seconds=0.2s) then close cleanly
                    for _ in range(7):
                        self.wfile.write(b"0123456789abcdef" * 16)
                        self.wfile.flush()
                        time.sleep(0.05)
                    return
                second_connected.set()
                try:
                    for _ in range(40):
                        self.wfile.write(b"0123456789abcdef" * 16)
                        self.wfile.flush()
                        time.sleep(0.05)
                except OSError:
                    pass

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), HealthyCloseHandler)
        port = httpd.server_address[1]
        srv_t = threading.Thread(target=httpd.serve_forever, daemon=True)
        srv_t.start()

        keeper = PersistentStreamKeeper(
            f"http://127.0.0.1:{port}/api/stream.mp4?src=skybell_doorbell",
            startup_delay_seconds=0.0,
            retry_delay_seconds=0.5,
            max_retry_delay_seconds=2.0,
            cooldown_seconds=0.9,
            healthy_session_threshold_seconds=0.2,
        )
        stop_event = threading.Event()
        t = threading.Thread(target=keeper.run_forever, args=(stop_event,), daemon=True)
        t.start()
        try:
            self.assertTrue(second_connected.wait(4.0))
            self.assertEqual(len(timestamps), 2)
            # Gap between request 1 start (~0.35s stream) and request 2 start should include ~0.9s cooldown
            gap = timestamps[1] - timestamps[0]
            self.assertGreaterEqual(gap, 1.15)
            stop_event.set()
            keeper.close_active()
            t.join(timeout=2.0)
        finally:
            stop_event.set()
            keeper.close_active()
            httpd.shutdown()
            httpd.server_close()
            srv_t.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
