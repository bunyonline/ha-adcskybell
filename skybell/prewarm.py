"""Event-driven go2rtc stream pre-warmer for Alarm.com SkyBell doorbells.

Opens a lightweight HTTP consumer against go2rtc (e.g.
`http://127.0.0.1:1984/api/stream.mp4?src=skybell_doorbell`) as soon as a
motion or button-press push arrives, and keeps it open until no new re-trigger
arrives for `hold_seconds` (default 65 s, matching SkyBell's motion clear
window).

Because go2rtc shares one upstream `skybell stream` across all consumers:
- Rapid client connect/disconnect churn during motion never cycles Alarm.com's
  `EndLiveStream` / `GetLiveVideoStream` relay and cannot lock out the camera.
- Live video opens nearly instantaneously when tapping a notification.
- `skybell_doorbell_speaker` automations work immediately on motion/press.
- If a human viewer is still watching when the pre-warm timer clears, go2rtc
  keeps the stream alive seamlessly until the last viewer leaves.
"""

from __future__ import annotations

import base64
import http.client
import logging
import select
import ssl
import threading
import time
import urllib.parse

from .fcm import AlarmPushEvent

log = logging.getLogger(__name__)


class StreamPrewarmer:
    """Holds a go2rtc stream warm across a sliding motion/press window."""

    def __init__(
        self,
        url: str,
        *,
        hold_seconds: float = 65.0,
        max_session_seconds: float = 180.0,
        cooldown_seconds: float = 120.0,
        cooldown_bypass_events: tuple[str, ...] = ("press",),
        trigger_events: tuple[str, ...] = ("motion", "press"),
        retry_delay_seconds: float = 5.0,
        connect_timeout: float = 20.0,
    ) -> None:
        parsed = urllib.parse.urlparse(url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Pre-warm URL must be http(s)://host[:port]/path, got: {url!r}")
        self.url = url.strip()
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._path = parsed.path or "/"
        if parsed.query:
            self._path = f"{self._path}?{parsed.query}"
        self._auth_header = ""
        if parsed.username is not None:
            user = urllib.parse.unquote(parsed.username)
            pwd = urllib.parse.unquote(parsed.password or "")
            tok = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
            self._auth_header = f"Basic {tok}"

        self.hold_seconds = max(1.0, float(hold_seconds))
        self.max_session_seconds = max(0.0, float(max_session_seconds))
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.cooldown_bypass_events = frozenset(
            e.strip().lower() for e in cooldown_bypass_events if e.strip()
        )
        self.trigger_events = frozenset(e.strip().lower() for e in trigger_events if e.strip())
        self.retry_delay_seconds = max(0.5, float(retry_delay_seconds))
        self.connect_timeout = max(2.0, float(connect_timeout))

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._active_conn: http.client.HTTPConnection | None = None
        self._active_resp: http.client.HTTPResponse | None = None
        self._deadline: float = 0.0
        self._session_started: float = 0.0
        self._cap_logged: bool = False
        self._cooldown_until: float = 0.0

    @property
    def safe_url(self) -> str:
        return f"{self._scheme}://{self._host}:{self._port}{self._path}"

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._worker is not None and self._worker.is_alive()

    @property
    def cooldown_remaining_seconds(self) -> float:
        with self._lock:
            return max(0.0, self._cooldown_until - time.monotonic())

    def trigger(self, event: AlarmPushEvent) -> bool:
        """Start or extend the pre-warm window for a matching event.

        Returns True if the event triggered/extended pre-warming, False if ignored.
        """
        kind = event.kind.lower()
        if kind not in self.trigger_events:
            return False
        if self._stop.is_set():
            return False

        now = time.monotonic()
        with self._lock:
            starting = self._worker is None or not self._worker.is_alive()
            if starting:
                if self._cooldown_until > now:
                    if kind in self.cooldown_bypass_events:
                        log.info(
                            "Event %s bypassing pre-warm thermal cooldown (%.0fs remaining)",
                            event.kind,
                            self._cooldown_until - now,
                        )
                        self._cooldown_until = 0.0
                    else:
                        log.info(
                            "Skipping pre-warm on %s event during thermal cooldown (%.0fs remaining)",
                            event.kind,
                            self._cooldown_until - now,
                        )
                        return False
                self._session_started = now
                self._cap_logged = False
            proposed = now + self.hold_seconds
            if self.max_session_seconds > 0:
                max_end = self._session_started + self.max_session_seconds
                if proposed >= max_end:
                    proposed = max_end
                    if not self._cap_logged:
                        log.info(
                            "Pre-warm session reached max cap (%.0fs); will release at cap.",
                            self.max_session_seconds,
                        )
                        self._cap_logged = True
            if proposed > self._deadline:
                self._deadline = proposed

            remaining = max(0.0, self._deadline - now)
            if starting:
                log.info(
                    "Pre-warming go2rtc stream on %s event (holding for %.0fs)",
                    event.kind,
                    remaining,
                )
                self._worker = threading.Thread(
                    target=self._run_loop,
                    name="skybell-prewarm",
                    daemon=True,
                )
                self._worker.start()
            else:
                log.info(
                    "Extended go2rtc pre-warm window on %s event (%.0fs remaining)",
                    event.kind,
                    remaining,
                )
        return True

    def _open_connection(self) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return http.client.HTTPSConnection(
                self._host,
                self._port,
                timeout=self.connect_timeout,
                context=ssl.create_default_context(),
            )
        return http.client.HTTPConnection(
            self._host,
            self._port,
            timeout=self.connect_timeout,
        )

    @staticmethod
    def _has_tls_pending(resp: http.client.HTTPResponse) -> bool:
        fp = getattr(resp, "fp", None)
        raw = getattr(fp, "raw", None)
        sock = getattr(raw, "_sock", None)
        return isinstance(sock, ssl.SSLSocket) and sock.pending() > 0

    def _drain_once(self) -> None:
        conn = self._open_connection()
        with self._lock:
            self._active_conn = conn
        try:
            headers = {
                "User-Agent": "ha-adcskybell-prewarm/0.1",
                "Accept": "*/*",
                "Connection": "close",
            }
            if self._auth_header:
                headers["Authorization"] = self._auth_header

            conn.request("GET", self._path, headers=headers)
            resp = conn.getresponse()
            with self._lock:
                self._active_resp = resp
            if resp.status != 200:
                snippet = resp.read(256).decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"HTTP {resp.status} {resp.reason}: {snippet}")

            log.info("Pre-warm connected to go2rtc (%s)", self.safe_url)
            fd = resp.fileno()
            if fd < 0:
                raise EOFError("go2rtc pre-warm response has no active socket")

            while not self._stop.is_set():
                with self._lock:
                    remaining = self._deadline - time.monotonic()
                if remaining <= 0:
                    return

                if not self._has_tls_pending(resp):
                    readable, _, _ = select.select([fd], [], [], min(0.5, remaining))
                    if not readable:
                        continue

                try:
                    chunk = resp.read1(65536)
                except (BlockingIOError, ssl.SSLWantReadError):
                    continue
                if not chunk:
                    raise EOFError("go2rtc closed the pre-warm stream early")
        finally:
            with self._lock:
                resp_to_close = self._active_resp
                self._active_resp = None
                if self._active_conn is conn:
                    self._active_conn = None
            if resp_to_close is not None:
                try:
                    resp_to_close.close()
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass

    def _run_loop(self) -> None:
        try:
            while not self._stop.is_set():
                with self._lock:
                    if time.monotonic() >= self._deadline:
                        self._worker = None
                        break
                try:
                    self._drain_once()
                except (EOFError, OSError, http.client.HTTPException, RuntimeError) as exc:
                    if self._stop.is_set():
                        break
                    with self._lock:
                        remaining = self._deadline - time.monotonic()
                        if remaining <= 0:
                            self._worker = None
                            break
                    wait = min(self.retry_delay_seconds, remaining)
                    log.warning(
                        "Pre-warm stream interrupted (%s); retrying in %.1fs (%.0fs left in window)",
                        exc,
                        wait,
                        remaining,
                    )
                    self._stop.wait(wait)
        finally:
            entered_cooldown = False
            with self._lock:
                now_done = time.monotonic()
                elapsed = max(0.0, now_done - self._session_started)
                if (
                    not self._stop.is_set()
                    and self.cooldown_seconds > 0
                    and self.max_session_seconds > 0
                    and self._cap_logged
                ):
                    self._cooldown_until = now_done + self.cooldown_seconds
                    entered_cooldown = True
                if self._worker is threading.current_thread():
                    self._worker = None
            if entered_cooldown:
                log.info(
                    "Motion/press pre-warm reached %.0fs cap; released go2rtc stream and entering %.0fs thermal cooldown",
                    elapsed,
                    self.cooldown_seconds,
                )
            else:
                log.info(
                    "Motion/press pre-warm window cleared after %.0fs; released go2rtc stream",
                    elapsed,
                )

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            worker = self._worker
            conn = self._active_conn
            resp = self._active_resp
        for handle in (resp, conn):
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
        if worker is not None and worker.is_alive():
            worker.join(timeout=3.0)


