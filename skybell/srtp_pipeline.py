"""GStreamer SRTP receiver for Alarm.com SkyBell (H.264 video + 1-way audio).

Mirrors Alarm.com's native SrtpStreamImpl pipeline:
  1. UDP NAT hole-punching from local RTP ports to the Alarm.com relay so it
     learns our external UDP mapping.
  2. RFC 3711 SRTP decryption (AES_CM_128 / HMAC_SHA1_80) for H.264 video
     (payload 96) and 1-way audio (payload 97: SkyBell S16LE 8 kHz L16 PCM, or
     Opus 48 kHz if signaled in SDP).
  3. Symmetric RTCP receiver reports back to relay_port + 1 to keep the stream
     alive.
  4. Zero-transcode H.264 video + AAC audio muxed as MPEG-TS to stdout (or file)
     for consumption by go2rtc / Home Assistant.
"""

from __future__ import annotations

import logging
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .backchannel import BackchannelSocketServer, DEFAULT_FRAME_MS
from .mws import SrtpEndpoint

log = logging.getLogger(__name__)

_CIPHER_MAP = {
    "AES_CM_128": "aes-128-icm",
    "AES_128_ICM": "aes-128-icm",
    "AES_256_ICM": "aes-256-icm",
    "NULL": "null",
}

_AUTH_MAP = {
    "HMAC_SHA1_80": "hmac-sha1-80",
    "HMAC_SHA1_32": "hmac-sha1-32",
    "NULL": "null",
}


@dataclass(frozen=True)
class ParsedSdpMedia:
    video_pt: int = 96
    audio_pt: int = 97
    audio_codec: str = "S16LE"  # "S16LE" | "L16" | "OPUS"
    audio_clock_rate: int = 8000
    audio_channels: int = 1


def parse_sdp_media(sdp: str, fallback_audio_channels: int = 1) -> ParsedSdpMedia:
    """Extract video/audio RTP payload types and audio codec from SkyBell SDP."""
    video_pt = 96
    audio_pt = 97
    audio_codec = "S16LE"
    audio_clock_rate = 8000
    audio_channels = max(1, fallback_audio_channels)

    section = ""
    for raw_line in sdp.splitlines():
        line = raw_line.strip()
        if line.startswith("m=video"):
            section = "video"
        elif line.startswith("m=audio"):
            section = "audio"
        elif line.startswith("a=rtpmap:"):
            m = re.match(r"a=rtpmap:(\d+)\s+([^/\s]+)/(\d+)(?:/(\d+))?", line)
            if not m:
                continue
            pt = int(m.group(1))
            codec = m.group(2).upper()
            rate = int(m.group(3))
            if section == "video" and codec == "H264":
                video_pt = pt
            elif section == "audio":
                audio_pt = pt
                audio_codec = codec
                audio_clock_rate = rate
                # Note: Alarm.com's SkyBell SDP often says S16LE/8000/2 even when
                # the XML `ac` attribute is 1. Prefer `ac` for S16LE/L16 unless
                # explicitly overridden; for OPUS use SDP channel count if given.
                if codec == "OPUS" and m.group(4):
                    audio_channels = int(m.group(4))

    return ParsedSdpMedia(
        video_pt=video_pt,
        audio_pt=audio_pt,
        audio_codec=audio_codec,
        audio_clock_rate=audio_clock_rate,
        audio_channels=audio_channels,
    )


def _gst_cipher(name: str) -> str:
    return _CIPHER_MAP.get(name.upper(), "aes-128-icm")


def _gst_auth(name: str) -> str:
    return _AUTH_MAP.get(name.upper(), "hmac-sha1-80")


def _build_srtp_video_caps(ep: SrtpEndpoint, media: ParsedSdpMedia) -> str:
    cipher = _gst_cipher(ep.video_cipher)
    auth = _gst_auth(ep.video_auth)
    return (
        f"application/x-srtp,media=(string)video,clock-rate=(int)90000,"
        f"encoding-name=(string)H264,payload=(int){media.video_pt},"
        f"srtp-key=(buffer){ep.video_key_hex},"
        f"srtp-cipher=(string){cipher},srtp-auth=(string){auth},"
        f"srtcp-cipher=(string){cipher},srtcp-auth=(string){auth},"
        f"roc=(uint)0"
    )


def _build_srtp_audio_caps(
    ep: SrtpEndpoint, media: ParsedSdpMedia, channels: int
) -> str:
    cipher = _gst_cipher(ep.audio_cipher)
    auth = _gst_auth(ep.audio_auth)
    encoding = "OPUS" if media.audio_codec == "OPUS" else "L16"
    rate = 48000 if encoding == "OPUS" else media.audio_clock_rate
    return (
        f"application/x-srtp,media=(string)audio,clock-rate=(int){rate},"
        f"encoding-name=(string){encoding},channels=(int){channels},"
        f"payload=(int){media.audio_pt},"
        f"srtp-key=(buffer){ep.audio_key_hex},"
        f"srtp-cipher=(string){cipher},srtp-auth=(string){auth},"
        f"srtcp-cipher=(string){cipher},srtcp-auth=(string){auth},"
        f"roc=(uint)0"
    )


def _build_tx_audio_caps(media: ParsedSdpMedia, channels: int) -> str:
    """Build appsrc caps for outbound 2-way audio pushed from go2rtc (S16LE 8 kHz).

    For SkyBell L16 models, stock ``rtpL16pay`` expects ``S16BE`` and copies raw
    PCM bytes straight into RTP without swapping. Tagging our incoming ``S16LE``
    bytes as ``S16BE`` reproduces Alarm.com's custom ``skyL16pay`` element.
    """
    if media.audio_codec == "OPUS":
        return (
            f"audio/x-raw,format=(string)S16LE,layout=(string)interleaved,"
            f"rate=(int)8000,channels=(int){channels}"
        )
    return (
        f"audio/x-raw,format=(string)S16BE,layout=(string)interleaved,"
        f"rate=(int){media.audio_clock_rate},channels=(int){channels}"
    )


