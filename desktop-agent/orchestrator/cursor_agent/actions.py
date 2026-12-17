"""System actions shared by hotkey, clipboard, focus-or-launch, and batch guards."""

from __future__ import annotations

import ctypes
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from .native_bridge import NativeClient, NativeError, NativeUnavailableError

logger = logging.getLogger(__name__)

KEY_ALIASES = {
    "control": "ctrl",
    "ctl": "ctrl",
    "return": "enter",
    "escape": "esc",
    "del": "delete",
    "cmd": "super",
    "command": "super",
    "meta": "super",
    "win": "super",
    "windows": "super",
    "option": "alt",
    "pgup": "pageup",
    "page_up": "pageup",
    "pgdn": "pagedown",
    "page_down": "pagedown",
    "arrowup": "up",
    "arrowdown": "down",
    "arrowleft": "left",
    "arrowright": "right",
    "spacebar": "space",
}
NAMED_KEYS = frozenset(
    {
        "ctrl",
        "shift",
        "alt",
        "super",
        "enter",
        "esc",
        "tab",
        "space",
        "backspace",
        "delete",
        "insert",
        "home",
        "end",
        "pageup",
        "pagedown",
        "up",
        "down",
        "left",
        "right",
        "capslock",
        "numlock",
        "printscreen",
        "pause",
        "menu",
        *(f"f{index}" for index in range(1, 13)),
    }
)


def normalize_key_name(raw: str) -> str:
    key = raw.strip().lower()
    return KEY_ALIASES.get(key, key)


def validate_hotkey_keys(keys: object, *, max_keys: int = 4) -> list[str]:
    if not isinstance(keys, list) or not keys or len(keys) > max_keys:
        raise ValueError(f"keys must be an array of 1 to {max_keys} key names")
    normalized: list[str] = []
    for item in keys:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("each key must be a non-empty string")
        key = normalize_key_name(item)
        if not (key in NAMED_KEYS or len(key) == 1):
            raise ValueError(f"unsupported key name: {item}")
        normalized.append(key)
    return normalized


class ActionError(RuntimeError):
    def __init__(self, message: str, *, code: str = "action_failed") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class WindowSnapshot:
    title: str
    app: str = ""
    id: int = 0
    bounds: Mapping[str, int] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"title": self.title, "app": self.app}
        if self.id:
            payload["id"] = self.id
        if self.bounds:
            payload["bounds"] = dict(self.bounds)
        return payload


class ActionBackend(Protocol):
    def hotkey(self, keys: Sequence[str]) -> None: ...

    def set_clipboard(self, text: str) -> None: ...

    def get_clipboard(self) -> str: ...

    def foreground_window(self) -> WindowSnapshot | None: ...

    def focus_or_launch(self, app_name: str) -> dict[str, Any]: ...


def _pynput_key_board(keys: Sequence[str]) -> None:
    try:
        from pynput.keyboard import Controller, Key, KeyCode
    except Exception as exc:
        raise ActionError(
            "keyboard input is unavailable (install pynput or build the native helper)",
            code="input_unavailable",
        ) from exc
    named = {
        "ctrl": Key.ctrl_l,
        "shift": Key.shift,
        "alt": Key.alt_l,
        "super": Key.cmd,
        "enter": Key.enter,
        "esc": Key.esc,
        "tab": Key.tab,
        "space": Key.space,
        "backspace": Key.backspace,
        "delete": Key.delete,
        "insert": Key.insert,
        "home": Key.home,
        "end": Key.end,
        "pageup": Key.page_up,
        "pagedown": Key.page_down,
        "up": Key.up,
        "down": Key.down,
        "left": Key.left,
        "right": Key.right,
        "capslock": Key.caps_lock,
        "numlock": Key.num_lock,
        "printscreen": Key.print_screen,
        "pause": Key.pause,
        "menu": Key.menu,
    }
    for index in range(1, 13):
        named[f"f{index}"] = getattr(Key, f"f{index}")
    try:
        controller = Controller()
        pressed: list[Any] = []
        for key in keys:
            target = named[key] if key in named else KeyCode.from_char(key)
            controller.press(target)
            pressed.append(target)
        for target in reversed(pressed):
            controller.release(target)
    except Exception as exc:
        raise ActionError(
            f"keyboard hotkey failed ({type(exc).__name__})",
            code="input_unavailable",
        ) from exc


