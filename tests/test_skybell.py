"""Unit tests for MWS XML parsing, SDP parsing, and GStreamer SRTP caps."""

from __future__ import annotations

import base64
import os
import socket
import struct
import threading
import time
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
from pathlib import Path
import tempfile

from skybell.apk_extract import decode_obfuscated_longs, encode_obfuscated_longs
from skybell.backchannel import (
    BackchannelSocketServer,
    forward_stdin_to_backchannel,
    generate_test_tone_pcm,
    scale_pcm_s16le,
)
from skybell.cli import build_parser
from skybell.mws import (
    LiveVideoDeviceType,
    MwsClient,
    StreamProtocol,
    _redact_attrs,
)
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


if __name__ == "__main__":
    unittest.main()
