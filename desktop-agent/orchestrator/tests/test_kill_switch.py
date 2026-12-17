from __future__ import annotations

import threading
import time

from cursor_agent.kill_switch import KillSwitch


class FakeClock:
    def __init__(self) -> None:
        self.now = 10.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_double_escape_within_600ms_triggers_but_slow_taps_do_not() -> None:
    clock = FakeClock()
    reasons: list[str] = []
    switch = KillSwitch(double_tap_seconds=0.6, clock=clock, on_trigger=reasons.append)

    assert switch.on_escape() is False
    clock.advance(0.3)
    assert switch.on_escape() is True
    assert switch.aborted is True
    assert switch.reason == "double-escape"
    assert reasons == ["double-escape"]

    # A fresh switch: two taps 0.9 s apart must not trigger.
    clock2 = FakeClock()
    switch2 = KillSwitch(double_tap_seconds=0.6, clock=clock2, on_trigger=reasons.append)
    assert switch2.on_escape() is False
    clock2.advance(0.9)
    assert switch2.on_escape() is False
    assert switch2.aborted is False
    clock2.advance(0.5)
    assert switch2.on_escape() is True


def test_pointer_move_over_80px_triggers_only_while_armed() -> None:
    gate = KillSwitch(move_pixels=80.0)
    assert gate.on_move(200, 0) is False  # not armed
    gate.arm()
    assert gate.on_move(30, 0) is False
    assert gate.on_move(30, 0) is False
    assert gate.aborted is False
    assert gate.on_move(30, 0) is True  # 90 px total > 80 px
    assert gate.aborted is True
    assert gate.reason == "pointer-move"


def test_pointer_coordinates_accumulate_distance_and_disarm_resets() -> None:
    gate = KillSwitch(move_pixels=80.0)
    gate.on_pointer(100, 100)
    gate.arm()
    assert gate.on_pointer(140, 100) is False  # 40 px
    gate.disarm()
    assert gate.on_pointer(300, 100) is False  # moved while disarmed
    gate.arm()
    assert gate.on_pointer(330, 100) is False  # 30 px after arm baseline
    assert gate.on_pointer(381, 100) is True  # 81 px total, strictly over the limit
    assert gate.aborted is True


def test_trigger_is_idempotent_and_measures_latency_under_50ms() -> None:
    released = threading.Event()
    stop_times: list[float] = []

    def on_trigger(reason: str) -> None:
        stop_times.append(time.perf_counter())
        released.set()

    switch = KillSwitch(on_trigger=on_trigger)
    started = time.perf_counter()
    latency = switch.trigger("stop-button")
    assert released.is_set()
    assert stop_times[0] - started < 0.05
    assert latency < 50.0
    assert switch.latency_ms is not None and switch.latency_ms < 50.0
    assert switch.trigger("second") == latency  # idempotent; callback not run again
    assert stop_times and len(stop_times) == 1

    # Listener added later (session wiring) is invoked too and stays fast.
    seen: list[str] = []
    listener_switch = KillSwitch()
    listener_switch.add_listener(seen.append)
    t0 = time.perf_counter()
    listener_switch.trigger("stop-button")
    assert seen == ["stop-button"]
    assert (time.perf_counter() - t0) * 1000.0 < 50.0
