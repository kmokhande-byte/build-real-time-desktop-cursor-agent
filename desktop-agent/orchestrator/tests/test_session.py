from __future__ import annotations

import asyncio
import base64
import contextlib
import io

from PIL import Image

from cursor_agent.config import Settings
from cursor_agent.input_control import Monitor
from cursor_agent.session import AgentSession

from helpers import (
    BlockingStdin,
    FakeInputBackend,
    FakeScreenSource,
    RecordingConsole,
    wait_until,
)
from mock_live_server import MockSession


async def test_session_streams_frames_clicks_once_per_call_id_and_prints_reply(make_server) -> None:
    function_result_count = 0

    async def behavior(session: MockSession) -> None:
        nonlocal function_result_count
        interaction = session.interaction
        while True:
            event = await session.recv()
            kind = event.get("event_type")
            if kind in ("interaction.disconnect", "interaction.cancel"):
                return
            if kind == "input":
                await interaction.emit(
                    {
                        "event_type": "function_call",
                        "call_id": "call_1",
                        "name": "move_and_click",
                        "arguments": {"x": 500, "y": 500, "button": "left", "clicks": 1},
                    }
                )
            elif kind == "function_result":
                function_result_count += 1
                if function_result_count == 1:
                    # A different event carrying the same call_id must not click again.
                    await interaction.emit(
                        {
                            "event_type": "function_call",
                            "call_id": "call_1",
                            "name": "move_and_click",
                            "arguments": {"x": 900, "y": 900, "button": "right"},
                        }
                    )
                else:
                    await interaction.emit(
                        {"event_type": "step.start", "index": 0, "step": {"type": "model_output"}}
                    )
                    await interaction.emit(
                        {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": "Clicked the center."}}
                    )
                    await interaction.emit({"event_type": "step.stop", "index": 0})

    server = await make_server(behavior=behavior)
    primary = Monitor(index=1, left=0, top=0, width=1920, height=1080, primary=True)
    secondary = Monitor(index=2, left=1920, top=0, width=1920, height=1080)
    source = FakeScreenSource([primary, secondary], color=(30, 120, 210))
    backend = FakeInputBackend(position=(50, 50))
    stdin = BlockingStdin()
    console = RecordingConsole()
    status = RecordingConsole()
    session = AgentSession(
        server.settings(),
        console=console,
        status_stream=status,
        stdin=stdin,
        interactive=False,
        screen_source_factory=lambda: source,
        input_backend=backend,
    )
    task = asyncio.create_task(session.run())
    try:
        stdin.push("click the center")
        await wait_until(
            lambda: "Clicked the center." in console.text,
            timeout=5.0,
            message="model reply after click",
        )
        assert len(backend.clicks) == 1
        click = backend.clicks[0]
        assert (click.x, click.y, click.button, click.clicks) == (960, 540, "left", 1)
        assert click.settle_seconds == 0.0
        assert console.text.count("[tool] move_and_click -> pixel (960, 540) on monitor 1") == 2

        interaction = next(iter(server.interactions.values()))
        await wait_until(
            lambda: len(interaction.video_frames) >= 1,
            timeout=4.0,
            message="first JPEG frame at the server",
        )
        assert interaction.text_inputs == ["click the center"]
        results = interaction.function_results
        assert len(results) == 2
        assert all(result["call_id"] == "call_1" for result in results)
        assert all(result["is_error"] is False for result in results)
        assert results[0]["result"] == results[1]["result"]
        assert results[0]["result"]["pixel"] == {"x": 960, "y": 540}
        assert results[0]["result"]["clicked"] is True

        raw_jpeg = base64.b64decode(interaction.video_frames[0]["data"])
        assert raw_jpeg.startswith(b"\xff\xd8")
        with Image.open(io.BytesIO(raw_jpeg)) as image:
            assert image.format == "JPEG"
            assert image.size == (1280, 720)
        assert server.create_requests[0]["tools"][0]["name"] == "move_and_click"
        assert source.opened is True
        assert "screen ready" in status.text

        stdin.push("/quit")
        exit_code = await asyncio.wait_for(task, timeout=5.0)
        assert exit_code == 0
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    await wait_until(
        lambda: any(event.get("event_type") == "interaction.disconnect" for _conn, event in interaction.received),
        timeout=1.0,
        message="disconnect after /quit",
    )
    assert source.closed is True


async def test_session_without_screen_is_text_only_and_omits_the_click_tool(make_server) -> None:
    server = await make_server()
    stdin = BlockingStdin()
    console = RecordingConsole()
    status = RecordingConsole()
    session = AgentSession(
        server.settings(),
        console=console,
        status_stream=status,
        stdin=stdin,
        interactive=False,
        screen_source_factory=None,
    )
    task = asyncio.create_task(session.run())
    try:
        stdin.push("hello without screen")
        await wait_until(
            lambda: "echo: hello without screen" in console.text,
            timeout=3.0,
            message="echoed reply",
        )
        interaction = next(iter(server.interactions.values()))
        assert server.create_requests[0]["tools"] == []
        assert interaction.video_frames == []
        assert interaction.text_inputs == ["hello without screen"]
        assert "screen ready" not in status.text
        stdin.push("/quit")
        assert await asyncio.wait_for(task, timeout=3.0) == 0
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


async def test_session_degrades_to_text_only_when_screen_source_cannot_open(make_server) -> None:
    server = await make_server()
    source = FakeScreenSource(fail_open=True)
    stdin = BlockingStdin()
    console = RecordingConsole()
    status = RecordingConsole()
    session = AgentSession(
        server.settings(),
        console=console,
        status_stream=status,
        stdin=stdin,
        interactive=False,
        screen_source_factory=lambda: source,
        input_backend=FakeInputBackend(),
    )
    task = asyncio.create_task(session.run())
    try:
        stdin.push("still here")
        await wait_until(lambda: "echo: still here" in console.text, timeout=3.0, message="text-only fallback reply")
        assert "screen capture disabled" in status.text
        assert "fake display unavailable" in status.text
        assert server.create_requests[0]["tools"] == []
        assert next(iter(server.interactions.values())).video_frames == []
        stdin.push("")
        assert await asyncio.wait_for(task, timeout=3.0) == 0
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


async def test_session_returns_2_without_api_key() -> None:
    status = RecordingConsole()
    session = AgentSession(
        Settings(),
        console=RecordingConsole(),
        status_stream=status,
        stdin=BlockingStdin(),
        screen_source_factory=None,
    )
    assert await session.run() == 2
    assert "GEMINI_API_KEY" in status.text


async def test_session_returns_1_on_fatal_live_error(make_server) -> None:
    server = await make_server(expected_api_key="the-right-key")
    status = RecordingConsole()
    console = RecordingConsole()
    session = AgentSession(
        server.settings(api_key="the-wrong-key"),
        console=console,
        status_stream=status,
        stdin=BlockingStdin(),
        screen_source_factory=None,
    )
    assert await session.run() == 1
    assert "live session failed" in status.text
    assert "HTTP 401" in status.text
