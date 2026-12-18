"""Local Unix-socket backchannel server and stdin/tone client for SkyBell 2-way audio.

Bridges go2rtc's write-only backchannel exec source (`#backchannel=1#format=pcm#audio=PCML/8000`)
into the running `skybell stream` process that owns the Alarm.com SRTP session and local UDP
audio socket (port 5006).
"""

from __future__ import annotations

import array
import errno
import logging
import math
import os
import select
import signal
import socket
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)

DEFAULT_BACKCHANNEL_SOCK = "/tmp/skybell-talk.sock"
DEFAULT_TALK_RATE = 8000
DEFAULT_FRAME_MS = 20


def scale_pcm_s16le(pcm: bytes, gain: float) -> bytes:
    """Scale signed 16-bit little-endian PCM samples with saturation clamping."""
    if not pcm or abs(gain - 1.0) < 1e-6:
        return pcm
    # Trim any trailing odd byte defensively.
    usable = len(pcm) - (len(pcm) % 2)
    samples = array.array("h")
    samples.frombytes(pcm[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    for idx, val in enumerate(samples):
        scaled = int(round(val * gain))
        if scaled > 32767:
            scaled = 32767
        elif scaled < -32768:
            scaled = -32768
        samples[idx] = scaled
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


def generate_test_tone_pcm(
    duration_seconds: float = 2.0,
    *,
    freq_hz: float = 440.0,
    rate: int = DEFAULT_TALK_RATE,
    channels: int = 1,
    amplitude: float = 0.25,
) -> bytes:
    """Generate signed 16-bit little-endian sine-wave PCM for speaker testing."""
    total_samples = max(1, int(round(duration_seconds * rate)))
    peak = max(0.0, min(1.0, amplitude)) * 32767.0
    out = bytearray(total_samples * channels * 2)
    two_pi_f = 2.0 * math.pi * freq_hz
    offset = 0
    for i in range(total_samples):
        sample = int(round(peak * math.sin(two_pi_f * i / rate)))
        packed = struct.pack("<h", sample)
        for _ in range(channels):
            out[offset : offset + 2] = packed
            offset += 2
    return bytes(out)


class BackchannelSocketServer:
    """Unix-socket server that receives raw S16LE PCM and emits fixed-size frames.

    Runs in a daemon thread, accepts one active talker at a time (a newer
    connection cleanly supersedes an older one), chunks incoming bytes into
    exact ``frame_bytes`` (default 320 bytes = 20 ms at 8 kHz mono S16LE), and
    invokes ``on_frame(frame)`` for each chunk.
    """

    def __init__(
        self,
        socket_path: str | Path,
        *,
        on_frame: Callable[[bytes], None],
        sample_rate: int = DEFAULT_TALK_RATE,
        channels: int = 1,
        frame_ms: int = DEFAULT_FRAME_MS,
        gain: float = 1.0,
        keepalive_silence: bool = False,
        on_talking_changed: Callable[[bool], None] | None = None,
        duck_release_seconds: float = 0.35,
    ) -> None:
        self.socket_path = Path(socket_path)
        self._on_frame = on_frame
        self.sample_rate = sample_rate
        self.channels = max(1, channels)
        self.frame_ms = frame_ms
        self.frame_bytes = 2 * self.channels * (self.sample_rate * self.frame_ms // 1000)
        self._gain = gain
        self._keepalive_silence = keepalive_silence
        self._on_talking_changed = on_talking_changed
        self._duck_release_seconds = duck_release_seconds

        self._stop = threading.Event()
        self._server_sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._talking = False

    def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.socket_path.unlink()
        except FileNotFoundError:
            pass

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.socket_path))
        try:
            os.chmod(self.socket_path, 0o600)
        except OSError:
            pass
        srv.listen(4)
        srv.setblocking(False)
        self._server_sock = srv

        self._thread = threading.Thread(
            target=self._serve_loop, name="skybell-backchannel", daemon=True
        )
        self._thread.start()
        log.info(
            "Backchannel Unix socket listening at %s (S16LE %dHz %dch, %dB/%dms frames)",
            self.socket_path,
            self.sample_rate,
            self.channels,
            self.frame_bytes,
            self.frame_ms,
        )

    def stop(self) -> None:
        self._stop.set()
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._set_talking(False)
        try:
            self.socket_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    def _set_talking(self, active: bool) -> None:
        if active == self._talking:
            return
        self._talking = active
        if self._on_talking_changed is not None:
            try:
                self._on_talking_changed(active)
            except Exception as exc:  # noqa: BLE001
                log.debug("on_talking_changed error: %s", exc)

    def _emit_frame(self, raw_frame: bytes, *, is_speech: bool) -> None:
        frame = scale_pcm_s16le(raw_frame, self._gain) if is_speech else raw_frame
        try:
            self._on_frame(frame)
        except Exception as exc:  # noqa: BLE001
            log.debug("Backchannel frame push failed: %s", exc)

    def _serve_loop(self) -> None:
        srv = self._server_sock
        if srv is None:
            return

        client: socket.socket | None = None
        buf = bytearray()
        silence = b"\x00" * self.frame_bytes
        frame_interval = self.frame_ms / 1000.0
        last_speech_at = 0.0
        next_silence_at = time.monotonic() + frame_interval
        silence_grace = frame_interval * 5

        try:
            while not self._stop.is_set():
                watch = [srv]
                if client is not None:
                    watch.append(client)

                try:
                    readable, _, _ = select.select(watch, [], [], frame_interval)
                except (OSError, ValueError):
                    break

                now = time.monotonic()

                if srv in readable:
                    try:
                        new_client, _ = srv.accept()
                        new_client.setblocking(False)
                    except OSError:
                        new_client = None
                    if new_client is not None:
                        if client is not None:
                            log.info("New backchannel client connected; replacing previous talker")
                            try:
                                client.close()
                            except OSError:
                                pass
                        else:
                            log.info("Backchannel talker connected")
                        client = new_client
                        buf.clear()

                if client is not None and client in readable:
                    try:
                        data = client.recv(max(4096, self.frame_bytes * 8))
                    except BlockingIOError:
                        data = None
                    except OSError:
                        data = b""

                    if data == b"":
                        log.info("Backchannel talker disconnected")
                        # Flush any partial tail padded with silence so the last word isn't clipped.
                        if buf:
                            padded = bytes(buf) + b"\x00" * (self.frame_bytes - len(buf))
                            self._emit_frame(padded, is_speech=True)
                            buf.clear()
                        try:
                            client.close()
                        except OSError:
                            pass
                        client = None
                    elif data:
                        buf.extend(data)
                        while len(buf) >= self.frame_bytes:
                            frame = bytes(buf[: self.frame_bytes])
                            del buf[: self.frame_bytes]
                            last_speech_at = now
                            next_silence_at = now + frame_interval
                            self._set_talking(True)
                            self._emit_frame(frame, is_speech=True)

                if self._talking and (now - last_speech_at) >= self._duck_release_seconds:
                    self._set_talking(False)

                # Keep the talkback channel carrying packets whenever no speech is flowing,
                # including while a talker is connected but sending nothing (muted mic).
                # A connected talker gets a short grace period so late speech frames are
                # not interleaved with silence.
                silence_due = next_silence_at if client is None else last_speech_at + silence_grace
                if self._keepalive_silence and now >= silence_due and now >= next_silence_at:
                    self._emit_frame(silence, is_speech=False)
                    next_silence_at = max(now + frame_interval, next_silence_at + frame_interval)
        finally:
            if client is not None:
                try:
                    client.close()
                except OSError:
                    pass
            self._set_talking(False)


def _connect_backchannel(
    sock_path: str | Path,
    *,
    timeout_seconds: float,
    stop_event: threading.Event,
    drain_fd: int | None = None,
) -> socket.socket | None:
    """Connect to the stream's backchannel Unix socket, retrying during startup.

    While waiting for ``skybell stream`` to finish MWS login and bind the
    socket, any bytes already queued on ``drain_fd`` (stdin) are discarded so
    stale microphone audio is not replayed in a burst once connected.
    """
    deadline = time.monotonic() + max(0.1, timeout_seconds)
    path_str = str(sock_path)

    while not stop_event.is_set():
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(path_str)
            return sock
        except OSError as exc:
            sock.close()
            if exc.errno not in (errno.ENOENT, errno.ECONNREFUSED, errno.EAGAIN):
                log.debug("Backchannel connect error on %s: %s", path_str, exc)
            if time.monotonic() >= deadline:
                return None

        # Discard stale stdin PCM while waiting for stream startup.
        if drain_fd is not None:
            try:
                ready, _, _ = select.select([drain_fd], [], [], 0.1)
                if ready:
                    chunk = os.read(drain_fd, 4096)
                    if not chunk:
                        return None
            except OSError:
                return None
        else:
            stop_event.wait(0.1)

    return None


def forward_stdin_to_backchannel(
    sock_path: str | Path,
    *,
    stdin_fd: int | None = None,
    connect_timeout: float = 15.0,
    chunk_bytes: int = 320,
) -> int:
    """Read raw S16LE PCM from stdin and forward it to the active stream's Unix socket."""
    fd = sys.stdin.fileno() if stdin_fd is None else stdin_fd
    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        log.info("skybell talk received signal %d; stopping", signum)
        stop_event.set()

    prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
    prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)

    sock: socket.socket | None = None
    try:
        sock = _connect_backchannel(
            sock_path,
            timeout_seconds=connect_timeout,
            stop_event=stop_event,
            drain_fd=fd,
        )
        if sock is None:
            if stop_event.is_set():
                return 0
            log.error(
                "Timed out after %.1fs waiting for backchannel socket %s "
                "(is `skybell stream --backchannel-sock %s` running?)",
                connect_timeout,
                sock_path,
                sock_path,
            )
            return 1

        log.info("Connected to SkyBell backchannel socket %s", sock_path)
        while not stop_event.is_set():
            try:
                ready, _, _ = select.select([fd], [], [], 0.25)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                data = os.read(fd, max(chunk_bytes, 640))
            except OSError:
                break
            if not data:
                # EOF on stdin (go2rtc closed mic backchannel).
                break
            try:
                sock.sendall(data)
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                log.info("Backchannel socket closed by stream (%s)", exc)
                break
        return 0
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)


