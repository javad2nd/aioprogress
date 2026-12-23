from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from inspect import iscoroutinefunction
from time import monotonic
from typing import Optional

from aioprogress.utils import format_bytes, format_time

logger = logging.getLogger(__name__)


@dataclass
class ProgressData:
    """
    Data class to store all progress-related variables and calculations.

    Attributes:
        current: Bytes downloaded so far
        total: Total bytes to download
        speed: Current download speed in bytes/second
        elapsed: Time elapsed since download started
        eta: Estimated time remaining
        progress: Progress percentage (0-100)
        current_human_readable: Human-readable current bytes (e.g., "1.2 MB")
        total_human_readable: Human-readable total bytes (e.g., "10.5 MB")
        speed_human_readable: Human-readable speed (e.g., "2.3 MB/s")
        elapsed_human_readable: Human-readable elapsed time (e.g., "1m 30s")
        eta_human_readable: Human-readable ETA (e.g., "5m 20s")
    """
    current: float
    total: float
    speed: float
    elapsed: float
    eta: float
    progress: float
    current_human_readable: str
    total_human_readable: str
    speed_human_readable: str
    elapsed_human_readable: str
    eta_human_readable: str

    def to_dict(self) -> dict:
        """Convert to dictionary for easy parameter passing."""
        return {
            'current': self.current,
            'total': self.total,
            'speed': self.speed,
            'elapsed': self.elapsed,
            'eta': self.eta,
            'progress': self.progress,
            'current_human_readable': self.current_human_readable,
            'total_human_readable': self.total_human_readable,
            'speed_human_readable': self.speed_human_readable,
            'elapsed_human_readable': self.elapsed_human_readable,
            'eta_human_readable': self.eta_human_readable,
        }

    def __int__(self):
        return int(self.progress)

    def __str__(self):
        return f"{self.progress:.2f}%"


class _ProgressBase:
    """
    Handles progress tracking and updates for file downloads.

    Provides speed calculation, ETA estimation, and formatted output
    for both human-readable and programmatic use.

    Args:
        callback: Function to call with progress updates
        interval: Minimum time between progress updates (seconds)
        loop: Event loop to use for async callbacks

    Example:
        >>> def my_callback(data: ProgressData):
        ...     print(f"{data.progress:.1f}% - {data.speed_human_readable} - ETA: {data.eta_human_readable}")
        >>> progress = Progress(my_callback, interval=2.0)
        >>> progress(1024, 10240)  # current bytes, total bytes
    """

    NONE = staticmethod(lambda x: None)

    def __init__(
            self,
            callback: Optional[callable] = None,
            interval: float = 1.0,
            loop: asyncio.AbstractEventLoop = None,
            speed_smoothing: float = 0.0,
            **kwargs,
    ) -> None:
        """
        Initialize the progress tracker.

        Args:
            callback: Function to call with progress updates. If None, uses default printer
            interval: Minimum time between updates in seconds
            loop: Event loop for async callbacks. Uses the running loop if None
            speed_smoothing: EMA factor in [0, 1) for reported speed/ETA;
                0 (default) keeps the historical instantaneous speed.
        """
        if not 0.0 <= speed_smoothing < 1.0:
            raise ValueError("speed_smoothing must be in [0, 1)")
        self.speed_smoothing = speed_smoothing
        self._smoothed_speed: float | None = None
        self.callback = callback or self.default
        self.interval = interval
        self.start_time: float | None = None
        self.last_edit: float = 0
        self.last_bytes: float = 0
        # Do not call asyncio.get_event_loop() here: it is deprecated and
        # raises when Progress is created outside a running loop (the
        # common case). The loop is resolved lazily when needed.
        self.loop = loop
        self.kwargs = kwargs or dict()
        self._pending_task: asyncio.Task | None = None
        self._pending_data: ProgressData | None = None

    def reset(self) -> None:
        """Reset timing/byte counters (e.g. before a fresh transfer)."""
        self.start_time = None
        self.last_edit = 0
        self.last_bytes = 0
        self._pending_data = None
        self._smoothed_speed = None

    def _get_progress(self, current: float, total: float) -> Optional[ProgressData]:
        now = monotonic()

        if self.start_time is None:
            self.start_time = now
            self.last_edit = now
            self.last_bytes = current
            first = True
        else:
            first = False

        if current < self.last_bytes:
            # Transfer restarted from an earlier position (retry/resume
            # fallback); rebase so speed never goes negative.
            self.start_time = now
            self.last_edit = now
            self.last_bytes = current
            first = True

        if not first and now - self.last_edit < self.interval and current != total:
            return None

        elapsed = now - self.start_time
        if first:
            speed = 0.0
        else:
            dt = now - self.last_edit
            speed = (current - self.last_bytes) / dt if dt > 0 else 0.0
            if self.speed_smoothing:
                if self._smoothed_speed is None:
                    self._smoothed_speed = speed
                else:
                    self._smoothed_speed = (
                        self.speed_smoothing * self._smoothed_speed
                        + (1 - self.speed_smoothing) * speed)
                speed = self._smoothed_speed
        self.last_edit = now
        self.last_bytes = current

        progress = round(min(max(current / total * 100, 0.0), 100.0), 2) if total > 0 else 0
        eta = (total - current) / speed if speed > 0 and total > current else 0

        return ProgressData(
            current=current,
            total=total,
            speed=speed,
            elapsed=elapsed,
            eta=eta,
            progress=progress,
            current_human_readable=format_bytes(current),
            total_human_readable=format_bytes(total),
            speed_human_readable=format_bytes(speed) + "/s",
            elapsed_human_readable=format_time(elapsed),
            eta_human_readable=format_time(eta),
        )

    def default(self, progress: ProgressData):
        """Default progress callback that prints percentage."""
        print(progress)

    def update(self, **kwargs):
        self.kwargs.update(kwargs)

    def get(self, item, default=None):
        return self.kwargs.get(item, default)

    def set(self, key, value):
        self.kwargs.update({key: value})