def run_srtp_stream(
    endpoint: SrtpEndpoint,
    *,
    enable_audio: bool = True,
    audio_channels_override: int | None = None,
    base_port: int = 5004,
    bind_address: str = "0.0.0.0",
    output_path: str | None = None,
    timeout_seconds: int = 15,
    max_duration_seconds: float | None = None,
    backend: str = "auto",
    backchannel_sock: str | None = None,
    talk_gain: float = 1.0,
    duck_on_talk: bool = False,
    talk_keepalive_silence: bool = False,
    on_stop: Callable[[], None] | None = None,
) -> int:
    """Run the SRTP receive pipeline until stopped or timed out.

    Backends:
      - ``gstreamer`` (preferred, used in Linux Docker): PyGObject GStreamer
        with shared Gio.Socket NAT hole-punching and native SkyBell S16LE
        audio support, falling back to ``gst-launch-1.0``.
      - ``ffmpeg``: uses ffmpeg's built-in SRTP protocol (handy for quick video
        testing on macOS without GStreamer; note ffmpeg's RTP L16 demuxer
        expects big-endian S16BE, so GStreamer is recommended for 1-way audio).
      - ``auto``: tries PyGObject GStreamer -> gst-launch-1.0 -> ffmpeg.
    """
    media = parse_sdp_media(endpoint.sdp, fallback_audio_channels=endpoint.audio_channels)
    audio_channels = (
        audio_channels_override
        if audio_channels_override is not None
        else media.audio_channels
    )
    use_audio = bool(enable_audio and endpoint.audio_host and endpoint.audio_key_hex)

    log.info(
        "Starting SkyBell SRTP pipeline (backend=%s): video=%s:%d (pt=%d) audio=%s (%s:%d pt=%d codec=%s rate=%d ch=%d) local_base_port=%d",
        backend,
        endpoint.video_host,
        endpoint.video_port,
        media.video_pt,
        "enabled" if use_audio else "disabled",
        endpoint.audio_host,
        endpoint.audio_port,
        media.audio_pt,
        media.audio_codec,
        media.audio_clock_rate,
        audio_channels,
        base_port,
    )

    if backend == "ffmpeg":
        return _run_with_ffmpeg(
            endpoint=endpoint,
            media=media,
            use_audio=use_audio,
            audio_channels=audio_channels,
            base_port=base_port,
            bind_address=bind_address,
            output_path=output_path,
            max_duration_seconds=max_duration_seconds,
            on_stop=on_stop,
        )

    try:
        import gi  # type: ignore[import-not-found]

        gi.require_version("Gst", "1.0")
        gi.require_version("GLib", "2.0")
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib, Gst  # type: ignore[import-not-found]

        return _run_with_gi(
            Gst=Gst,
            GLib=GLib,
            Gio=Gio,
            endpoint=endpoint,
            media=media,
            use_audio=use_audio,
            audio_channels=audio_channels,
            base_port=base_port,
            bind_address=bind_address,
            output_path=output_path,
            timeout_seconds=timeout_seconds,
            max_duration_seconds=max_duration_seconds,
            backchannel_sock=backchannel_sock,
            talk_gain=talk_gain,
            duck_on_talk=duck_on_talk,
            talk_keepalive_silence=talk_keepalive_silence,
            on_stop=on_stop,
        )
    except ImportError:
        import shutil

        if shutil.which("gst-launch-1.0"):
            log.info("PyGObject (gi) not installed; falling back to gst-launch-1.0")
            return _run_with_gst_launch(
                endpoint=endpoint,
                media=media,
                use_audio=use_audio,
                audio_channels=audio_channels,
                base_port=base_port,
                bind_address=bind_address,
                output_path=output_path,
                timeout_seconds=timeout_seconds,
                max_duration_seconds=max_duration_seconds,
                on_stop=on_stop,
            )
        if backend == "auto" and shutil.which("ffmpeg"):
            log.warning(
                "GStreamer not found; falling back to ffmpeg. "
                "Use GStreamer (or the Docker image) for proper SkyBell S16LE 1-way audio."
            )
            return _run_with_ffmpeg(
                endpoint=endpoint,
                media=media,
                use_audio=use_audio,
                audio_channels=audio_channels,
                base_port=base_port,
                bind_address=bind_address,
                output_path=output_path,
                max_duration_seconds=max_duration_seconds,
                on_stop=on_stop,
            )
        raise RuntimeError(
            "Neither GStreamer (python3-gi / gst-launch-1.0) nor ffmpeg was found in PATH."
        )


def _create_bound_gio_udp_socket(Gio: object, bind_address: str, port: int):
    sock = Gio.Socket.new(  # type: ignore[attr-defined]
        Gio.SocketFamily.IPV4,  # type: ignore[attr-defined]
        Gio.SocketType.DATAGRAM,  # type: ignore[attr-defined]
        Gio.SocketProtocol.UDP,  # type: ignore[attr-defined]
    )
    inet_addr = Gio.InetAddress.new_from_string(bind_address)  # type: ignore[attr-defined]
    sock_addr = Gio.InetSocketAddress.new(inet_addr, port)  # type: ignore[attr-defined]
    sock.bind(sock_addr, True)
    return sock


def _make_element(Gst: object, factory: str, name: str | None = None):
    el = Gst.ElementFactory.make(factory, name)  # type: ignore[attr-defined]
    if el is None:
        raise RuntimeError(
            f"GStreamer element '{factory}' is unavailable. "
            "Install gstreamer1.0-plugins-good, gstreamer1.0-plugins-bad, and gstreamer1.0-libav."
        )
    return el