def _windows_clipboard_get() -> str:
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    for _ in range(10):
        if user32.OpenClipboard(None):
            try:
                handle = user32.GetClipboardData(13)  # CF_UNICODETEXT
                if not handle:
                    return ""
                kernel32.GlobalLock.restype = ctypes.c_void_p
                pointer = kernel32.GlobalLock(handle)
                if not pointer:
                    return ""
                try:
                    return ctypes.wstring_at(pointer)
                finally:
                    kernel32.GlobalUnlock(handle)
            finally:
                user32.CloseClipboard()
    raise ActionError("could not open the Windows clipboard", code="clipboard_unavailable")


def _windows_clipboard_set(text: str) -> None:
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    data = (text + "\0").encode("utf-16-le")
    for _ in range(10):
        if user32.OpenClipboard(None):
            try:
                user32.EmptyClipboard()
                handle = kernel32.GlobalAlloc(0x0002, len(data))
                if not handle:
                    raise ActionError("could not allocate Windows clipboard memory", code="clipboard_unavailable")
                pointer = kernel32.GlobalLock(handle)
                ctypes.memmove(pointer, data, len(data))
                kernel32.GlobalUnlock(handle)
                if not user32.SetClipboardData(13, handle):
                    raise ActionError("could not set the Windows clipboard", code="clipboard_unavailable")
                return
            finally:
                user32.CloseClipboard()
    raise ActionError("could not open the Windows clipboard", code="clipboard_unavailable")


def _linux_clipboard_command(write: bool) -> list[str] | None:
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy" if write else "wl-paste"):
        return ["wl-copy"] if write else ["wl-paste", "--no-newline"]
    if shutil.which("xclip"):
        return ["xclip", "-selection", "clipboard"] if write else ["xclip", "-selection", "clipboard", "-o"]
    if shutil.which("xsel"):
        return ["xsel", "--clipboard", "--input"] if write else ["xsel", "--clipboard", "--output"]
    return None


def _macos_clipboard(write: bool) -> list[str]:
    return ["pbcopy"] if write else ["pbpaste"]


