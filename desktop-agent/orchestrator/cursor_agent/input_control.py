"""Normalized 0-1000 cursor control on top of pynput."""

from __future__ import annotations

import math
import sys
import time
import ctypes
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

BUTTONS = ("left", "right", "middle")


class InputUnavailableError(RuntimeError):
    """Cursor input cannot be used on this machine or display server."""


class ClickValidationError(ValueError):
    """A move_and_click argument payload is invalid."""


@dataclass(frozen=True, slots=True)
class Monitor:
    """A physical-pixel monitor rectangle as reported by the display server."""

    index: int
    left: int
    top: int
    width: int
    height: int
    primary: bool = False

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError("monitor width and height must be positive")

    def contains(self, x: float, y: float) -> bool:
        return self.left <= x < self.left + self.width and self.top <= y < self.top + self.height

    def from_normalized(self, x: float, y: float) -> tuple[int, int]:
        pixel_x = self.left + round(_coordinate("x", x) / 1000.0 * (self.width - 1))
        pixel_y = self.top + round(_coordinate("y", y) / 1000.0 * (self.height - 1))
        return pixel_x, pixel_y

    def to_dict(self) -> dict[str, int | bool]:
        return {
            "index": self.index,
            "left": self.left,
            "top": self.top,
            "width": self.width,
            "height": self.height,
            "primary": self.primary,
        }


def _coordinate(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ClickValidationError(f"{name} must be a number between 0 and 1000")
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1000.0:
        raise ClickValidationError(f"{name} must be between 0 and 1000, got {value!r}")
    return number


def normalized_to_pixel(monitor: Monitor, x: float, y: float) -> tuple[int, int]:
    """Map normalized coordinates on this physical monitor to a pixel inside its bounds."""

    return monitor.from_normalized(x, y)


@dataclass(frozen=True, slots=True)
class ClickRequest:
    x: float
    y: float
    button: str = "left"
    clicks: int = 1

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ClickRequest:
        if not isinstance(raw, Mapping):
            raise ClickValidationError("arguments must be a JSON object")
        unknown = set(raw) - {"x", "y", "button", "clicks"}
        if unknown:
            raise ClickValidationError(f"unknown arguments: {', '.join(sorted(unknown))}")
        if "x" not in raw or "y" not in raw:
            raise ClickValidationError("x and y are required")
        x = _coordinate("x", raw["x"])
        y = _coordinate("y", raw["y"])
        button = raw.get("button", "left")
        if button not in BUTTONS:
            raise ClickValidationError(f"button must be one of {', '.join(BUTTONS)}")
        clicks = raw.get("clicks", 1)
        if isinstance(clicks, bool) or not isinstance(clicks, int) or clicks not in (1, 2):
            raise ClickValidationError("clicks must be 1 or 2")
        return cls(x=x, y=y, button=button, clicks=clicks)


@dataclass(frozen=True, slots=True)
class ClickOutcome:
    request: ClickRequest
    monitor: Monitor
    pixel_x: int
    pixel_y: int

    def to_result(self) -> dict[str, Any]:
        return {
            "clicked": True,
            "pixel": {"x": self.pixel_x, "y": self.pixel_y},
            "normalized": {"x": self.request.x, "y": self.request.y},
            "button": self.request.button,
            "clicks": self.request.clicks,
            "monitor": self.monitor.index,
        }


class InputBackend(Protocol):
    """The blocking OS input calls behind the controller."""

    def position(self) -> tuple[int, int]: ...

    def click(self, x: int, y: int, button: str, clicks: int, settle_seconds: float) -> None: ...


class PynputInputBackend:
    """Lazy pynput mouse backend so the CLI can still start without a display."""

    def __init__(self) -> None:
        self._controller: Any = None
        self._buttons: dict[str, Any] = {}

    def _load(self) -> Any:
        if self._controller is not None:
            return self._controller
        try:
            from pynput.mouse import Button, Controller
        except Exception as exc:
            raise InputUnavailableError(
                "pynput mouse input is unavailable (on Linux, an X11 DISPLAY is required)"
            ) from exc
        try:
            controller = Controller()
        except Exception as exc:
            raise InputUnavailableError(
                "pynput could not open the display (on Linux, an X11 DISPLAY is required)"
            ) from exc
        self._buttons = {"left": Button.left, "right": Button.right, "middle": Button.middle}
        self._controller = controller
        return controller

    def position(self) -> tuple[int, int]:
        controller = self._load()
        try:
            x, y = controller.position
        except Exception as exc:
            raise InputUnavailableError(f"could not read the cursor position ({type(exc).__name__})") from exc
        return int(round(x)), int(round(y))

    def click(self, x: int, y: int, button: str, clicks: int, settle_seconds: float) -> None:
        controller = self._load()
        try:
            controller.position = (x, y)
            if settle_seconds > 0:
                time.sleep(settle_seconds)
            controller.click(self._buttons[button], clicks)
        except Exception as exc:
            raise InputUnavailableError(f"cursor click failed ({type(exc).__name__})") from exc


class InputController:
    """Chooses a monitor, maps normalized coordinates, and performs the click."""

    def __init__(
        self,
        monitors: tuple[Monitor, ...] | list[Monitor],
        *,
        backend: InputBackend | None = None,
        settle_seconds: float = 0.03,
    ) -> None:
        if not monitors:
            raise ValueError("at least one monitor is required")
        self._monitors = tuple(monitors)
        self._primary = next((monitor for monitor in self._monitors if monitor.primary), self._monitors[0])
        self._backend: InputBackend = backend or PynputInputBackend()
        if settle_seconds < 0:
            raise ValueError("settle_seconds must not be negative")
        self._settle_seconds = settle_seconds

    @property
    def monitors(self) -> tuple[Monitor, ...]:
        return self._monitors

    @property
    def primary(self) -> Monitor:
        return self._primary

    def monitor_for_point(self, x: float, y: float, *, fallback: Monitor | None = None) -> Monitor:
        for monitor in self._monitors:
            if monitor.contains(x, y):
                return monitor
        return fallback or self._primary

    def locate_monitor(self, *, fallback: Monitor | None = None) -> Monitor:
        """Return the monitor under the cursor, falling back when input cannot be read."""

        try:
            x, y = self._backend.position()
        except InputUnavailableError:
            return fallback or self._primary
        return self.monitor_for_point(x, y, fallback=fallback)

    def click_normalized(self, request: ClickRequest, *, monitor: Monitor | None = None) -> ClickOutcome:
        target = monitor or self.locate_monitor()
        pixel_x, pixel_y = normalized_to_pixel(target, request.x, request.y)
        self._backend.click(pixel_x, pixel_y, request.button, request.clicks, self._settle_seconds)
        return ClickOutcome(request=request, monitor=target, pixel_x=pixel_x, pixel_y=pixel_y)


def enable_dpi_awareness() -> None:
    """On Windows, opt into physical pixels before mss or pynput touch coordinates."""

    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
