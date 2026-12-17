"""Screen capture, JPEG encoding, and the 1 FPS frame streamer."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import io
import logging
import math
import threading
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Protocol

from PIL import Image

from .input_control import Monitor

logger = logging.getLogger(__name__)


class ScreenCaptureError(RuntimeError):
    """The display server could not be captured."""


class FrameGate:
    """Adaptive capture schedule: slow while idle, fast for a short burst after activity.

    Idle defaults to 0.2 FPS (one frame every 5 s); a trigger (click or foreground-window
    change) schedules an immediate frame and a short burst at ``burst_fps`` (default 4 FPS
    for 1 s), then falls back to idle.
    """

    def __init__(
        self,
        *,
        idle_fps: float = 0.2,
        burst_fps: float = 4.0,
        burst_seconds: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not 0 < idle_fps <= burst_fps:
            raise ValueError("frame gate needs 0 < idle_fps <= burst_fps")
        if burst_seconds <= 0:
            raise ValueError("burst_seconds must be positive")
        self._idle_interval = 1.0 / idle_fps
        self._burst_interval = 1.0 / burst_fps
        self._burst_seconds = burst_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._burst_until: float | None = None
        self._last_capture: float | None = None
        self._wake_token = 0
        self.bursts_triggered = 0

    @property
    def wake_token(self) -> int:
        with self._lock:
            return self._wake_token

    @property
    def idle_interval(self) -> float:
        return self._idle_interval

    @property
    def burst_interval(self) -> float:
        return self._burst_interval

    def trigger_burst(self, now: float | None = None) -> None:
        """Ask for an immediate frame plus a burst window starting now."""

        stamp = self._clock() if now is None else now
        with self._lock:
            end = stamp + self._burst_seconds
            self._burst_until = end if self._burst_until is None else max(self._burst_until, end)
            self._last_capture = None  # Next delay is zero: capture right away.
            self._wake_token += 1
            self.bursts_triggered += 1

    def is_bursting(self, now: float | None = None) -> bool:
        stamp = self._clock() if now is None else now
        with self._lock:
            return self._burst_until is not None and stamp < self._burst_until

    def mark_captured(self, now: float | None = None) -> None:
        stamp = self._clock() if now is None else now
        with self._lock:
            self._last_capture = stamp
            if self._burst_until is not None and stamp >= self._burst_until:
                self._burst_until = None

    def delay(self, now: float | None = None) -> float:
        """Seconds to wait before the next capture."""

        stamp = self._clock() if now is None else now
        with self._lock:
            bursting = self._burst_until is not None and stamp < self._burst_until
            interval = self._burst_interval if bursting else self._idle_interval
            if self._last_capture is None:
                return 0.0
            return max(0.0, interval - (stamp - self._last_capture))


@dataclass(frozen=True, slots=True)
class RawFrame:
    """A BGRA top-down screenshot of one monitor."""

    width: int
    height: int
    bgra: bytes


@dataclass(frozen=True, slots=True)
class CapturedFrame:
    monitor: Monitor
    jpeg: bytes
    width: int
    height: int
    captured_at: float


class ScreenSource(Protocol):
    def open(self) -> tuple[Monitor, ...]: ...

    def grab(self, monitor: Monitor) -> RawFrame: ...

    def close(self) -> None: ...


class MssScreenSource:
    """Real mss capture. open(), grab(), and close() must run on one worker thread."""

    def __init__(self) -> None:
        self._sct: object | None = None

    def open(self) -> tuple[Monitor, ...]:
        try:
            import mss
        except Exception as exc:
            raise ScreenCaptureError(f"mss is unavailable ({type(exc).__name__})") from exc
        try:
            factory = getattr(mss, "MSS", None) or mss.mss
            self._sct = factory()
            raw_monitors = self._sct.monitors
        except Exception as exc:
            detail = str(exc).strip() or type(exc).__name__
            raise ScreenCaptureError(f"{detail} (on Linux, an X11 DISPLAY is required)") from exc
        if len(raw_monitors) < 2:
            raise ScreenCaptureError("mss reported no physical monitors")
        monitors = tuple(
            Monitor(
                index=index,
                left=int(item["left"]),
                top=int(item["top"]),
                width=int(item["width"]),
                height=int(item["height"]),
                primary=index == 1,
            )
            for index, item in enumerate(raw_monitors[1:], start=1)
        )
        return monitors

    def grab(self, monitor: Monitor) -> RawFrame:
        if self._sct is None:
            raise ScreenCaptureError("screen source is not open")
        region = {
            "left": monitor.left,
            "top": monitor.top,
            "width": monitor.width,
            "height": monitor.height,
        }
        try:
            shot = self._sct.grab(region)
            bgra = bytes(shot.bgra)
        except Exception as exc:
            raise ScreenCaptureError(f"screen grab failed ({type(exc).__name__}: {exc})") from exc
        return RawFrame(width=int(shot.width), height=int(shot.height), bgra=bgra)

    def close(self) -> None:
        sct = self._sct
        self._sct = None
        if sct is not None:
            with contextlib.suppress(Exception):
                sct.close()


def encode_jpeg(raw: RawFrame, *, max_width: int, max_height: int, quality: int) -> bytes:
    """Downscale to fit the target box (never upscale) and encode JPEG."""

    if raw.width <= 0 or raw.height <= 0:
        raise ScreenCaptureError("frame has invalid dimensions")
    expected = raw.width * raw.height * 4
    if len(raw.bgra) < expected:
        raise ScreenCaptureError(f"frame buffer is {len(raw.bgra)} bytes; expected at least {expected}")
    image = Image.frombytes("RGB", (raw.width, raw.height), raw.bgra[:expected], "raw", "BGRX")
    scale = min(1.0, max_width / raw.width, max_height / raw.height)
    out_width = max(1, min(max_width, math.floor(raw.width * scale)))
    out_height = max(1, min(max_height, math.floor(raw.height * scale)))
    if (out_width, out_height) != (raw.width, raw.height):
        image = image.resize((out_width, out_height), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality, optimize=True)
    return buffer.getvalue()


FrameCallback = Callable[[CapturedFrame], Awaitable[bool | None] | bool | None]
StatusCallback = Callable[[str], None]
MonitorSelector = Callable[[], Monitor | None]


class ScreenStreamer:
    """Capture the active monitor at up to 1 FPS and hand each JPEG to a callback."""

    def __init__(
        self,
        source: ScreenSource,
        *,
        on_frame: FrameCallback,
        fps: float = 1.0,
        quality: int = 70,
        max_width: int = 1280,
        max_height: int = 720,
        monitor_selector: MonitorSelector | None = None,
        on_status: StatusCallback | None = None,
        clock: Callable[[], float] = time.monotonic,
        gate: FrameGate | None = None,
        privacy_check: Callable[[], object | None] | None = None,
    ) -> None:
        if gate is None and not 0 < fps <= 1.0:
            raise ValueError("fps must be in (0, 1] for the Live API video stream")
        if not 1 <= quality <= 95:
            raise ValueError("quality must be in [1, 95]")
        if max_width <= 0 or max_height <= 0:
            raise ValueError("max_width and max_height must be positive")
        self._source = source
        self._on_frame = on_frame
        self._interval = 1.0 / fps
        self._quality = quality
        self._max_width = max_width
        self._max_height = max_height
        self._monitor_selector = monitor_selector
        self._on_status = on_status
        self._clock = clock
        self._gate = gate
        self._privacy_check = privacy_check
        self._privacy_paused = False

        self._executor: ThreadPoolExecutor | None = None
        self._task: asyncio.Task[None] | None = None
        self._monitors: tuple[Monitor, ...] = ()
        self._primary: Monitor | None = None
        self._current_monitor: Monitor | None = None
        self._closed = False
        self.frames_captured = 0
        self.frames_delivered = 0
        self._failing = False

    @property
    def gate(self) -> FrameGate | None:
        return self._gate

    @property
    def privacy_paused(self) -> bool:
        """True while the blocklist holds video frames back."""

        return self._privacy_paused

    def _privacy_block(self) -> str | None:
        check = self._privacy_check
        if check is None:
            return None
        try:
            match = check()
        except Exception:
            logger.debug("privacy check failed", exc_info=True)
            return None
        if match is None:
            return None
        return str(match)

    @property
    def monitors(self) -> tuple[Monitor, ...]:
        return self._monitors

    @property
    def current_monitor(self) -> Monitor | None:
        """The monitor of the most recently captured frame (what the model last saw)."""

        return self._current_monitor

    def _status(self, message: str) -> None:
        logger.info(message)
        if self._on_status is not None:
            try:
                self._on_status(message)
            except Exception:
                logger.debug("status callback failed", exc_info=True)

    def set_monitor_selector(self, selector: MonitorSelector | None) -> None:
        """Choose the monitor for the next capture (runs on the capture worker thread)."""

        self._monitor_selector = selector

    async def open(self) -> None:
        """Open the screen source and learn its monitors without starting the capture loop."""

        if self._executor is not None or self._task is not None:
            raise RuntimeError("screen streamer already opened or started")
        loop = asyncio.get_running_loop()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="screen-capture")
        try:
            monitors = await loop.run_in_executor(self._executor, self._source.open)
        except BaseException:
            self._shutdown_executor()
            raise
        if not monitors:
            self._shutdown_executor()
            raise ScreenCaptureError("screen source reported no monitors")
        self._monitors = tuple(monitors)
        self._primary = next((m for m in self._monitors if m.primary), self._monitors[0])
        self._current_monitor = self._primary
        self._closed = False

    async def start(self) -> None:
        if self._task is not None:
            raise RuntimeError("screen streamer already started")
        if self._executor is None:
            await self.open()
        self._closed = False
        self._task = asyncio.create_task(self._run(), name="screen-streamer")

    def _capture_once(self) -> CapturedFrame:
        selected = self._monitor_selector() if self._monitor_selector is not None else None
        monitor = selected or self._current_monitor or self._primary
        if monitor is None:
            raise ScreenCaptureError("no monitor selected")
        raw = self._source.grab(monitor)
        jpeg = encode_jpeg(
            raw,
            max_width=self._max_width,
            max_height=self._max_height,
            quality=self._quality,
        )
        return CapturedFrame(
            monitor=monitor,
            jpeg=jpeg,
            width=raw.width,
            height=raw.height,
            captured_at=time.time(),
        )

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            started = self._clock()
            executor = self._executor
            if executor is None:
                return
            try:
                frame = await loop.run_in_executor(executor, self._capture_once)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not self._failing:
                    self._failing = True
                    self._status(f"screen capture failing ({type(exc).__name__}: {exc}); retrying")
                await asyncio.sleep(max(self._interval, 0.5))
                continue
            blocked = self._privacy_block()
            if blocked is not None:
                if not self._privacy_paused:
                    self._privacy_paused = True
                    self._status(f"video paused by privacy blocklist: {blocked}")
                if self._gate is not None:
                    self._gate.mark_captured(self._clock())
                await self._wait_for_gate() if self._gate is not None else await asyncio.sleep(self._interval)
                continue
            if self._privacy_paused:
                self._privacy_paused = False
                self._status("video resumed: foreground window no longer matches the privacy blocklist")
            if self._gate is not None:
                self._gate.mark_captured(self._clock())
            if self._failing:
                self._failing = False
                self._status("screen capture recovered")
            self._current_monitor = frame.monitor
            self.frames_captured += 1
            try:
                delivered = self._on_frame(frame)
                if inspect.isawaitable(delivered):
                    delivered = await delivered
                if delivered is not False:
                    self.frames_delivered += 1
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("frame callback failed")
            if self._gate is None:
                elapsed = self._clock() - started
                await asyncio.sleep(max(0.0, self._interval - elapsed))
            else:
                await self._wait_for_gate()

    async def _wait_for_gate(self) -> None:
        gate = self._gate
        if gate is None:
            return
        while True:
            now = self._clock()
            delay = gate.delay(now)
            if delay <= 0.0:
                return
            token = gate.wake_token
            # Slice the wait so a burst trigger wakes the loop within 50 ms.
            await asyncio.sleep(min(delay, 0.05))
            if gate.wake_token != token:
                return

    async def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        executor = self._executor
        if executor is not None:
            loop = asyncio.get_running_loop()
            with contextlib.suppress(Exception):
                await loop.run_in_executor(executor, self._source.close)
        self._shutdown_executor()

    def _shutdown_executor(self) -> None:
        executor = self._executor
        self._executor = None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
