"""Cross-process per-device stream lock and reopen settle cooldown.

Prevents overlapping ``skybell stream`` invocations (for example when go2rtc
restarts an exec producer while a prior teardown is still running) from
colliding on Alarm.com's ``GetLiveVideoStream`` / ``EndLiveStream`` RPCs or
local UDP ports ``5004-5007``.

Also persists the wall-clock timestamp of the most recent clean stream close
inside the lock file so back-to-back reopens automatically wait for a short
settle window (default 2.0 s) after ``EndLiveStream`` completes.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

DEFAULT_REOPEN_COOLDOWN_SECONDS = 2.0
DEFAULT_LOCK_ACQUIRE_TIMEOUT_SECONDS = 15.0
DEFAULT_MAX_SESSION_SECONDS = 180.0

_INPROC_LOCKS_GUARD = threading.Lock()
_INPROC_LOCKS: dict[Path, threading.Lock] = {}


def _get_inproc_lock(path: Path) -> threading.Lock:
    with _INPROC_LOCKS_GUARD:
        lock = _INPROC_LOCKS.get(path)
        if lock is None:
            lock = threading.Lock()
            _INPROC_LOCKS[path] = lock
        return lock


class StreamLockTimeoutError(TimeoutError):
    """Raised when another stream holds the device lock past the acquire timeout."""


class StreamSessionLock:
    """Exclusive per-device stream lock with post-close reopen cooldown."""

    def __init__(
        self,
        device_id: int,
        *,
        lock_dir: Path | str | None = None,
        reopen_cooldown_seconds: float = DEFAULT_REOPEN_COOLDOWN_SECONDS,
        acquire_timeout_seconds: float = DEFAULT_LOCK_ACQUIRE_TIMEOUT_SECONDS,
    ) -> None:
        base = (
            Path(lock_dir)
            if lock_dir is not None
            else Path(os.environ.get("SKYBELL_LOCK_DIR", "").strip() or tempfile.gettempdir())
        )
        self.path = base / f"skybell-stream-{int(device_id)}.lock"
        self.device_id = int(device_id)
        self.reopen_cooldown_seconds = max(0.0, float(reopen_cooldown_seconds))
        self.acquire_timeout_seconds = max(0.0, float(acquire_timeout_seconds))

        self._inproc_lock = _get_inproc_lock(self.path)
        self._fh: object | None = None
        self._acquired = False
        self._closed_recorded = False
        self._started_monotonic: float | None = None

    def _read_metadata(self) -> dict[str, object]:
        if self._fh is None:
            return {}
        try:
            self._fh.seek(0)  # type: ignore[attr-defined]
            raw = self._fh.read().strip()  # type: ignore[attr-defined]
            if not raw:
                return {}
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError, TypeError):
            return {}

    def _write_metadata(self, payload: dict[str, object]) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)  # type: ignore[attr-defined]
            self._fh.truncate()  # type: ignore[attr-defined]
            self._fh.write(json.dumps(payload, sort_keys=True))  # type: ignore[attr-defined]
            self._fh.flush()  # type: ignore[attr-defined]
        except OSError as exc:
            log.debug("Failed writing stream lock metadata to %s: %s", self.path, exc)

    def acquire(self) -> float:
        """Acquire the per-device lock and wait out any remaining reopen cooldown.

        Returns the number of seconds spent waiting in the post-close cooldown.
        """
        if self._acquired:
            return 0.0

        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.acquire_timeout_seconds

        # Acquire in-process lock first (fcntl.flock is per-open-file-description
        # on Linux/macOS, and this also covers multi-threaded callers and non-POSIX).
        inproc_acquired = False
        while True:
            if self._inproc_lock.acquire(blocking=False):
                inproc_acquired = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise StreamLockTimeoutError(
                    f"Timed out after {self.acquire_timeout_seconds:.1f}s waiting for "
                    f"active stream lock on DeviceId={self.device_id} ({self.path})"
                )
            time.sleep(min(0.05, remaining))

        fh = None
        try:
            fh = self.path.open("a+", encoding="utf-8")
            if fcntl is not None:
                while True:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise StreamLockTimeoutError(
                                f"Timed out after {self.acquire_timeout_seconds:.1f}s waiting for "
                                f"active stream lock on DeviceId={self.device_id} ({self.path})"
                            )
                        time.sleep(min(0.05, remaining))
            self._fh = fh
            self._acquired = True
            self._closed_recorded = False
            self._started_monotonic = time.monotonic()
        except BaseException:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
            if inproc_acquired:
                self._inproc_lock.release()
            raise

        waited = 0.0
        if self.reopen_cooldown_seconds > 0:
            meta = self._read_metadata()
            last_closed = meta.get("last_closed_at")
            if isinstance(last_closed, (int, float)):
                elapsed = time.time() - float(last_closed)
                if 0.0 <= elapsed < self.reopen_cooldown_seconds:
                    waited = self.reopen_cooldown_seconds - elapsed
                    log.info(
                        "Waiting %.2fs reopen settle cooldown for DeviceId=%d before GetLiveVideoStream",
                        waited,
                        self.device_id,
                    )
                    time.sleep(waited)
        return waited

    def mark_closed(self) -> None:
        """Record the stream-closed timestamp while still holding the lock."""
        if not self._acquired or self._closed_recorded:
            return
        now_epoch = time.time()
        duration_s = (
            max(0.0, time.monotonic() - self._started_monotonic)
            if self._started_monotonic is not None
            else 0.0
        )
        self._write_metadata(
            {
                "device_id": self.device_id,
                "last_closed_at": round(now_epoch, 6),
                "last_duration_s": round(duration_s, 3),
                "pid": os.getpid(),
            }
        )
        self._closed_recorded = True

    def release(self, *, record_close: bool = True) -> None:
        """Release the exclusive lock (recording close timestamp by default)."""
        if not self._acquired:
            return
        try:
            if record_close and not self._closed_recorded:
                self.mark_closed()
        finally:
            fh = self._fh
            self._fh = None
            self._acquired = False
            if fh is not None:
                try:
                    if fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]
                except OSError:
                    pass
                try:
                    fh.close()  # type: ignore[attr-defined]
                except OSError:
                    pass
            self._inproc_lock.release()

    def __enter__(self) -> StreamSessionLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release(record_close=True)