class _PadHold:
    """Thread-safe one-shot GStreamer pad hold with timeout and teardown cleanup."""

    def __init__(
        self, pad: object, source_remove: Callable[[int], object] | None = None
    ) -> None:
        self._pad = pad
        self._source_remove = source_remove
        self._lock = threading.Lock()
        self._probe_id: int | None = None
        self._timeout_id: int | None = None

    def arm(
        self,
        probe_type: object,
        callback: Callable[[object, object], object],
        *,
        timeout_ms: int | None = None,
        timeout_add: Callable[[int, Callable[[], bool]], int] | None = None,
    ) -> None:
        with self._lock:
            self._probe_id = self._pad.add_probe(probe_type, callback)  # type: ignore[attr-defined]
            if timeout_ms is not None and timeout_add is not None:
                self._timeout_id = timeout_add(timeout_ms, self._on_timeout)

    def _on_timeout(self) -> bool:
        self.release(from_timeout=True)
        return False

    def release(self, *, from_timeout: bool = False) -> bool:
        with self._lock:
            probe_id = self._probe_id
            self._probe_id = None
            timeout_id = None if from_timeout else self._timeout_id
            self._timeout_id = None
        if timeout_id is not None and self._source_remove is not None:
            try:
                self._source_remove(timeout_id)
            except Exception:  # noqa: BLE001
                pass
        if probe_id is not None:
            self._pad.remove_probe(probe_id)  # type: ignore[attr-defined]
            return True
        return False