def send_test_tone_to_backchannel(
    sock_path: str | Path,
    *,
    duration_seconds: float = 2.0,
    freq_hz: float = 440.0,
    rate: int = DEFAULT_TALK_RATE,
    channels: int = 1,
    amplitude: float = 0.25,
    connect_timeout: float = 5.0,
) -> int:
    """Send a paced sine-wave test tone over the backchannel socket to test the speaker."""
    stop_event = threading.Event()
    sock = _connect_backchannel(
        sock_path, timeout_seconds=connect_timeout, stop_event=stop_event
    )
    if sock is None:
        log.error(
            "Could not connect to backchannel socket %s. "
            "Start a live stream first (e.g. open go2rtc or run `skybell stream --backchannel-sock %s`).",
            sock_path,
            sock_path,
        )
        return 1

    frame_ms = DEFAULT_FRAME_MS
    frame_bytes = 2 * max(1, channels) * (rate * frame_ms // 1000)
    pcm = generate_test_tone_pcm(
        duration_seconds,
        freq_hz=freq_hz,
        rate=rate,
        channels=channels,
        amplitude=amplitude,
    )
    interval = frame_ms / 1000.0
    next_at = time.monotonic()
    try:
        log.info(
            "Sending %.1fs %.0f Hz test tone to %s...",
            duration_seconds,
            freq_hz,
            sock_path,
        )
        for offset in range(0, len(pcm), frame_bytes):
            chunk = pcm[offset : offset + frame_bytes]
            sock.sendall(chunk)
            next_at += interval
            sleep_for = next_at - time.monotonic()
            if sleep_for > 0:
                time.sleep(sleep_for)
        return 0
    except OSError as exc:
        log.error("Failed sending test tone: %s", exc)
        return 1
    finally:
        sock.close()
