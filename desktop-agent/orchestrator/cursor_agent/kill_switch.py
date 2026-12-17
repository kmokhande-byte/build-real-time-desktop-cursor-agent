"""Sub-50 ms kill switch: double-Esc or armed pointer movement aborts the agent."""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from typing import Any

from .config import DEFAULT_ESC_DOUBLE_TAP_SECONDS, DEFAULT_KILL_MOVE_PIXELS

logger = logging.getLogger(__name__)


class HotkeyUnavailableError(RuntimeError):
    """Global keyboard/mouse hooks could not be installed."""


class KillSwitch:
    """Thread-safe abort flag driven by hardware input hooks or the dock Stop button.

    Double-tapping Esc within ``double_tap_seconds`` always triggers. Pointer movement is
    watched only while ``arm()`` is active (around agent-driven input) so ordinary mouse
    use does not abort the session.
    """

    def __init__(
        self,
        *,
        double_tap_seconds: float = DEFAULT_ESC_DOUBLE_TAP_SECONDS,
        move_pixels: float = DEFAULT_KILL_MOVE_PIXELS,
        clock: Callable[[], float] = time.monotonic,
        on_trigger: Callable[[str], None] | None = None,
    ) -> None:
        self._double_tap_seconds = double_tap_seconds
        self._move_pixels = move_pixels
        self._clock = clock
        self._listeners: list[Callable[[str], None]] = []
        if on_trigger is not None:
            self._listeners.append(on_trigger)
        self._lock = threading.Lock()
        self._abort = threading.Event()
        self._abort_timestamp: float | None = None
        self._reason: str | None = None
        self._latency_ms: float | None = None
        self._last_escape: float | None = None
        self._armed = False
        self._armed_distance = 0.0
        self._last_pointer: tuple[float, float] | None = None

    @property
    def aborted(self) -> bool:
        return self._abort.is_set()

    @property
    def reason(self) -> str | None:
        return self._reason

    @property
    def latency_ms(self) -> float | None:
        """How long the trigger took from the input timestamp to the abort callback returning."""

        return self._latency_ms

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def triggered_at(self) -> float | None:
        with self._lock:
            return self._abort_timestamp

    def on_escape(self, now: float | None = None) -> bool:
        """Register an Esc press; returns True when this press completes a double-tap."""

        stamp = self._clock() if now is None else now
        with self._lock:
            previous = self._last_escape
            if previous is not None and 0.0 <= stamp - previous <= self._double_tap_seconds:
                self._last_escape = None
                double_tap = True
            else:
                self._last_escape = stamp
                double_tap = False
        if double_tap:
            self.trigger("double-escape", now=stamp)
        return double_tap

    def arm(self, x: float | None = None, y: float | None = None) -> None:
        with self._lock:
            if self._abort.is_set():
                return
            self._armed = True
            self._armed_distance = 0.0
            if x is not None and y is not None:
                self._last_pointer = (float(x), float(y))

    def disarm(self) -> None:
        with self._lock:
            self._armed = False
            self._armed_distance = 0.0

    def on_pointer(self, x: float, y: float) -> bool:
        """Feed a global pointer position; returns True if this movement tripped the switch."""

        with self._lock:
            previous = self._last_pointer
            self._last_pointer = (float(x), float(y))
            if not self._armed or previous is None or self._abort.is_set():
                return False
            distance = math.hypot(float(x) - previous[0], float(y) - previous[1])
            self._armed_distance += distance
            tripped = self._armed_distance > self._move_pixels
        if tripped:
            self.trigger("pointer-move")
        return tripped

    def on_move(self, dx: float, dy: float) -> bool:
        with self._lock:
            if not self._armed or self._abort.is_set():
                return False
            self._armed_distance += math.hypot(dx, dy)
            tripped = self._armed_distance > self._move_pixels
        if tripped:
            self.trigger("pointer-move")
        return tripped

    def trigger(self, reason: str, now: float | None = None) -> float:
        """Set the atomic abort flag and run the callback; idempotent."""

        started = self._clock() if now is None else now
        with self._lock:
            if self._abort.is_set():
                return self._latency_ms or 0.0
            self._reason = reason
            self._armed = False
            self._abort_timestamp = started
            # The event is set inside the lock so waiters wake before the callback runs.
            self._abort.set()
        for listener in list(self._listeners):
            try:
                listener(reason)
            except Exception:  # The abort itself must never be blocked by a callback bug.
                logger.exception("kill switch callback failed")
        elapsed_ms = (self._clock() - started) * 1000.0
        with self._lock:
            if self._latency_ms is None:
                self._latency_ms = elapsed_ms
        return elapsed_ms

    def add_listener(self, callback: Callable[[str], None]) -> None:
        with self._lock:
            self._listeners.append(callback)

    def reset(self) -> None:
        with self._lock:
            self._abort.clear()
            self._reason = None
            self._latency_ms = None
            self._abort_timestamp = None
            self._last_escape = None
            self._armed = False
            self._armed_distance = 0.0

    def wait(self, timeout: float | None = None) -> bool:
        return self._abort.wait(timeout)