def _run_with_gi(
    *,
    Gst: object,
    GLib: object,
    Gio: object,
    endpoint: SrtpEndpoint,
    media: ParsedSdpMedia,
    use_audio: bool,
    audio_channels: int,
    base_port: int,
    bind_address: str,
    output_path: str | None,
    timeout_seconds: int,
    max_duration_seconds: float | None,
    backchannel_sock: str | None = None,
    talk_gain: float = 1.0,
    duck_on_talk: bool = False,
    talk_keepalive_silence: bool = False,
    on_stop: Callable[[], None] | None,
) -> int:
    Gst.init(None)  # type: ignore[attr-defined]

    v_rtp_port = base_port
    v_rtcp_port = base_port + 1
    a_rtp_port = base_port + 2
    a_rtcp_port = base_port + 3

    v_rtp_sock = _create_bound_gio_udp_socket(Gio, bind_address, v_rtp_port)
    v_rtcp_sock = _create_bound_gio_udp_socket(Gio, bind_address, v_rtcp_port)
    a_rtp_sock = _create_bound_gio_udp_socket(Gio, bind_address, a_rtp_port) if use_audio else None
    a_rtcp_sock = _create_bound_gio_udp_socket(Gio, bind_address, a_rtcp_port) if use_audio else None

    pipeline = Gst.Pipeline.new("skybell-srtp")  # type: ignore[attr-defined]

    rtpbin = _make_element(Gst, "rtpbin", "rtpbin")
    rtpbin.set_property("buffer-mode", 1)  # slave
    rtpbin.set_property("rtcp-sync", 2)  # rtp-info
    rtpbin.set_property("autoremove", True)
    rtpbin.set_property("max-dropout-time", 4000)

    # Video SRTP receive
    v_udpsrc = _make_element(Gst, "udpsrc", "video_udp_src")
    v_udpsrc.set_property("socket", v_rtp_sock)
    v_udpsrc.set_property("close-socket", False)
    v_udpsrc.set_property("timeout", int(timeout_seconds * 1_000_000_000))
    # Stamp video with arrival time. SkyBell's RTP timestamps jump mid-stream
    # (every few seconds), which made rtpjitterbuffer emit PTS values hours in
    # the future and stalled mpegtsmux; arrival time is monotonic.
    v_udpsrc.set_property("do-timestamp", True)
    v_udpsrc.set_property(
        "caps", Gst.Caps.from_string(_build_srtp_video_caps(endpoint, media))  # type: ignore[attr-defined]
    )
    # Decrypted video is split: one branch goes straight to the depayloader
    # (arrival-time stamped), the other feeds rtpbin session 0 only so RTCP
    # receiver reports keep being sent to the relay.
    v_tee = _make_element(Gst, "tee", "v_tee")
    v_tee_q_media = _make_element(Gst, "queue", "v_tee_q_media")
    for _prop in ("max-size-buffers", "max-size-bytes", "max-size-time"):
        v_tee_q_media.set_property(_prop, 0)
    v_tee_q_rtcp = _make_element(Gst, "queue", "v_tee_q_rtcp")
    v_tee_q_rtcp.set_property("leaky", 2)  # downstream
    v_rtp_discard = _make_element(Gst, "fakesink", "v_rtp_discard")
    v_rtp_discard.set_property("sync", False)
    v_rtp_discard.set_property("async", False)

    v_srtpdec = _make_element(Gst, "srtpdec", "video_srtpdec")

    # Video RTCP in/out
    v_rtcp_src = _make_element(Gst, "udpsrc", "video_rtcp_src")
    v_rtcp_src.set_property("socket", v_rtcp_sock)
    v_rtcp_src.set_property("close-socket", False)

    v_rtcp_sink = _make_element(Gst, "udpsink", "video_rtcp_sink")
    v_rtcp_sink.set_property("host", endpoint.video_host)
    v_rtcp_sink.set_property("port", endpoint.video_port + 1)
    v_rtcp_sink.set_property("socket", v_rtcp_sock)
    v_rtcp_sink.set_property("close-socket", False)
    v_rtcp_sink.set_property("sync", False)
    v_rtcp_sink.set_property("async", False)

    # Video decode/parse branch (H.264 passthrough)
    v_depay = _make_element(Gst, "rtph264depay", "v_depay")
    v_parse = _make_element(Gst, "h264parse", "v_parse")
    v_parse.set_property("config-interval", -1)
    v_queue = _make_element(Gst, "queue", "v_queue")

    # MPEG-TS mux + sink
    mux = _make_element(Gst, "mpegtsmux", "mux")
    mux.set_property("alignment", 7)
    try:
        mux.set_property("latency", 200_000_000)
    except TypeError:
        pass
    if output_path:
        sink = _make_element(Gst, "filesink", "sink")
        sink.set_property("location", output_path)
    else:
        sink = _make_element(Gst, "fdsink", "sink")
        sink.set_property("fd", 1)
    sink.set_property("sync", False)

    for el in (
        rtpbin,
        v_udpsrc,
        v_srtpdec,
        v_rtcp_src,
        v_rtcp_sink,
        v_tee,
        v_tee_q_media,
        v_tee_q_rtcp,
        v_rtp_discard,
        v_depay,
        v_parse,
        v_queue,
        mux,
        sink,
    ):
        pipeline.add(el)

    assert (
        v_udpsrc.get_static_pad("src").link(v_srtpdec.get_static_pad("rtp_sink"))
        == Gst.PadLinkReturn.OK  # type: ignore[attr-defined]
    )
    assert (
        v_srtpdec.get_static_pad("rtp_src").link(v_tee.get_static_pad("sink"))
        == Gst.PadLinkReturn.OK  # type: ignore[attr-defined]
    )
    assert v_tee.link(v_tee_q_media)
    assert v_tee_q_media.link(v_depay)
    assert v_tee.link(v_tee_q_rtcp)
    assert (
        v_tee_q_rtcp.get_static_pad("src").link(
            rtpbin.request_pad_simple("recv_rtp_sink_0")
        )
        == Gst.PadLinkReturn.OK  # type: ignore[attr-defined]
    )
    v_srtp_caps = Gst.Caps.from_string(_build_srtp_video_caps(endpoint, media))  # type: ignore[attr-defined]
    v_srtpdec.connect("request-key", lambda _dec, _ssrc: v_srtp_caps)

    assert (
        v_rtcp_src.get_static_pad("src").link(
            rtpbin.request_pad_simple("recv_rtcp_sink_0")
        )
        == Gst.PadLinkReturn.OK  # type: ignore[attr-defined]
    )
    assert (
        rtpbin.request_pad_simple("send_rtcp_src_0").link(
            v_rtcp_sink.get_static_pad("sink")
        )
        == Gst.PadLinkReturn.OK  # type: ignore[attr-defined]
    )

    assert v_depay.link(v_parse)
    assert v_parse.link(v_queue)
    assert v_queue.link(mux)
    assert mux.link(sink)

    # Audio branch (1-way listen + optional 2-way SRTP talkback)
    a_depay = None
    a_queue = None
    a_rx_vol = None
    a_tx_src = None
    if use_audio and a_rtp_sock is not None and a_rtcp_sock is not None:
        a_srtp_caps = Gst.Caps.from_string(  # type: ignore[attr-defined]
            _build_srtp_audio_caps(endpoint, media, audio_channels)
        )
        a_udpsrc = _make_element(Gst, "udpsrc", "audio_udp_src")
        a_udpsrc.set_property("socket", a_rtp_sock)
        a_udpsrc.set_property("close-socket", False)
        a_udpsrc.set_property("caps", a_srtp_caps)
        a_srtpdec = _make_element(Gst, "srtpdec", "audio_srtpdec")
        a_srtpdec.connect("request-key", lambda _dec, _ssrc: a_srtp_caps)

        a_rtcp_src = _make_element(Gst, "udpsrc", "audio_rtcp_src")
        a_rtcp_src.set_property("socket", a_rtcp_sock)
        a_rtcp_src.set_property("close-socket", False)

        a_rtcp_sink = _make_element(Gst, "udpsink", "audio_rtcp_sink")
        a_rtcp_sink.set_property("host", endpoint.audio_host)
        a_rtcp_sink.set_property("port", endpoint.audio_port + 1)
        a_rtcp_sink.set_property("socket", a_rtcp_sock)
        a_rtcp_sink.set_property("close-socket", False)
        a_rtcp_sink.set_property("sync", False)
        a_rtcp_sink.set_property("async", False)

        a_convert = _make_element(Gst, "audioconvert", "a_convert")
        a_resample = _make_element(Gst, "audioresample", "a_resample")
        a_res_caps = _make_element(Gst, "capsfilter", "a_res_caps")
        a_res_caps.set_property(
            "caps",
            Gst.Caps.from_string(  # type: ignore[attr-defined]
                "audio/x-raw,rate=(int)48000,channels=(int)1"
            ),
        )
        if duck_on_talk:
            a_rx_vol = _make_element(Gst, "volume", "a_rx_vol")
        a_enc = _make_element(Gst, "avenc_aac", "a_enc")
        a_enc.set_property("bitrate", 64000)
        a_parse = _make_element(Gst, "aacparse", "a_parse")
        a_queue = _make_element(Gst, "queue", "a_queue")

        audio_chain: list[object] = [
            a_udpsrc,
            a_srtpdec,
            a_rtcp_src,
            a_rtcp_sink,
            a_convert,
            a_resample,
            a_res_caps,
            a_enc,
            a_parse,
            a_queue,
        ]
        if a_rx_vol is not None:
            audio_chain.append(a_rx_vol)

        if media.audio_codec == "OPUS":
            a_depay = _make_element(Gst, "rtpopusdepay", "a_depay")
            a_dec = _make_element(Gst, "opusdec", "a_dec")
            audio_chain.extend([a_depay, a_dec])
            for el in audio_chain:
                pipeline.add(el)
            assert a_depay.link(a_dec)
            assert a_dec.link(a_convert)
        else:
            # SkyBell sends little-endian S16LE inside RTP L16 payload 97.
            # Stock rtpL16depay strips the RTP header without swapping bytes and
            # tags the output S16BE; capssetter re-tags it as S16LE in-place.
            a_depay = _make_element(Gst, "rtpL16depay", "a_depay")
            a_capsset = _make_element(Gst, "capssetter", "a_capsset")
            a_capsset.set_property(
                "caps",
                Gst.Caps.from_string(  # type: ignore[attr-defined]
                    f"audio/x-raw,format=(string)S16LE,layout=(string)interleaved,"
                    f"rate=(int){media.audio_clock_rate},channels=(int){audio_channels}"
                ),
            )
            a_capsset.set_property("replace", False)
            audio_chain.extend([a_depay, a_capsset])
            for el in audio_chain:
                pipeline.add(el)
            assert a_depay.link(a_capsset)
            assert a_capsset.link(a_convert)

        assert (
            a_udpsrc.get_static_pad("src").link(a_srtpdec.get_static_pad("rtp_sink"))
            == Gst.PadLinkReturn.OK  # type: ignore[attr-defined]
        )
        assert (
            a_srtpdec.get_static_pad("rtp_src").link(
                rtpbin.request_pad_simple("recv_rtp_sink_1")
            )
            == Gst.PadLinkReturn.OK  # type: ignore[attr-defined]
        )
        assert (
            a_rtcp_src.get_static_pad("src").link(
                rtpbin.request_pad_simple("recv_rtcp_sink_1")
            )
            == Gst.PadLinkReturn.OK  # type: ignore[attr-defined]
        )
        assert (
            rtpbin.request_pad_simple("send_rtcp_src_1").link(
                a_rtcp_sink.get_static_pad("sink")
            )
            == Gst.PadLinkReturn.OK  # type: ignore[attr-defined]
        )

        assert a_convert.link(a_resample)
        assert a_resample.link(a_res_caps)
        if a_rx_vol is not None:
            assert a_res_caps.link(a_rx_vol)
            assert a_rx_vol.link(a_enc)
        else:
            assert a_res_caps.link(a_enc)
        assert a_enc.link(a_parse)
        assert a_parse.link(a_queue)
        # Note: a_queue is linked dynamically to mux when audio RTP packets arrive
        # so mpegtsmux never stalls video if audio is delayed or muted.

        # Outbound SRTP audio (2-way talkback) sharing a_rtp_sock (port 5006)
        # and rtpbin session 1 (RTCP on port 5007).
        if backchannel_sock:
            tx_rate = 8000 if media.audio_codec == "OPUS" else media.audio_clock_rate
            tx_frame_bytes = 2 * audio_channels * (tx_rate * DEFAULT_FRAME_MS // 1000)

            a_tx_src = _make_element(Gst, "appsrc", "a_tx_src")
            a_tx_src.set_property("is-live", True)
            a_tx_src.set_property("format", Gst.Format.TIME)  # type: ignore[attr-defined]
            a_tx_src.set_property("do-timestamp", True)
            a_tx_src.set_property("block", False)
            a_tx_src.set_property("max-bytes", tx_frame_bytes * 25)
            a_tx_src.set_property(
                "caps",
                Gst.Caps.from_string(_build_tx_audio_caps(media, audio_channels)),  # type: ignore[attr-defined]
            )

            a_srtpenc = _make_element(Gst, "srtpenc", "audio_srtpenc")
            raw_audio_key = bytes.fromhex(endpoint.audio_key_hex)
            key_buf = Gst.Buffer.new_allocate(None, len(raw_audio_key), None)  # type: ignore[attr-defined]
            key_buf.fill(0, raw_audio_key)
            a_srtpenc.set_property("key", key_buf)
            a_cipher = _gst_cipher(endpoint.audio_cipher)
            a_auth = _gst_auth(endpoint.audio_auth)
            for _prop, _val in (
                ("rtp-cipher", a_cipher),
                ("rtp-auth", a_auth),
                ("rtcp-cipher", a_cipher),
                ("rtcp-auth", a_auth),
            ):
                if hasattr(Gst, "util_set_object_arg"):
                    Gst.util_set_object_arg(a_srtpenc, _prop, _val)  # type: ignore[attr-defined]
                else:
                    a_srtpenc.set_property(_prop, _val)

            a_udp_sink = _make_element(Gst, "udpsink", "audio_udp_sink")
            a_udp_sink.set_property("host", endpoint.audio_host)
            a_udp_sink.set_property("port", endpoint.audio_port)
            a_udp_sink.set_property("socket", a_rtp_sock)
            a_udp_sink.set_property("close-socket", False)
            a_udp_sink.set_property("sync", False)
            a_udp_sink.set_property("async", False)

            tx_elements: list[object] = [a_tx_src, a_srtpenc, a_udp_sink]
            if media.audio_codec == "OPUS":
                a_tx_conv = _make_element(Gst, "audioconvert", "a_tx_conv")
                a_tx_res = _make_element(Gst, "audioresample", "a_tx_res")
                a_tx_enc = _make_element(Gst, "opusenc", "a_tx_enc")
                a_tx_pay = _make_element(Gst, "rtpopuspay", "a_tx_pay")
                tx_elements.extend([a_tx_conv, a_tx_res, a_tx_enc, a_tx_pay])
                for el in tx_elements:
                    pipeline.add(el)
                assert a_tx_src.link(a_tx_conv)
                assert a_tx_conv.link(a_tx_res)
                assert a_tx_res.link(a_tx_enc)
                assert a_tx_enc.link(a_tx_pay)
            else:
                a_tx_pay = _make_element(Gst, "rtpL16pay", "a_tx_pay")
                a_tx_pay.set_property("min-ptime", DEFAULT_FRAME_MS * 1_000_000)
                a_tx_pay.set_property("max-ptime", DEFAULT_FRAME_MS * 1_000_000)
                tx_elements.append(a_tx_pay)
                for el in tx_elements:
                    pipeline.add(el)
                assert a_tx_src.link(a_tx_pay)

            a_tx_pay.set_property("pt", media.audio_pt)
            if endpoint.outgoing_audio_ssrc > 0:
                a_tx_pay.set_property("ssrc", endpoint.outgoing_audio_ssrc & 0xFFFFFFFF)

            assert (
                a_tx_pay.get_static_pad("src").link(
                    rtpbin.request_pad_simple("send_rtp_sink_1")
                )
                == Gst.PadLinkReturn.OK  # type: ignore[attr-defined]
            )
            send_rtp_src = rtpbin.get_static_pad("send_rtp_src_1")
            srtp_enc_sink = a_srtpenc.request_pad_simple("rtp_sink_0")
            assert send_rtp_src is not None and srtp_enc_sink is not None
            assert (
                send_rtp_src.link(srtp_enc_sink)
                == Gst.PadLinkReturn.OK  # type: ignore[attr-defined]
            )

            srtp_enc_src = a_srtpenc.get_static_pad("rtp_src_0")
            if srtp_enc_src is not None:
                assert (
                    srtp_enc_src.link(a_udp_sink.get_static_pad("sink"))
                    == Gst.PadLinkReturn.OK  # type: ignore[attr-defined]
                )
            else:
                def _on_srtpenc_pad(_el, pad) -> None:
                    if pad.get_name().startswith("rtp_src"):
                        sink_pad = a_udp_sink.get_static_pad("sink")
                        if not sink_pad.is_linked():
                            pad.link(sink_pad)

                a_srtpenc.connect("pad-added", _on_srtpenc_pad)

            log.info(
                "Enabled 2-way SRTP audio TX -> %s:%d (pt=%d ssrc=%d codec=%s sock=%s)",
                endpoint.audio_host,
                endpoint.audio_port,
                media.audio_pt,
                endpoint.outgoing_audio_ssrc,
                media.audio_codec,
                backchannel_sock,
            )

    linked_video = False
    linked_audio = False

    def on_pad_added(_bin, pad) -> None:
        nonlocal linked_video, linked_audio
        pad_name = pad.get_name()
        log.debug("rtpbin pad-added: %s", pad_name)
        if pad_name.startswith("recv_rtp_src_0_"):
            # rtpbin's copy of the video is only there for RTCP; discard it.
            sink_pad = v_rtp_discard.get_static_pad("sink")
            if not sink_pad.is_linked():
                pad.link(sink_pad)
        elif (
            pad_name.startswith("recv_rtp_src_1_")
            and a_depay is not None
            and a_queue is not None
            and not linked_audio
        ):
            if not a_queue.link(mux):
                log.error("Failed to link audio queue to mpegtsmux")
                return
            sink_pad = a_depay.get_static_pad("sink")
            res = pad.link(sink_pad)
            if res == Gst.PadLinkReturn.OK:  # type: ignore[attr-defined]
                linked_audio = True
                log.info("Linked SRTP audio pad %s -> AAC", pad_name)
                video_hold.release()
            else:
                log.error("Failed to link audio pad %s: %s", pad_name, res)

    # Hold video (queued, not dropped) until the audio track joins the mux, or
    # 3 s at most, so consumers that probe the MPEG-TS once at start (go2rtc)
    # see both tracks. Video usually arrives ~1 s before audio.
    video_hold = _PadHold(
        v_tee_q_media.get_static_pad("src"),
        source_remove=GLib.source_remove,  # type: ignore[attr-defined]
    )
    if a_depay is not None:
        video_hold.arm(
            Gst.PadProbeType.BLOCK_DOWNSTREAM,  # type: ignore[attr-defined]
            lambda _pad, _info: Gst.PadProbeReturn.OK,  # type: ignore[attr-defined]
            timeout_ms=3000,
            timeout_add=GLib.timeout_add,  # type: ignore[attr-defined]
        )

    rtpbin.connect("pad-added", on_pad_added)

    def on_first_video(_pad, _info):
        nonlocal linked_video
        if not linked_video:
            linked_video = True
            log.info("SRTP video flowing -> H.264 passthrough (arrival-time stamped)")
        return Gst.PadProbeReturn.REMOVE  # type: ignore[attr-defined]

    # Probe upstream of video_hold so video hole-punching stops immediately once
    # decrypted video RTP packets arrive rather than waiting for audio to unblock.
    v_tee.get_static_pad("sink").add_probe(
        Gst.PadProbeType.BUFFER, on_first_video  # type: ignore[attr-defined]
    )

    # Background NAT hole-punch sender sharing the exact same Gio.Sockets
    punch_stop = threading.Event()
    v_dest = Gio.InetSocketAddress.new(  # type: ignore[attr-defined]
        Gio.InetAddress.new_from_string(endpoint.video_host), endpoint.video_port  # type: ignore[attr-defined]
    )
    v_rtcp_dest = Gio.InetSocketAddress.new(  # type: ignore[attr-defined]
        Gio.InetAddress.new_from_string(endpoint.video_host), endpoint.video_port + 1  # type: ignore[attr-defined]
    )
    a_dest = (
        Gio.InetSocketAddress.new(  # type: ignore[attr-defined]
            Gio.InetAddress.new_from_string(endpoint.audio_host), endpoint.audio_port  # type: ignore[attr-defined]
        )
        if use_audio
        else None
    )
    a_rtcp_dest = (
        Gio.InetSocketAddress.new(  # type: ignore[attr-defined]
            Gio.InetAddress.new_from_string(endpoint.audio_host), endpoint.audio_port + 1  # type: ignore[attr-defined]
        )
        if use_audio
        else None
    )

    def hole_punch_loop() -> None:
        payload = b"\x00" * 8
        for i in range(40):
            if punch_stop.is_set() or (linked_video and (not use_audio or linked_audio)):
                break
            try:
                if not linked_video:
                    v_rtp_sock.send_to(v_dest, payload, None)
                    v_rtcp_sock.send_to(v_rtcp_dest, payload, None)
                if not linked_audio and a_rtp_sock is not None and a_dest is not None:
                    a_rtp_sock.send_to(a_dest, payload, None)
                    if a_rtcp_sock is not None and a_rtcp_dest is not None:
                        a_rtcp_sock.send_to(a_rtcp_dest, payload, None)
            except Exception as exc:  # noqa: BLE001
                log.debug("Hole-punch send error (#%d): %s", i, exc)
            punch_stop.wait(0.25 if i < 8 else 0.75)

    loop = GLib.MainLoop()  # type: ignore[attr-defined]
    exit_code = 0

    def stop_loop(code: int = 0) -> None:
        nonlocal exit_code
        if code != 0 and exit_code == 0:
            exit_code = code
        punch_stop.set()
        if loop.is_running():
            loop.quit()

    bus = pipeline.get_bus()
    bus.add_signal_watch()

    def on_bus_message(_bus, msg) -> None:
        mtype = msg.type
        if mtype == Gst.MessageType.ERROR:  # type: ignore[attr-defined]
            err, debug = msg.parse_error()
            log.error("GStreamer error: %s (debug: %s)", err, debug)
            stop_loop(1)
        elif mtype == Gst.MessageType.EOS:  # type: ignore[attr-defined]
            log.info("GStreamer EOS reached")
            stop_loop(0)
        elif mtype == Gst.MessageType.ELEMENT:  # type: ignore[attr-defined]
            struct = msg.get_structure()
            if struct and struct.get_name() == "GstUDPSrcTimeout":
                log.warning(
                    "SRTP video UDP timeout after %ds without packets", timeout_seconds
                )
                stop_loop(1)

    bus.connect("message", on_bus_message)

    def _sig_handler(signum, _frame) -> None:
        log.info("Received signal %d; stopping stream...", signum)
        GLib.idle_add(stop_loop, 0)  # type: ignore[attr-defined]

    prev_sigint = signal.signal(signal.SIGINT, _sig_handler)
    prev_sigterm = signal.signal(signal.SIGTERM, _sig_handler)
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, _sig_handler)

    if max_duration_seconds is not None and max_duration_seconds > 0:
        def _on_max_duration() -> bool:
            log.info(
                "Reached max stream session cap (%.0fs); closing stream cleanly to protect doorbell thermals.",
                max_duration_seconds,
            )
            stop_loop(0)
            return False

        GLib.timeout_add(  # type: ignore[attr-defined]
            int(max_duration_seconds * 1000), _on_max_duration
        )

    pipeline_active = threading.Event()
    backchannel_server: BackchannelSocketServer | None = None
    if a_tx_src is not None and backchannel_sock:
        tx_rate = 8000 if media.audio_codec == "OPUS" else media.audio_clock_rate
        tx_frame_ns = DEFAULT_FRAME_MS * 1_000_000

        def _push_tx_frame(frame: bytes) -> None:
            if not pipeline_active.is_set():
                return
            buf = Gst.Buffer.new_allocate(None, len(frame), None)  # type: ignore[attr-defined]
            buf.fill(0, frame)
            buf.duration = tx_frame_ns
            a_tx_src.emit("push-buffer", buf)

        def _on_talking_changed(active: bool) -> None:
            if a_rx_vol is not None and pipeline_active.is_set():
                GLib.idle_add(  # type: ignore[attr-defined]
                    lambda muted=active: (a_rx_vol.set_property("mute", muted), False)[1]
                )

        backchannel_server = BackchannelSocketServer(
            backchannel_sock,
            on_frame=_push_tx_frame,
            sample_rate=tx_rate,
            channels=audio_channels,
            frame_ms=DEFAULT_FRAME_MS,
            gain=talk_gain,
            keepalive_silence=talk_keepalive_silence,
            on_talking_changed=_on_talking_changed if a_rx_vol is not None else None,
        )

    punch_thread = threading.Thread(target=hole_punch_loop, daemon=True)
    try:
        pipeline.set_state(Gst.State.PLAYING)  # type: ignore[attr-defined]
        pipeline_active.set()
        if backchannel_server is not None:
            backchannel_server.start()
        punch_thread.start()
        loop.run()
    finally:
        pipeline_active.clear()
        punch_stop.set()
        if backchannel_server is not None:
            backchannel_server.stop()
        video_hold.release()
        pipeline.set_state(Gst.State.NULL)  # type: ignore[attr-defined]
        for s in (v_rtp_sock, v_rtcp_sock, a_rtp_sock, a_rtcp_sock):
            if s is not None:
                try:
                    s.close()
                except Exception:  # noqa: BLE001
                    pass
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)
        if on_stop is not None:
            on_stop()

    return exit_code


