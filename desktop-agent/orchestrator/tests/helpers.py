"""Shared test doubles for hardware boundaries (no shipped code depends on these)."""

from __future__ import annotations

import asyncio
import contextlib
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from cursor_agent.capture import RawFrame, ScreenCaptureError
from cursor_agent.input_control import InputUnavailableError, Monitor


@dataclass
class FakeClick:
    x: int
    y: int
    button: str
    clicks: int
    settle_seconds: float


class FakeInputBackend:
    def __init__(self, position: tuple[int, int] = (10, 10), *, available: bool = True) -> None:
        self.position_xy = position
        self.available = available
        self.clicks: list[FakeClick] = []

    def position(self) -> tuple[int, int]:
        if not self.available:
            raise InputUnavailableError("fake input unavailable")
        return self.position_xy

    def click(self, x: int, y: int, button: str, clicks: int, settle_seconds: float) -> None:
        if not self.available:
            raise InputUnavailableError("fake input unavailable")
        self.clicks.append(FakeClick(x=x, y=y, button=button, clicks=clicks, settle_seconds=settle_seconds))


class FakeScreenSource:
    def __init__(
        self,
        monitors: list[Monitor] | None = None,
        *,
        color: tuple[int, int, int] = (20, 40, 200),
        fail_open: bool = False,
        fail_grab: bool = False,
    ) -> None:
        self._monitors = monitors or [Monitor(index=1, left=0, top=0, width=64, height=48, primary=True)]
        self.color = color
        self.fail_open = fail_open
        self.fail_grab = fail_grab
        self.opened = False
        self.closed = False
        self.grabbed_monitors: list[int] = []
        self._frame_number = 0
        self.thread_ids: set[int] = set()

    def open(self) -> tuple[Monitor, ...]:
        if self.fail_open:
            raise ScreenCaptureError("fake display unavailable")
        self.opened = True
        return tuple(self._monitors)

    def grab(self, monitor: Monitor) -> RawFrame:
        if self.fail_grab:
            raise ScreenCaptureError("fake grab failed")
        self.thread_ids.add(threading.get_ident())
        self.grabbed_monitors.append(monitor.index)
        self._frame_number += 1
        red, green, blue = self.color
        # One varied pixel column makes the JPEG less trivial while keeping tests deterministic.
        pixels = bytearray(bytes([blue, green, red, 255]) * (monitor.width * monitor.height))
        if monitor.width > 0 and monitor.height > 0:
            pixels[0] = self._frame_number % 256
        return RawFrame(width=monitor.width, height=monitor.height, bgra=bytes(pixels))

    def close(self) -> None:
        self.closed = True


class BlockingStdin:
    """File-like stdin that blocks until the test pushes a line ('' means EOF)."""

    def __init__(self) -> None:
        self._lines: queue.Queue[str] = queue.Queue()

    def push(self, line: str) -> None:
        if not line.endswith("\n") and line != "":
            line += "\n"
        self._lines.put(line)

    def readline(self) -> str:
        return self._lines.get()


async def wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 3.0,
    interval: float = 0.01,
    message: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError(f"timed out after {timeout:.2f}s waiting for {message}")


@dataclass
class TextRecorder:
    """Minimal stream for AgentSession console/status capture."""

    chunks: list[str] = field(default_factory=list)
    flush_count: int = 0

    def write(self, text: str) -> int:
        self.chunks.append(text)
        return len(text)

    def flush(self) -> None:
        self.flush_count += 1

    @property
    def text(self) -> str:
        return "".join(self.chunks)


class RecordingConsole:
    """TextIO-like object that captures whole lines and partial prompts."""

    def __init__(self) -> None:
        self._parts: list[str] = []

    def write(self, text: str) -> int:
        self._parts.append(text)
        return len(text)

    def flush(self) -> None:
        return

    @property
    def text(self) -> str:
        return "".join(self._parts)


class EventCollector:
    """Consume one GeminiLiveClient.events() stream in the background for assertions."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self.events: list[Any] = []
        self._task = asyncio.create_task(self._run(), name="test-event-collector")

    async def _run(self) -> None:
        async for event in self._client.events():
            self.events.append(event)

    async def wait_for(self, predicate: Callable[[Any], bool], *, timeout: float = 3.0) -> Any:
        await wait_until(
            lambda: any(predicate(event) for event in self.events),
            timeout=timeout,
            message="matching server event",
        )
        return next(event for event in self.events if predicate(event))

    async def wait_closed(self, *, timeout: float = 3.0) -> None:
        await asyncio.wait_for(self._task, timeout=timeout)

    async def stop(self) -> None:
        if not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
