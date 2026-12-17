"""Client for the optional C++20 native helper (native_core/build/cursor-native).

The helper is a long-lived process speaking newline-delimited JSON on stdin/stdout.
Every capture or input path falls back to the pure-Python implementation when the
helper binary or its display connection is unavailable.
"""

from __future__ import annotations

import json
import logging
import os
import select
import shutil
import subprocess
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .capture import RawFrame, ScreenCaptureError
from .input_control import InputUnavailableError, Monitor

logger = logging.getLogger(__name__)


class NativeError(RuntimeError):
    """The native helper returned an error or could not be reached."""

    def __init__(self, message: str, *, code: str = "native_error") -> None:
        super().__init__(message)
        self.code = code


class NativeUnavailableError(NativeError):
    """The native helper process is missing, exited, or did not launch."""


def default_binary_path() -> Path | None:
    override = os.environ.get("DESKTOP_AGENT_NATIVE_BIN")
    if override:
        path = Path(override)
        return path if path.exists() else None
    candidate = Path(__file__).resolve().parents[2] / "native_core" / "build" / "cursor-native"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    exe = candidate.with_suffix(".exe")
    if exe.is_file() and os.access(exe, os.X_OK):
        return exe
    found = shutil.which("cursor-native")
    return Path(found) if found else None


