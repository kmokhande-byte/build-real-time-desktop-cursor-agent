from __future__ import annotations

import io
import os
import re
import subprocess
import sys
import time

import pytest
from PIL import Image

from cursor_agent.capture import (
    MssScreenSource,
    RawFrame,
    ScreenCaptureError,
    ScreenStreamer,
    encode_jpeg,
)
from cursor_agent.input_control import InputUnavailableError, Monitor, PynputInputBackend

from helpers import FakeScreenSource, wait_until


def _raw(width: int, height: int) -> RawFrame:
    # Repeating byte stripes exercise the encoder without any random data.
    pattern = bytes([255, 0, 0, 255, 0, 255, 0, 255, 0, 0, 255, 255, 200, 200, 200, 255])
    pixels = pattern * ((width * height * 4 + len(pattern) - 1) // len(pattern))
    return RawFrame(width=width, height=height, bgra=pixels[: width * height * 4])


def _jpeg_size(data: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "JPEG"
        assert image.mode == "RGB"
        return image.size


def test_encode_jpeg_downscales_1080p_to_720p_at_quality_70() -> None:
    jpeg = encode_jpeg(_raw(1920, 1080), max_width=1280, max_height=720, quality=70)
    assert jpeg.startswith(b"\xff\xd8")
    assert jpeg.endswith(b"\xff\xd9")
    assert _jpeg_size(jpeg) == (1280, 720)
    assert 1_000 < len(jpeg) < 400_000


@pytest.mark.parametrize(
    ("source_size", "box", "expected"),
    [
        ((1920, 1080), (1024, 576), (1024, 576)),
        ((1366, 768), (1280, 720), (1280, 719)),
        ((800, 600), (1280, 720), (800, 600)),
        ((1080, 1920), (1280, 720), (405, 720)),
        ((3840, 2160), (1280, 720), (1280, 720)),
        ((100, 50), (100, 100), (100, 50)),
    ],
)
def test_encode_jpeg_fits_box_without_upscaling(
    source_size: tuple[int, int], box: tuple[int, int], expected: tuple[int, int]
) -> None:
    jpeg = encode_jpeg(_raw(*source_size), max_width=box[0], max_height=box[1], quality=70)
    assert _jpeg_size(jpeg) == expected


def test_encode_jpeg_rejects_short_buffers_and_bad_dimensions() -> None:
    with pytest.raises(ScreenCaptureError, match="expected"):
        encode_jpeg(RawFrame(width=10, height=10, bgra=b"\x00" * 20), max_width=10, max_height=10, quality=70)
    with pytest.raises(ScreenCaptureError, match="dimensions"):
        encode_jpeg(RawFrame(width=0, height=10, bgra=b""), max_width=10, max_height=10, quality=70)


async def test_streamer_delivers_at_one_fps_and_tracks_streamed_monitor() -> None:
    primary = Monitor(index=1, left=0, top=0, width=64, height=48, primary=True)
    secondary = Monitor(index=2, left=64, top=0, width=64, height=48)
    source = FakeScreenSource([primary, secondary], color=(10, 200, 30))
    frames = []
    statuses: list[str] = []

    async def on_frame(frame):
        frames.append(frame)
        return True

    streamer = ScreenStreamer(
        source,
        on_frame=on_frame,
        fps=1.0,
        quality=70,
        max_width=1280,
        max_height=720,
        on_status=statuses.append,
    )
    await streamer.open()
    assert streamer.current_monitor is primary
    streamer.set_monitor_selector(lambda: secondary)
    started = time.monotonic()
    await streamer.start()
    try:
        await wait_until(lambda: len(frames) >= 2, timeout=3.0, message="two 1 FPS frames")
    finally:
        stopped = time.monotonic()
        await streamer.stop()

    assert stopped - started >= 0.9
    assert streamer.frames_captured >= 2
    assert streamer.frames_delivered >= 2
    assert [frame.monitor.index for frame in frames] == [2, 2]
    assert streamer.current_monitor is secondary
    assert source.grabbed_monitors[0] == 2
    assert len(source.thread_ids) == 1
    assert source.closed is True
    assert _jpeg_size(frames[0].jpeg) == (64, 48)
    assert statuses == []


async def test_streamer_open_failure_propagates_and_can_clean_up() -> None:
    source = FakeScreenSource(fail_open=True)

    async def on_frame(_frame):
        return True

    streamer = ScreenStreamer(source, on_frame=on_frame)
    with pytest.raises(ScreenCaptureError, match="fake display unavailable"):
        await streamer.open()
    await streamer.stop()
    assert streamer.current_monitor is None


async def test_streamer_recovers_from_a_transient_grab_failure() -> None:
    source = FakeScreenSource(fail_grab=True)
    frames = []
    statuses: list[str] = []

    async def on_frame(frame):
        frames.append(frame)
        return True

    streamer = ScreenStreamer(
        source,
        on_frame=on_frame,
        fps=1.0,
        quality=70,
        max_width=64,
        max_height=48,
        on_status=statuses.append,
    )
    await streamer.open()
    await streamer.start()
    try:
        await wait_until(lambda: any("failing" in item for item in statuses), timeout=2.0, message="capture failure")
        source.fail_grab = False
        await wait_until(lambda: len(frames) >= 1, timeout=3.0, message="recovered frame")
        await wait_until(lambda: any("recovered" in item for item in statuses), timeout=1.0, message="recovery status")
    finally:
        await streamer.stop()
    assert len(frames) >= 1


def test_real_mss_and_pynput_report_missing_display_cleanly() -> None:
    if not sys.platform.startswith("linux"):
        MssScreenSource()
        PynputInputBackend()
        return
    env = {key: value for key, value in os.environ.items() if key not in {"DISPLAY", "WAYLAND_DISPLAY"}}
    script = (
        "from cursor_agent.capture import MssScreenSource\n"
        "from cursor_agent.input_control import PynputInputBackend\n"
        "for name, call in (('mss', MssScreenSource().open), ('pynput', PynputInputBackend().position)):\n"
        "    try:\n"
        "        call()\n"
        "    except Exception as exc:\n"
        "        print(f'{name}:error:{exc}')\n"
        "    else:\n"
        "        print(f'{name}:ok')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    reported = dict(line.split(":", 1) for line in proc.stdout.splitlines() if ":" in line)
    assert re.search(r"DISPLAY|display|X11", reported.get("mss", "")), proc.stdout
    assert re.search(r"DISPLAY|display|X11", reported.get("pynput", "")), proc.stdout
