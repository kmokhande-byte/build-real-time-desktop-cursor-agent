from __future__ import annotations

import asyncio
import contextlib
import time

import pytest

from cursor_agent.capture import FrameGate, ScreenStreamer
from cursor_agent.input_control import Monitor

from helpers import FakeScreenSource, wait_until


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_frame_gate_idle_0_2_fps_and_burst_4_fps_after_trigger() -> None:
    clock = FakeClock()
    gate = FrameGate(idle_fps=0.2, burst_fps=4.0, burst_seconds=1.0, clock=clock)
    assert gate.delay() == 0.0  # first frame immediately
    gate.mark_captured()
    assert gate.delay() == pytest.approx(5.0)  # 0.2 FPS idle
    assert gate.is_bursting() is False

    clock.advance(5.0)
    assert gate.delay() == 0.0
    gate.mark_captured()

    # Trigger mid-idle: capture now, then 4 FPS for a 1 s window.
    clock.advance(1.0)
    assert gate.delay() == pytest.approx(4.0)
    gate.trigger_burst()
    assert gate.is_bursting() is True
    assert gate.bursts_triggered == 1
    assert gate.delay() == 0.0
    gate.mark_captured()
    assert gate.delay() == pytest.approx(0.25)
    clock.advance(0.25)
    assert gate.delay() == 0.0
    gate.mark_captured()

    # After the 1 s window passes, fall back to the idle interval from the last capture.
    clock.advance(1.0)
    assert gate.is_bursting() is False
    assert gate.delay() == pytest.approx(4.0, abs=1e-6)


def test_burst_trigger_extends_window_and_wakes_immediately() -> None:
    clock = FakeClock()
    gate = FrameGate(idle_fps=0.2, burst_fps=4.0, burst_seconds=1.0, clock=clock)
    gate.mark_captured()
    token = gate.wake_token
    gate.trigger_burst()
    assert gate.wake_token == token + 1
    assert gate.delay() == 0.0
    gate.mark_captured()
    clock.advance(0.8)
    gate.trigger_burst()
    clock.advance(0.5)
    assert gate.is_bursting() is True  # second trigger extended the burst
    clock.advance(0.6)
    assert gate.is_bursting() is False


async def test_streamer_idle_then_burst_frame_within_120ms_of_trigger() -> None:
    source = FakeScreenSource([Monitor(index=1, left=0, top=0, width=64, height=48, primary=True)])
    times: list[float] = []
    gate = FrameGate(idle_fps=1.0, burst_fps=20.0, burst_seconds=0.4)
    streamer = ScreenStreamer(source, on_frame=lambda frame: times.append(time.monotonic()) or True, gate=gate)
    await streamer.open()
    await streamer.start()
    try:
        await wait_until(lambda: len(times) == 1, timeout=2.0, message="initial frame")
        # Idle interval is 1 s: no frame in the next 0.3 s.
        await asyncio.sleep(0.3)
        assert len(times) == 1

        triggered = time.monotonic()
        gate.trigger_burst()
        await wait_until(lambda: len(times) >= 2, timeout=0.5, message="burst frame after trigger")
        first_burst_delay = times[1] - triggered
        assert first_burst_delay < 0.12, f"first burst frame took {first_burst_delay * 1000:.1f} ms"

        # Burst runs at 20 FPS: expect a few more frames inside the 0.4 s window.
        await asyncio.sleep(0.25)
        assert len(times) >= 4
        assert gate.bursts_triggered == 1
    finally:
        with contextlib.suppress(Exception):
            await streamer.stop()
    assert source.closed is True