DEFAULT_PREWARM_URL = "http://127.0.0.1:1984/api/stream.mp4?src=skybell_doorbell"


class PersistentStreamKeeper:
    """Holds a go2rtc stream open with thermal duty-cycle cooldown and error backoff.

    Opt-in via ``SKYBELL_PERSISTENT_STREAM=true``. Note that ADC-VDB105
    hardware thermally overheats under continuous back-to-back streaming (~5 min
    ceiling depending on ambient temperature), so ``skybell stream`` enforces a
    per-session cap (default 180 s) and this keeper waits ``cooldown_seconds``
    (default 120 s) after healthy sessions before reconnecting. On quick errors
    it uses exponential backoff (10 s -> 60 s) so an offline or rebooting
    doorbell is never hammered.
    """

    def __init__(
        self,
        url: str = DEFAULT_PREWARM_URL,
        *,
        startup_delay_seconds: float = 3.0,
        retry_delay_seconds: float = 10.0,
        max_retry_delay_seconds: float = 60.0,
        cooldown_seconds: float = 120.0,
        healthy_session_threshold_seconds: float = 60.0,
        connect_timeout: float = 20.0,
    ) -> None:
        parsed = urllib.parse.urlparse(url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Persistent stream URL must be http(s)://host[:port]/path, got: {url!r}")
        self.url = url.strip()
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._path = parsed.path or "/"
        if parsed.query:
            self._path = f"{self._path}?{parsed.query}"
        self._auth_header = ""
        if parsed.username is not None:
            user = urllib.parse.unquote(parsed.username)
            pwd = urllib.parse.unquote(parsed.password or "")
            tok = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
            self._auth_header = f"Basic {tok}"

        self.startup_delay_seconds = max(0.0, float(startup_delay_seconds))
        self.retry_delay_seconds = max(0.5, float(retry_delay_seconds))
        self.max_retry_delay_seconds = max(self.retry_delay_seconds, float(max_retry_delay_seconds))
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.healthy_session_threshold_seconds = max(0.0, float(healthy_session_threshold_seconds))
        self.connect_timeout = max(2.0, float(connect_timeout))

        self._lock = threading.Lock()
        self._active_conn: http.client.HTTPConnection | None = None
        self._active_resp: http.client.HTTPResponse | None = None

    @property
    def safe_url(self) -> str:
        return f"{self._scheme}://{self._host}:{self._port}{self._path}"

    def _open_connection(self) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return http.client.HTTPSConnection(
                self._host,
                self._port,
                timeout=self.connect_timeout,
                context=ssl.create_default_context(),
            )
        return http.client.HTTPConnection(
            self._host,
            self._port,
            timeout=self.connect_timeout,
        )

    def _drain_forever(self, stop_event: threading.Event) -> None:
        conn = self._open_connection()
        with self._lock:
            self._active_conn = conn
        try:
            headers = {
                "User-Agent": "ha-adcskybell-keepalive/0.1",
                "Accept": "*/*",
                "Connection": "close",
            }
            if self._auth_header:
                headers["Authorization"] = self._auth_header

            conn.request("GET", self._path, headers=headers)
            resp = conn.getresponse()
            with self._lock:
                self._active_resp = resp
            if resp.status != 200:
                snippet = resp.read(256).decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"HTTP {resp.status} {resp.reason}: {snippet}")

            log.info("Persistent stream connected to go2rtc (%s)", self.safe_url)
            fd = resp.fileno()
            if fd < 0:
                raise EOFError("go2rtc persistent stream response has no active socket")

            while not stop_event.is_set():
                if not StreamPrewarmer._has_tls_pending(resp):
                    readable, _, _ = select.select([fd], [], [], 0.5)
                    if not readable:
                        continue
                try:
                    chunk = resp.read1(65536)
                except (BlockingIOError, ssl.SSLWantReadError):
                    continue
                if not chunk:
                    raise EOFError("go2rtc closed the persistent stream")
        finally:
            with self._lock:
                resp_to_close = self._active_resp
                self._active_resp = None
                if self._active_conn is conn:
                    self._active_conn = None
            if resp_to_close is not None:
                try:
                    resp_to_close.close()
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass

    def close_active(self) -> None:
        with self._lock:
            conn = self._active_conn
            resp = self._active_resp
        for handle in (resp, conn):
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass

    def run_forever(self, stop_event: threading.Event) -> None:
        """Hold the stream open continuously until `stop_event` is set."""
        if self.startup_delay_seconds > 0:
            if stop_event.wait(self.startup_delay_seconds):
                return

        backoff = self.retry_delay_seconds
        while not stop_event.is_set():
            started = time.monotonic()
            exc_msg: str | None = None
            try:
                self._drain_forever(stop_event)
                if stop_event.is_set():
                    break
            except (EOFError, OSError, http.client.HTTPException, RuntimeError) as exc:
                if stop_event.is_set():
                    break
                exc_msg = str(exc)

            elapsed = time.monotonic() - started
            if elapsed >= self.healthy_session_threshold_seconds and self.cooldown_seconds > 0:
                backoff = self.retry_delay_seconds
                wait = max(self.cooldown_seconds, self.retry_delay_seconds)
                log.info(
                    "Persistent stream ran %.0fs before closing (%s); cooling down %.0fs to protect doorbell thermals",
                    elapsed,
                    exc_msg or "EOF",
                    wait,
                )
                if stop_event.wait(wait):
                    break
                continue

            if elapsed >= self.healthy_session_threshold_seconds:
                backoff = self.retry_delay_seconds
            log.warning(
                "Persistent stream disconnected (%s); reconnecting in %.0fs",
                exc_msg or "EOF",
                backoff,
            )
            if stop_event.wait(backoff):
                break
            backoff = min(backoff * 2.0, self.max_retry_delay_seconds)
        log.info("Persistent stream keeper stopped cleanly.")