class Progress(_ProgressBase):
    """Hybrid progress tracker (the original behavior).

    ``progress(current, total)`` is a plain sync call: sync callbacks run
    inline, async callbacks are scheduled on the event loop without
    blocking the caller (updates coalesce, latest wins). Use
    ``await progress.call(current, total)`` to await an async callback
    inline instead.
    """

    def __call__(self, current: float, total: float) -> None:
        """
        Update progress with current download status.

        Args:
            current: Bytes downloaded so far
            total: Total bytes to download (0 if unknown)
        """
        datas = self._get_progress(current, total)
        if not datas:
            return
        if iscoroutinefunction(self.callback):
            self._schedule(datas)
        else:
            self.callback(datas, **self.kwargs)

    def _schedule(self, datas: ProgressData) -> None:
        loop = self.loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                logger.warning(
                    "Progress async callback called with no running event "
                    "loop; update dropped")
                return
        if self._pending_task is not None and not self._pending_task.done():
            # Coalesce: keep only the newest update.
            self._pending_data = datas
            return
        self._pending_task = loop.create_task(self._run_callback(datas))

    async def _run_callback(self, datas: ProgressData) -> None:
        try:
            await self.callback(datas, **self.kwargs)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Progress callback failed")
        # Deliver the coalesced latest update, if any arrived meanwhile.
        while self._pending_data is not None:
            datas, self._pending_data = self._pending_data, None
            try:
                await self.callback(datas, **self.kwargs)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Progress callback failed")

    async def call(self, current: float, total: float) -> None:
        """
        Update progress, awaiting async callbacks inline. (async callback)

        Suitable as a progress callback for libraries that await it
        (e.g. Pyrogram, via ``progress.call``).

        Args:
            current: Bytes downloaded so far
            total: Total bytes to download (0 if unknown)
        """
        datas = self._get_progress(current, total)
        if not datas:
            return
        if iscoroutinefunction(self.callback):
            await self.callback(datas, **self.kwargs)
        else:
            self.callback(datas, **self.kwargs)


class SyncProgress(_ProgressBase):
    """Synchronous progress tracker: ``progress(current, total)``.

    The callback must be a plain function; it runs inline on every
    (throttled) update. Passing an async callback raises TypeError at
    construction instead of silently dropping updates — use
    AsyncProgress or Progress for those.
    """

    def __init__(self, callback: Optional[callable] = None,
                 interval: float = 1.0,
                 loop: asyncio.AbstractEventLoop = None,
                 speed_smoothing: float = 0.0, **kwargs) -> None:
        if callback is not None and iscoroutinefunction(callback):
            raise TypeError(
                "SyncProgress requires a synchronous callback; "
                "use AsyncProgress or Progress for async callbacks")
        super().__init__(callback, interval, loop,
                         speed_smoothing=speed_smoothing, **kwargs)

    def __call__(self, current: float, total: float) -> None:
        datas = self._get_progress(current, total)
        if datas:
            self.callback(datas, **self.kwargs)

    # Sync alias mirroring Progress.call / AsyncProgress.call.
    call = __call__


class AsyncProgress(_ProgressBase):
    """Asynchronous progress tracker: ``await progress(current, total)``.

    Async callbacks are awaited inline; sync callbacks are called
    inline too. The instance itself is an async callable, so it can be
    handed directly to libraries that await their progress callback
    (e.g. Pyrogram's ``progress=AsyncProgress(cb, interval=3)``).
    """

    async def __call__(self, current: float, total: float) -> None:
        datas = self._get_progress(current, total)
        if not datas:
            return
        if iscoroutinefunction(self.callback):
            await self.callback(datas, **self.kwargs)
        else:
            self.callback(datas, **self.kwargs)

    # Async alias mirroring Progress.call.
    call = __call__
