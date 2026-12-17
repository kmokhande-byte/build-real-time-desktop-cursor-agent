"""Poll the foreground window and report title changes for adaptive frame bursts."""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)


def _read_windows_foreground() -> str | None:
    try:
        import ctypes

        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        length = user32.GetWindowTextLengthW(hwnd)
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        title = buffer.value.strip()
        return title or None
    except Exception:
        return None


def _read_x11_foreground() -> str | None:
    try:
        active = subprocess.run(
            ["xprop", "-root", "-notype", "_NET_ACTIVE_WINDOW"],
            capture_output=True,
            text=True,
            timeout=0.4,
            check=False,
        )
        if active.returncode != 0:
            return None
        parts = active.stdout.strip().split()
        if not parts:
            return None
        window_id = parts[-1]
        if window_id in ("0x0", "0x0L"):
            return None
        detail = subprocess.run(
            ["xprop", "-id", window_id, "-notype", "_NET_WM_NAME", "WM_NAME", "WM_CLASS"],
            capture_output=True,
            text=True,
            timeout=0.4,
            check=False,
        )
        if detail.returncode != 0:
            return None
        return detail.stdout.strip() or None
    except Exception:
        return None


def platform_foreground_reader() -> Callable[[], str | None]:
    if sys.platform.startswith("win"):
        return _read_windows_foreground
    if sys.platform.startswith("linux"):
        return _read_x11_foreground
    return lambda: None


class WindowTracker:
    """Calls ``on_change(title)`` when the foreground window title changes."""

    def __init__(
        self,
        *,
        interval: float = 0.1,
        on_change: Callable[[str], None] | None = None,
        reader: Callable[[], str | None] | None = None,
    ) -> None:
        self._interval = interval
        self._on_change = on_change
        self._reader = reader or platform_foreground_reader()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._current: str | None = None
        self._has_baseline = False
        self.changes = 0

    @property
    def current(self) -> str | None:
        with self._lock:
            return self._current

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        thread = threading.Thread(target=self._run, name="window-tracker", daemon=True)
        self._thread = thread
        thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                title = self._reader()
            except Exception:
                title = None
            if title is not None:
                with self._lock:
                    changed = self._has_baseline and title != self._current
                    self._current = title
                    self._has_baseline = True
                if changed:
                    self.changes += 1
                    if self._on_change is not None:
                        try:
                            self._on_change(title)
                        except Exception:
                            logger.debug("window change callback failed", exc_info=True)
            self._stop.wait(self._interval)

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        self._thread = None