class NativeClient:
    """Thread-safe request/response client around one persistent helper process."""

    def __init__(self, binary: str | Path | None = None, *, timeout: float = 2.0) -> None:
        self._binary = Path(binary) if binary is not None else None
        self._timeout = timeout
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._buffer = bytearray()
        self._next_id = 1
        self._last_error: str | None = None
        self._closed = False
        self.backend: str | None = None

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def ensure_started(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            if self._proc is not None and self._proc.poll() is None:
                return True
            binary = self._binary or default_binary_path()
            if binary is None or not Path(binary).is_file():
                self._last_error = "native helper binary not built (run `make` in desktop-agent/native_core)"
                return False
            try:
                proc = subprocess.Popen(
                    [str(binary)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    bufsize=0,
                )
            except OSError as exc:
                self._last_error = f"could not start native helper: {exc}"
                return False
            self._binary = Path(binary)
            self._proc = proc
            self._buffer.clear()
            try:
                pong, _ = self._request_locked("ping")
            except NativeError as exc:
                self._last_error = str(exc)
                self._terminate_locked()
                return False
            self.backend = str(pong.get("backend") or "unknown")
            self._last_error = None
            return True

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            proc = self._proc
            if proc is not None and proc.poll() is None and proc.stdin is not None:
                try:
                    self._send_locked({"id": 0, "cmd": "quit"})
                    self._read_line_locked(time.monotonic() + 0.2)
                except Exception:
                    pass
            self._terminate_locked()

    def _terminate_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._buffer.clear()
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=0.3)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def _send_locked(self, payload: Mapping[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise NativeUnavailableError("native helper is not running")
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            proc.stdin.write(data)
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise NativeUnavailableError(f"native helper pipe closed: {exc}") from exc

    def _fill_locked(self, deadline: float) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise NativeUnavailableError("native helper is not running")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise NativeUnavailableError("native helper timed out")
        ready, _, _ = select.select([proc.stdout], [], [], remaining)
        if not ready:
            raise NativeUnavailableError("native helper timed out")
        chunk = os.read(proc.stdout.fileno(), 65536)
        if not chunk:
            raise NativeUnavailableError("native helper exited unexpectedly")
        self._buffer.extend(chunk)

    def _read_line_locked(self, deadline: float) -> str:
        while True:
            newline = self._buffer.find(b"\n")
            if newline >= 0:
                line = bytes(self._buffer[:newline])
                del self._buffer[: newline + 1]
                return line.decode("utf-8", errors="replace")
            self._fill_locked(deadline)

    def _read_exact_locked(self, size: int, deadline: float) -> bytes:
        while len(self._buffer) < size:
            self._fill_locked(deadline)
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data

    def _parse_response_locked(self, line: str) -> dict[str, Any]:
        try:
            response = json.loads(line)
        except json.JSONDecodeError as exc:
            raise NativeError(f"native helper sent invalid JSON: {exc}") from exc
        if not isinstance(response, dict):
            raise NativeError("native helper response must be a JSON object")
        if not response.get("ok"):
            error = response.get("error")
            if isinstance(error, Mapping):
                code = str(error.get("code") or "native_error")
                message = str(error.get("message") or "native helper failed")
            else:
                code = "native_error"
                message = "native helper failed"
            raise NativeError(message, code=code)
        return response

    def _request_locked(self, cmd: str, **fields: Any) -> tuple[dict[str, Any], bytes]:
        request_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"id": request_id, "cmd": cmd}
        payload.update({key: value for key, value in fields.items() if value is not None})
        self._send_locked(payload)
        deadline = time.monotonic() + self._timeout
        line = self._read_line_locked(deadline)
        response = self._parse_response_locked(line)
        binary = int(response.get("binary") or 0)
        data = b""
        if binary > 0:
            data = self._read_exact_locked(binary, deadline)
            self._read_exact_locked(1, deadline)  # trailing newline after the binary payload
        return response, data

    def request(self, cmd: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            if not self.ensure_started():
                raise NativeUnavailableError(self._last_error or "native helper is unavailable")
            try:
                response, _ = self._request_locked(cmd, **fields)
            except NativeError as exc:
                if isinstance(exc, NativeUnavailableError):
                    self._terminate_locked()
                raise
            return response

    def info(self) -> dict[str, Any]:
        return self.request("info")

    def pointer(self) -> tuple[int, int]:
        response = self.request("pointer")
        return int(response["x"]), int(response["y"])

    def grab(self, monitor_index: int) -> RawFrame:
        with self._lock:
            if not self.ensure_started():
                raise NativeUnavailableError(self._last_error or "native helper is unavailable")
            try:
                header, payload = self._request_locked("grab", monitor=monitor_index)
            except NativeError as exc:
                if isinstance(exc, NativeUnavailableError):
                    self._terminate_locked()
                raise
            width = int(header["width"])
            height = int(header["height"])
            expected = width * height * 4
            if len(payload) != expected:
                raise NativeError(f"native grab returned {len(payload)} bytes, expected {expected}")
            return RawFrame(width=width, height=height, bgra=payload)

    def hotkey(self, keys: list[str]) -> None:
        self.request("hotkey", keys=list(keys))

    def clipboard_set(self, text: str) -> None:
        self.request("clipboard_set", text=text)

    def clipboard_get(self) -> str:
        return str(self.request("clipboard_get").get("text") or "")

    def foreground(self) -> dict[str, Any]:
        window = self.request("foreground").get("window")
        return window if isinstance(window, dict) else {}

    def windows(self) -> list[dict[str, Any]]:
        items = self.request("windows").get("windows")
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    def focus(self, query: str) -> dict[str, Any]:
        window = self.request("focus", query=query).get("window")
        return window if isinstance(window, dict) else {}

    def tree(self) -> dict[str, Any]:
        tree = self.request("tree").get("tree")
        return tree if isinstance(tree, dict) else {}


class NativeScreenSource:
    """ScreenSource backed by the native helper's XShm/DXGI capture."""

    def __init__(self, client: NativeClient | None = None, *, binary: str | Path | None = None) -> None:
        self._client = client or NativeClient(binary)
        self._owns_client = client is None
        self._monitors: tuple[Monitor, ...] = ()
        self._scales: dict[int, float] = {}
        self._opened = False

    @property
    def backend(self) -> str | None:
        return self._client.backend

    @property
    def scales(self) -> dict[int, float]:
        return dict(self._scales)

    def open(self) -> tuple[Monitor, ...]:
        try:
            info = self._client.info()
        except NativeError as exc:
            raise ScreenCaptureError(str(exc)) from exc
        raw = info.get("monitors")
        if not isinstance(raw, list) or not raw:
            raise ScreenCaptureError("native helper reported no monitors")
        monitors: list[Monitor] = []
        scales: dict[int, float] = {}
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            index = int(item.get("index", len(monitors)))
            monitors.append(
                Monitor(
                    index=index,
                    left=int(item.get("left", 0)),
                    top=int(item.get("top", 0)),
                    width=int(item.get("width", 0)),
                    height=int(item.get("height", 0)),
                    primary=bool(item.get("primary", False)),
                )
            )
            scales[index] = float(item.get("scale", 1.0) or 1.0)
        if not monitors:
            raise ScreenCaptureError("native helper reported no valid monitors")
        self._monitors = tuple(monitors)
        self._scales = scales
        self._opened = True
        return self._monitors

    def grab(self, monitor: Monitor) -> RawFrame:
        if not self._opened:
            raise ScreenCaptureError("screen source is not open")
        try:
            return self._client.grab(monitor.index)
        except NativeError as exc:
            raise ScreenCaptureError(str(exc)) from exc

    def close(self) -> None:
        self._opened = False
        if self._owns_client:
            self._client.close()


class NativeInputBackend:
    """InputBackend backed by the native helper's XTest/uinput/SendInput path."""

    def __init__(self, client: NativeClient | None = None, *, binary: str | Path | None = None) -> None:
        self._client = client or NativeClient(binary)
        self._owns_client = client is None

    @property
    def backend(self) -> str | None:
        return self._client.backend

    def position(self) -> tuple[int, int]:
        try:
            return self._client.pointer()
        except NativeError as exc:
            raise InputUnavailableError(str(exc)) from exc

    def click(self, x: int, y: int, button: str, clicks: int, settle_seconds: float) -> None:
        try:
            self._client.request("move", x=x, y=y)
            if settle_seconds > 0:
                time.sleep(settle_seconds)
            self._client.request("click", x=x, y=y, button=button, clicks=clicks)
        except NativeError as exc:
            raise InputUnavailableError(str(exc)) from exc

    def hotkey(self, keys: list[str]) -> None:
        try:
            self._client.hotkey(keys)
        except NativeError as exc:
            raise InputUnavailableError(str(exc)) from exc

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