def _pre_hole_punch(
    endpoint: SrtpEndpoint,
    *,
    use_audio: bool,
    base_port: int,
    bind_address: str,
) -> None:
    """Send initial UDP NAT hole-punch packets from the local RTP ports before gst-launch."""
    sockets: list[tuple[socket.socket, tuple[str, int]]] = []
    try:
        vs = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        vs.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        vs.bind((bind_address, base_port))
        sockets.append((vs, (endpoint.video_host, endpoint.video_port)))

        v_rtcp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        v_rtcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        v_rtcp.bind((bind_address, base_port + 1))
        sockets.append((v_rtcp, (endpoint.video_host, endpoint.video_port + 1)))

        if use_audio:
            asock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            asock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            asock.bind((bind_address, base_port + 2))
            sockets.append((asock, (endpoint.audio_host, endpoint.audio_port)))

            a_rtcp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            a_rtcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            a_rtcp.bind((bind_address, base_port + 3))
            sockets.append((a_rtcp, (endpoint.audio_host, endpoint.audio_port + 1)))

        for _ in range(4):
            for s, dest in sockets:
                s.sendto(b"\x00" * 8, dest)
            time.sleep(0.05)
    finally:
        for s, _ in sockets:
            s.close()


def _run_with_gst_launch(
    *,
    endpoint: SrtpEndpoint,
    media: ParsedSdpMedia,
    use_audio: bool,
    audio_channels: int,
    base_port: int,
    bind_address: str,
    output_path: str | None,
    timeout_seconds: int,
    max_duration_seconds: float | None,
    on_stop: Callable[[], None] | None,
) -> int:
    _pre_hole_punch(
        endpoint, use_audio=use_audio, base_port=base_port, bind_address=bind_address
    )

    v_caps = _build_srtp_video_caps(endpoint, media)
    sink_args = (
        ["filesink", f"location={output_path}", "sync=false"]
        if output_path
        else ["fdsink", "fd=1", "sync=false"]
    )

    cmd = [
        "gst-launch-1.0",
        "-q",
        "rtpbin",
        "name=rtpbin",
        "buffer-mode=1",
        "rtcp-sync=2",
        "autoremove=true",
        "max-dropout-time=4000",
        "mpegtsmux",
        "name=mux",
        "alignment=7",
        "!",
        *sink_args,
        "udpsrc",
        f"address={bind_address}",
        f"port={base_port}",
        f"timeout={int(timeout_seconds * 1_000_000_000)}",
        "do-timestamp=true",
        "!",
        v_caps,
        "!",
        "srtpdec",
        "!",
        "tee",
        "name=vtee",
        "vtee.",
        "!",
        "queue",
        "max-size-buffers=0",
        "max-size-bytes=0",
        "max-size-time=0",
        "!",
        "rtph264depay",
        "!",
        "h264parse",
        "config-interval=-1",
        "!",
        "queue",
        "!",
        "mux.",
        "vtee.",
        "!",
        "queue",
        "leaky=downstream",
        "!",
        "rtpbin.recv_rtp_sink_0",
        "udpsrc",
        f"address={bind_address}",
        f"port={base_port + 1}",
        "!",
        "rtpbin.recv_rtcp_sink_0",
        "rtpbin.send_rtcp_src_0",
        "!",
        "udpsink",
        f"host={endpoint.video_host}",
        f"port={endpoint.video_port + 1}",
        f"bind-port={base_port + 1}",
        "sync=false",
        "async=false",
        "rtpbin.",
        "!",
        "application/x-rtp,media=video,encoding-name=H264",
        "!",
        "fakesink",
        "sync=false",
        "async=false",
    ]

    if use_audio:
        a_caps = _build_srtp_audio_caps(endpoint, media, audio_channels)
        if media.audio_codec == "OPUS":
            a_depay_chain = [
                "application/x-rtp,media=audio,encoding-name=OPUS",
                "!",
                "rtpopusdepay",
                "!",
                "opusdec",
            ]
        else:
            a_depay_chain = [
                "application/x-rtp,media=audio,encoding-name=L16",
                "!",
                "rtpL16depay",
                "!",
                "capssetter",
                f"caps=audio/x-raw,format=(string)S16LE,layout=(string)interleaved,rate=(int){media.audio_clock_rate},channels=(int){audio_channels}",
                "replace=false",
            ]

        cmd.extend(
            [
                "udpsrc",
                f"address={bind_address}",
                f"port={base_port + 2}",
                "!",
                a_caps,
                "!",
                "srtpdec",
                "!",
                "rtpbin.recv_rtp_sink_1",
                "udpsrc",
                f"address={bind_address}",
                f"port={base_port + 3}",
                "!",
                "rtpbin.recv_rtcp_sink_1",
                "rtpbin.send_rtcp_src_1",
                "!",
                "udpsink",
                f"host={endpoint.audio_host}",
                f"port={endpoint.audio_port + 1}",
                f"bind-port={base_port + 3}",
                "sync=false",
                "async=false",
                "rtpbin.",
                "!",
                *a_depay_chain,
                "!",
                "audioconvert",
                "!",
                "audioresample",
                "!",
                "audio/x-raw,rate=48000,channels=1",
                "!",
                "avenc_aac",
                "bitrate=64000",
                "!",
                "aacparse",
                "!",
                "queue",
                "!",
                "mux.",
            ]
        )

    proc = subprocess.Popen(cmd, stdout=sys.stdout.buffer if not output_path else None)
    try:
        try:
            return proc.wait(timeout=max_duration_seconds)
        except subprocess.TimeoutExpired:
            log.info(
                "Reached max stream session cap (%.0fs); closing stream cleanly to protect doorbell thermals.",
                max_duration_seconds or 0.0,
            )
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            return 0
    except KeyboardInterrupt:
        proc.terminate()
        proc.wait(timeout=5)
        return 0
    finally:
        if proc.poll() is None:
            proc.terminate()
        if on_stop is not None:
            on_stop()