class HotkeyListener:
    """pynput global hooks for push-to-talk, double-Esc and pointer movement."""

    def __init__(
        self,
        kill_switch: KillSwitch,
        *,
        push_to_talk: str,
        on_ptt_press: Callable[[], None],
        on_ptt_release: Callable[[], None],
    ) -> None:
        self._kill_switch = kill_switch
        self._push_to_talk = push_to_talk
        self._on_ptt_press = on_ptt_press
        self._on_ptt_release = on_ptt_release
        self._keyboard_listener: Any = None
        self._mouse_listener: Any = None
        self._ptt_hotkey: Any = None
        self._ptt_down = False

    def start(self) -> None:
        try:
            from pynput import keyboard, mouse
        except Exception as exc:
            raise HotkeyUnavailableError(f"pynput is unavailable ({type(exc).__name__})") from exc
        try:
            self._ptt_hotkey = keyboard.HotKey.parse(self._push_to_talk)
        except ValueError as exc:
            raise HotkeyUnavailableError(f"invalid push-to-talk hotkey {self._push_to_talk!r}: {exc}") from exc

        def on_press(key: Any) -> None:
            if key == keyboard.Key.esc:
                self._kill_switch.on_escape()
            try:
                canonical = keyboard_listener.canonical(key)
                activated = self._ptt_hotkey.press(canonical)
            except Exception:
                logger.debug("hotkey press handling failed", exc_info=True)
                return
            if activated and not self._ptt_down:
                self._ptt_down = True
                self._on_ptt_press()

        def on_release(key: Any) -> None:
            try:
                canonical = keyboard_listener.canonical(key)
                deactivated = self._ptt_hotkey.release(canonical)
            except Exception:
                logger.debug("hotkey release handling failed", exc_info=True)
                return
            if deactivated and self._ptt_down:
                self._ptt_down = False
                self._on_ptt_release()

        try:
            keyboard_listener = keyboard.Listener(on_press=on_press, on_release=on_release)
            mouse_listener = mouse.Listener(on_move=self._on_pointer_move)
            keyboard_listener.start()
            mouse_listener.start()
        except Exception as exc:
            raise HotkeyUnavailableError(f"global input hooks could not start ({exc})") from exc
        self._keyboard_listener = keyboard_listener
        self._mouse_listener = mouse_listener

    def _on_pointer_move(self, x: float, y: float) -> None:
        self._kill_switch.on_pointer(x, y)

    def stop(self) -> None:
        for listener in (self._keyboard_listener, self._mouse_listener):
            if listener is not None:
                try:
                    listener.stop()
                except Exception:
                    logger.debug("listener stop failed", exc_info=True)
        self._keyboard_listener = None
        self._mouse_listener = None
        self._ptt_down = False
