from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from cursor_agent.capture import RawFrame, ScreenCaptureError
from cursor_agent.input_control import InputUnavailableError, Monitor
from cursor_agent.native_bridge import (
    NativeClient,
    NativeError,
    NativeInputBackend,
    NativeScreenSource,
    NativeUnavailableError,
    default_binary_path,
)

FAKE_HELPER = r'''
import json
import sys
import time

def send(obj, payload=b""):
    out = sys.stdout.buffer
    out.write((json.dumps(obj) + "\n").encode("utf-8"))
    if payload:
        out.write(payload + b"\n")
    out.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    request = json.loads(line)
    command = request.get("cmd")
    request_id = request.get("id")
    if command == "ping":
        send({"id": request_id, "ok": True, "backend": "fake", "version": "test"})
    elif command == "info":
        send({
            "id": request_id,
            "ok": True,
            "backend": "fake",
            "monitors": [
                {"index": 0, "left": 0, "top": 0, "width": 2, "height": 1, "scale": 1.5, "primary": True},
                {"index": 1, "left": 2, "top": 0, "width": 4, "height": 2, "scale": 1.0, "primary": False},
            ],
            "foreground": {},
        })
    elif command == "grab":
        width, height = 2, 1
        payload = bytes([10, 20, 30, 255]) * (width * height)
        send({"id": request_id, "ok": True, "width": width, "height": height, "binary": len(payload)}, payload)
    elif command == "pointer":
        send({"id": request_id, "ok": True, "x": 123, "y": 456})
    elif command in ("move", "click", "hotkey", "clipboard_set"):
        send({"id": request_id, "ok": True, "echo": request})
    elif command == "clipboard_get":
        send({"id": request_id, "ok": True, "text": "clip"})
    elif command == "foreground":
        send({"id": request_id, "ok": True, "window": {"valid": True, "title": "Editor", "app": "editor", "id": 7}})
    elif command == "focus":
        if request.get("query") == "missing":
            send({"id": request_id, "ok": False, "error": {"code": "focus_failed", "message": "no window matches: missing"}})
        else:
            send({"id": request_id, "ok": True, "window": {"valid": True, "title": "Editor", "app": "editor", "id": 7}})
    elif command == "fail":
        send({"id": request_id, "ok": False, "error": {"code": "grab_failed", "message": "capture failed"}})
    elif command == "slow":
        time.sleep(2.0)
        send({"id": request_id, "ok": True})
    elif command == "quit":
        send({"id": request_id, "ok": True, "closing": True})
        break
    else:
        send({"id": request_id, "ok": False, "error": {"code": "unknown_command", "message": command}})
'''


@pytest.fixture
def fake_helper(tmp_path: Path) -> Path:
    script = tmp_path / "fake-helper"
    script.write_text(f"#!{sys.executable}\n" + FAKE_HELPER, encoding="utf-8")
    script.chmod(0o755)
    return script


class FakeClient:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.closed = False
        self.backend = "fake"

    def request(self, cmd: str, **fields: Any) -> dict[str, Any]:
        self.requests.append((cmd, fields))
        return {"ok": True}

    def pointer(self) -> tuple[int, int]:
        return 11, 22

    def hotkey(self, keys: list[str]) -> None:
        self.requests.append(("hotkey", {"keys": list(keys)}))

    def grab(self, monitor_index: int) -> RawFrame:
        self.requests.append(("grab", {"monitor": monitor_index}))
        return RawFrame(width=1, height=1, bgra=b"\x01\x02\x03\xff")

    def info(self) -> dict[str, Any]:
        return {
            "monitors": [
                {"index": 0, "left": -1920, "top": 0, "width": 1920, "height": 1080, "scale": 1.25, "primary": False},
                {"index": 1, "left": 0, "top": 0, "width": 2560, "height": 1440, "scale": 1.5, "primary": True},
            ]
        }

    def close(self) -> None:
        self.closed = True


def test_native_client_roundtrip_and_binary_grab(fake_helper: Path) -> None:
    client = NativeClient(fake_helper)
    try:
        assert client.ensure_started() is True
        assert client.backend == "fake"
        assert client.request("ping")["version"] == "test"
        frame = client.grab(0)
        assert (frame.width, frame.height) == (2, 1)
        assert frame.bgra == bytes([10, 20, 30, 255]) * 2
        assert client.pointer() == (123, 456)
        assert client.clipboard_get() == "clip"
        assert client.foreground()["app"] == "editor"
        assert client.focus("editor")["title"] == "Editor"
        with pytest.raises(NativeError) as excinfo:
            client.focus("missing")
        assert excinfo.value.code == "focus_failed"
        with pytest.raises(NativeError) as excinfo:
            client.request("fail")
        assert excinfo.value.code == "grab_failed"
        # The connection remains usable after an application-level error.
        assert client.info()["monitors"][0]["width"] == 2
    finally:
        client.close()
    assert client.is_running() is False
    with pytest.raises(NativeUnavailableError):
        client.request("ping")