def _run_with_ffmpeg(
    *,
    endpoint: SrtpEndpoint,
    media: ParsedSdpMedia,
    use_audio: bool,
    audio_channels: int,
    base_port: int,
    bind_address: str,
    output_path: str | None,
    max_duration_seconds: float | None,
    on_stop: Callable[[], None] | None,
) -> int:
    """Fallback SRTP receiver using ffmpeg's native SRTP protocol."""
    sdp_lines = [
        "v=0",
        f"o=- 0 0 IN IP4 {bind_address}",
        "s=SkyBell",
        f"c=IN IP4 {bind_address}",
        "t=0 0",
        f"m=video {base_port} RTP/SAVP {media.video_pt}",
        f"a=rtpmap:{media.video_pt} H264/90000",
        f"a=fmtp:{media.video_pt} packetization-mode=1",
        f"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:{endpoint.video_key_b64}",
    ]
    include_audio_in_ffmpeg = False
    if use_audio and media.audio_codec == "OPUS":
        include_audio_in_ffmpeg = True
        sdp_lines.extend(
            [
                f"m=audio {base_port + 2} RTP/SAVP {media.audio_pt}",
                f"a=rtpmap:{media.audio_pt} opus/48000/{audio_channels}",
                f"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:{endpoint.audio_key_b64}",
            ]
        )
    elif use_audio:
        log.warning(
            "Skipping SkyBell S16LE audio in ffmpeg fallback (ffmpeg RTP L16 expects big-endian S16BE). "
            "Run with GStreamer / Docker for 1-way S16LE audio."
        )

    _pre_hole_punch(
        endpoint, use_audio=include_audio_in_ffmpeg, base_port=base_port, bind_address=bind_address
    )

    fd, sdp_tmp = tempfile.mkstemp(prefix="skybell-", suffix=".sdp")
    sdp_path = Path(sdp_tmp)
    try:
        os.chmod(sdp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(sdp_lines) + "\n")

        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-protocol_whitelist",
            "file,udp,rtp,srtp,crypto",
            "-i",
            str(sdp_path),
        ]
        if max_duration_seconds is not None and max_duration_seconds > 0:
            cmd.extend(["-t", str(max_duration_seconds)])
        cmd.extend(["-c:v", "copy"])
        if include_audio_in_ffmpeg:
            cmd.extend(["-c:a", "aac", "-ar", "48000", "-ac", "1", "-b:a", "64k"])
        else:
            cmd.append("-an")
        cmd.extend(["-f", "mpegts", output_path if output_path else "pipe:1"])

        proc = subprocess.Popen(
            cmd, stdout=sys.stdout.buffer if not output_path else None
        )
        try:
            return proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
            proc.wait(timeout=5)
            return 0
        finally:
            if proc.poll() is None:
                proc.terminate()
    finally:
        sdp_path.unlink(missing_ok=True)
        if on_stop is not None:
            on_stop()