class SystemActionBackend:
    """Hotkey, clipboard, foreground, and focus/launch on top of native or OS fallbacks."""

    def __init__(
        self,
        *,
        native: NativeClient | None = None,
        binary: str | os.PathLike[str] | None = None,
        platform: str | None = None,
        which: Callable[[str], str | None] | None = None,
        launcher: Callable[[list[str]], int] | None = None,
    ) -> None:
        self._native = native
        self._binary = binary
        self._native_probed = native is not None
        self._platform = platform or sys.platform
        self._which = which or shutil.which
        self._launcher = launcher or self._default_launcher

    def _get_native(self) -> NativeClient | None:
        if not self._native_probed:
            self._native_probed = True
            client = NativeClient(self._binary)
            if client.ensure_started():
                self._native = client
        client = self._native
        if client is not None and not client.is_running():
            return None
        return client

    @staticmethod
    def _default_launcher(command: list[str]) -> int:
        try:
            kwargs: dict[str, Any] = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "stdin": subprocess.DEVNULL,
            }
            if sys.platform.startswith("win"):
                kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0)
            else:
                kwargs["start_new_session"] = True
            process = subprocess.Popen(command, **kwargs)
        except OSError as exc:
            raise ActionError(f"could not launch {command[0]}: {exc}", code="launch_failed") from exc
        return int(process.pid)

    def hotkey(self, keys: Sequence[str]) -> None:
        native = self._get_native()
        if native is not None:
            try:
                native.hotkey(list(keys))
                return
            except NativeUnavailableError:
                self._native = None
                self._native_probed = True
            except NativeError as exc:
                logger.debug("native hotkey failed, falling back to pynput: %s", exc)
        _pynput_key_board(keys)

    def set_clipboard(self, text: str) -> None:
        native = self._get_native()
        if native is not None:
            try:
                native.clipboard_set(text)
                return
            except NativeUnavailableError:
                self._native = None
            except NativeError as exc:
                logger.debug("native clipboard_set failed, falling back: %s", exc)
        if self._platform.startswith("win"):
            _windows_clipboard_set(text)
            return
        command = _macos_clipboard(True) if self._platform == "darwin" else _linux_clipboard_command(True)
        if command is None:
            raise ActionError(
                "no clipboard writer available (native helper, wl-copy, xclip, or xsel)",
                code="clipboard_unavailable",
            )
        try:
            result = subprocess.run(command, input=text.encode("utf-8"), timeout=1.0, check=False)
        except Exception as exc:
            raise ActionError(f"clipboard write failed ({type(exc).__name__})", code="clipboard_unavailable") from exc
        if result.returncode != 0:
            raise ActionError("clipboard write command failed", code="clipboard_unavailable")

    def get_clipboard(self) -> str:
        native = self._get_native()
        if native is not None:
            try:
                return native.clipboard_get()
            except NativeUnavailableError:
                self._native = None
            except NativeError as exc:
                logger.debug("native clipboard_get failed, falling back: %s", exc)
        if self._platform.startswith("win"):
            return _windows_clipboard_get()
        command = _macos_clipboard(False) if self._platform == "darwin" else _linux_clipboard_command(False)
        if command is None:
            raise ActionError(
                "no clipboard reader available (native helper, wl-paste, xclip, or xsel)",
                code="clipboard_unavailable",
            )
        try:
            result = subprocess.run(command, capture_output=True, timeout=1.0, check=False)
        except Exception as exc:
            raise ActionError(f"clipboard read failed ({type(exc).__name__})", code="clipboard_unavailable") from exc
        if result.returncode != 0:
            raise ActionError("clipboard read command failed", code="clipboard_unavailable")
        return result.stdout.decode("utf-8", errors="replace")

    def foreground_window(self) -> WindowSnapshot | None:
        native = self._get_native()
        if native is not None:
            try:
                window = native.foreground()
                if window and window.get("valid", True):
                    return WindowSnapshot(
                        title=str(window.get("title") or ""),
                        app=str(window.get("app") or ""),
                        id=int(window.get("id") or 0),
                        bounds=window.get("bounds") if isinstance(window.get("bounds"), Mapping) else None,
                    )
            except NativeUnavailableError:
                self._native = None
            except NativeError as exc:
                logger.debug("native foreground failed, falling back: %s", exc)
        if self._platform.startswith("win"):
            try:
                user32 = ctypes.windll.user32  # type: ignore[attr-defined]
                hwnd = user32.GetForegroundWindow()
                if not hwnd:
                    return None
                length = user32.GetWindowTextLengthW(hwnd)
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                title = buffer.value.strip()
                if not title:
                    return None
                return WindowSnapshot(title=title, app="", id=int(hwnd))
            except Exception:
                return None
        if self._platform.startswith("linux"):
            try:
                from .window_tracker import platform_foreground_reader

                title = platform_foreground_reader()()
            except Exception:
                title = None
            if title:
                return WindowSnapshot(title=title, app="")
        return None

    def _fallback_focus(self, query: str) -> dict[str, Any] | None:
        if self._platform.startswith("linux"):
            if self._which("wmctrl"):
                result = subprocess.run(["wmctrl", "-a", query], capture_output=True, timeout=1.0, check=False)
                if result.returncode == 0:
                    return {"title": query, "app": query}
            if self._which("xdotool"):
                search = subprocess.run(
                    ["xdotool", "search", "--name", query], capture_output=True, text=True, timeout=1.0, check=False
                )
                ids = [line.strip() for line in search.stdout.splitlines() if line.strip()]
                if ids:
                    subprocess.run(["xdotool", "windowactivate", ids[-1]], capture_output=True, timeout=1.0, check=False)
                    return {"title": query, "app": query}
        return None

    def focus_or_launch(self, app_name: str) -> dict[str, Any]:
        name = app_name.strip()
        if not name:
            raise ActionError("app_name must not be empty", code="invalid_arguments")
        native = self._get_native()
        if native is not None:
            try:
                window = native.focus(name)
                return {"action": "focused", "window": window}
            except NativeUnavailableError:
                self._native = None
            except NativeError as exc:
                if exc.code != "focus_failed" or "no window matches" not in str(exc):
                    logger.debug("native focus failed, trying fallbacks: %s", exc)
        focused = self._fallback_focus(name)
        if focused is not None:
            return {"action": "focused", "window": focused}
        executable = self._which(name)
        if executable is None:
            if self._platform.startswith("win") and os.path.exists(name):
                executable = name
            else:
                raise ActionError(
                    f"no open window or executable matches {name!r}",
                    code="app_not_found",
                )
        pid = self._launcher([executable])
        return {"action": "launched", "app": name, "pid": pid}