def test_native_client_timeout_kills_helper(fake_helper: Path) -> None:
    client = NativeClient(fake_helper, timeout=0.15)
    try:
        assert client.ensure_started() is True
        with pytest.raises(NativeUnavailableError):
            client.request("slow")
        assert client.is_running() is False
    finally:
        client.close()


def test_native_client_missing_binary_is_unavailable(tmp_path: Path) -> None:
    client = NativeClient(tmp_path / "does-not-exist")
    assert client.ensure_started() is False
    assert "not built" in (client.last_error or "")
    with pytest.raises(NativeUnavailableError):
        client.request("ping")
    client.close()


def test_native_client_request_latency_under_20ms(fake_helper: Path) -> None:
    client = NativeClient(fake_helper)
    try:
        assert client.ensure_started() is True
        samples: list[float] = []
        for _ in range(30):
            started = time.perf_counter()
            client.request("ping")
            samples.append((time.perf_counter() - started) * 1000.0)
        median = statistics.median(samples)
        assert median < 20.0, f"median round trip {median:.2f} ms"
    finally:
        client.close()


def test_native_screen_source_open_grab_and_scales(fake_helper: Path) -> None:
    client = FakeClient()
    source = NativeScreenSource(client)  # type: ignore[arg-type]
    monitors = source.open()
    assert [monitor.index for monitor in monitors] == [0, 1]
    assert monitors[0].left == -1920 and monitors[0].primary is False
    assert monitors[1].primary is True and monitors[1].width == 2560
    assert source.scales == {0: 1.25, 1: 1.5}
    frame = source.grab(monitors[1])
    assert (frame.width, frame.height) == (1, 1)
    assert client.requests[-1] == ("grab", {"monitor": 1})
    source.close()
    assert client.closed is False  # shared clients stay open


def test_native_screen_source_against_helper_process(fake_helper: Path) -> None:
    client = NativeClient(fake_helper)
    source = NativeScreenSource(client)
    try:
        monitors = source.open()
        assert len(monitors) == 2
        frame = source.grab(monitors[0])
        assert frame.bgra == bytes([10, 20, 30, 255]) * 2
    finally:
        source.close()


def test_native_screen_source_error_when_unavailable(tmp_path: Path) -> None:
    client = NativeClient(tmp_path / "missing")
    source = NativeScreenSource(client)
    with pytest.raises(ScreenCaptureError):
        source.open()


def test_native_input_backend_sequence() -> None:
    client = FakeClient()
    backend = NativeInputBackend(client)  # type: ignore[arg-type]
    assert backend.position() == (11, 22)
    backend.click(50, 60, "right", 2, 0.0)
    assert client.requests[-2:] == [
        ("move", {"x": 50, "y": 60}),
        ("click", {"x": 50, "y": 60, "button": "right", "clicks": 2}),
    ]
    backend.hotkey(["ctrl", "c"])
    assert client.requests[-1] == ("hotkey", {"keys": ["ctrl", "c"]})
    client.closed = False
    backend.close()
    assert client.closed is False  # shared clients stay open


def test_native_input_backend_maps_errors() -> None:
    class FailingClient(FakeClient):
        def pointer(self) -> tuple[int, int]:
            raise NativeError("no display", code="pointer_failed")

    backend = NativeInputBackend(FailingClient())  # type: ignore[arg-type]
    with pytest.raises(InputUnavailableError):
        backend.position()


def test_built_native_helper_responds_to_cli_flags() -> None:
    binary = default_binary_path()
    if binary is None:
        native_dir = Path(__file__).resolve().parents[2] / "native_core"
        build = subprocess.run(
            ["make", "-C", str(native_dir)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert build.returncode == 0, build.stderr
        binary = native_dir / "build" / "cursor-native"
    assert binary.exists()
    version = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=5, check=False)
    assert version.returncode == 0
    assert "cursor-native 0.3.0" in version.stdout
    help_result = subprocess.run([str(binary), "--help"], capture_output=True, text=True, timeout=5, check=False)
    assert help_result.returncode == 0
    assert "execute_batch" in help_result.stdout or "clipboard_set" in help_result.stdout

    env = {key: value for key, value in os.environ.items() if key not in {"DISPLAY", "WAYLAND_DISPLAY"}}
    env["CURSOR_NATIVE_INPUT"] = "xtest"
    headless = subprocess.run(
        [str(binary)],
        input='{"id":1,"cmd":"ping"}\n',
        capture_output=True,
        text=True,
        timeout=5,
        env=env,
        check=False,
    )
    if headless.returncode != 0:
        assert headless.returncode == 2
        assert "X11 display" in headless.stderr
