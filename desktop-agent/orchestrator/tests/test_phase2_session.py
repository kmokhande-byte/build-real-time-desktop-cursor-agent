from __future__ import annotations

import asyncio
import base64
import contextlib
import queue
import time

from overlay_ui.state import HudState

from cursor_agent.audio import VoiceController
from cursor_agent.input_control import Monitor
from cursor_agent.kill_switch import KillSwitch
from cursor_agent.session import AgentSession

from helpers import (
    BlockingStdin,
    FakeInputBackend,
    FakeScreenSource,
    RecordingConsole,
    wait_until,
)
from mock_live_server import MockSession


class FakeMic:
    def __init__(self) -> None:
        self._chunks: queue.Queue[bytes] = queue.Queue()
        self.started = 0
        self.stopped = 0

    def push(self, chunk: bytes) -> None:
        self._chunks.put(chunk)

    def start(self) -> None:
        self.started += 1

    def read(self, timeout: float) -> bytes | None:
        try:
            return self._chunks.get(timeout=timeout)
        except queue.Empty:
            return None

    def stop(self) -> None:
        self.stopped += 1

    def close(self) -> None:
        self.stop()


class FakeSpeaker:
    def __init__(self) -> None:
        self.played: list[bytes] = []
        self.stop_times: list[float] = []

    def play(self, pcm: bytes) -> None:
        self.played.append(pcm)

    def stop(self) -> None:
        self.stop_times.append(time.perf_counter())

    def close(self) -> None:
        self.stop()

    @property
    def playing(self) -> bool:
        return bool(self.played) and not self.stop_times


class FakeHud:
    def __init__(self, *, on_text, on_ptt, on_stop) -> None:
        self.on_text = on_text
        self.on_ptt = on_ptt
        self.on_stop = on_stop
        self.state = HudState()
        self.statuses: list[str] = []
        self.listening = False
        self.speaking = False
        self.clicks: list[tuple[float, float, str]] = []
        self.annotations: list[tuple[int, int, str, str]] = []
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def set_status(self, text: str) -> None:
        self.statuses.append(text)

    def set_listening(self, listening: bool) -> None:
        self.listening = listening

    def set_speaking(self, speaking: bool) -> None:
        self.speaking = speaking

    def click(self, x: float, y: float, button: str = "left") -> None:
        self.clicks.append((x, y, button))
        self.state.click(x, y, button)

    def annotate(self, x: float, y: float, shape: str = "ring", label: str = "", *, ttl: float = 3.0) -> int:
        self.annotations.append((x, y, shape, label))
        return self.state.annotate(x, y, shape, label, ttl=ttl).annotation_id

    def clear_annotations(self) -> None:
        self.state.clear_annotations()


class FakeWindowTracker:
    def __init__(self, on_change) -> None:
        self.on_change = on_change
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True


async def test_session_voice_annotate_click_ripple_and_bursts(make_server) -> None:
    annotations_seen: list[str] = []

    async def behavior(session: MockSession) -> None:
        interaction = session.interaction
        while True:
            event = await session.recv()
            kind = event.get("event_type")
            if kind in ("interaction.disconnect", "interaction.cancel"):
                return
            if kind == "input":
                text = " ".join(
                    block.get("text", "")
                    for block in event.get("content", [])
                    if isinstance(block, dict) and block.get("type") == "text"
                )
                if "annotate" in text:
                    await interaction.emit(
                        {
                            "event_type": "function_call",
                            "call_id": "call_annotate",
                            "name": "annotate_screen",
                            "arguments": {"x": 500, "y": 500, "shape": "ring", "label": "Center"},
                        }
                    )
                elif "click" in text:
                    await interaction.emit(
                        {
                            "event_type": "function_call",
                            "call_id": "call_click",
                            "name": "move_and_click",
                            "arguments": {"x": 500, "y": 500, "button": "left"},
                        }
                    )
            elif kind == "function_result":
                annotations_seen.append(event["call_id"])
                if event["call_id"] == "call_annotate":
                    await interaction.emit({"event_type": "output.audio.start", "stream_id": "a1"})
                    await interaction.emit(
                        {
                            "event_type": "output.audio.append",
                            "stream_id": "a1",
                            "mime_type": "audio/pcm;rate=24000",
                            "data": base64.b64encode(b"\x05\x00" * 480).decode("ascii"),
                        }
                    )
                    await interaction.emit({"event_type": "output.audio.stop", "stream_id": "a1"})
                await interaction.emit({"event_type": "step.start", "index": 0, "step": {"type": "model_output"}})
                await interaction.emit(
                    {
                        "event_type": "step.delta",
                        "index": 0,
                        "delta": {"type": "text", "text": f"done {event['call_id']}"},
                    }
                )
                await interaction.emit({"event_type": "step.stop", "index": 0})

    server = await make_server(behavior=behavior)
    hud_box: list[FakeHud] = []
    voice_box: list[tuple[VoiceController, FakeMic, FakeSpeaker]] = []
    tracker_box: list[FakeWindowTracker] = []

    async def voice_factory(client, on_state_cb):
        mic = FakeMic()
        speaker = FakeSpeaker()
        controller = VoiceController(client, mic, speaker, on_state=on_state_cb)
        voice_box.append((controller, mic, speaker))
        return controller

    def hud_factory(**callbacks):
        hud = FakeHud(**callbacks)
        hud_box.append(hud)
        return hud

    def tracker_factory(on_change):
        tracker = FakeWindowTracker(on_change)
        tracker_box.append(tracker)
        return tracker

    source = FakeScreenSource([Monitor(index=1, left=0, top=0, width=1920, height=1080, primary=True)])
    backend = FakeInputBackend(position=(10, 10))
    stdin = BlockingStdin()
    console = RecordingConsole()
    status = RecordingConsole()
    settings = server.settings(adaptive_gating=True, idle_fps=1.0, burst_fps=2.0, burst_seconds=0.3)
    session = AgentSession(
        settings,
        console=console,
        status_stream=status,
        stdin=stdin,
        interactive=False,
        screen_source_factory=lambda: source,
        input_backend=backend,
        hud_factory=hud_factory,
        voice_factory=voice_factory,
        window_tracker_factory=tracker_factory,
    )
    task = asyncio.create_task(session.run())
    try:
        await wait_until(lambda: bool(hud_box) and bool(voice_box) and bool(tracker_box), timeout=3.0, message="HUD, voice, tracker")
        hud = hud_box[0]
        voice, mic, speaker = voice_box[0]
        tracker = tracker_box[0]
        assert hud.started and tracker.started

        # The annotate tool and manual-VAD audio config are advertised on create.
        await wait_until(lambda: bool(server.create_requests), timeout=3.0, message="create request")
        create = server.create_requests[0]
        tool_names = [tool["name"] for tool in create["tools"]]
        assert tool_names == [
            "move_and_click",
            "press_hotkey",
            "clipboard_paste",
            "focus_or_launch",
            "annotate_screen",
            "execute_batch",
            "request_approval",
        ]
        assert create["generation_config"]["audio_config"]["vad_mode"] == "manual"

        # annotate_screen -> overlay ring at the normalized point, audio reply played.
        stdin.push("annotate the center")
        await wait_until(lambda: "done call_annotate" in console.text, timeout=4.0, message="annotate reply")
        assert hud.annotations == [(960, 540, "ring", "Center")]
        assert len(hud.state.snapshot().annotations) == 1
        assert speaker.played == [b"\x05\x00" * 480]
        await wait_until(lambda: hud.speaking, timeout=1.0, message="hud speaking state")

        # Text input interrupts in-flight voice playback.
        stops_before = len(speaker.stop_times)
        stdin.push("click the center")
        await wait_until(lambda: "done call_click" in console.text, timeout=4.0, message="click reply")
        assert len(speaker.stop_times) > stops_before
        assert backend.clicks and (backend.clicks[0].x, backend.clicks[0].y) == (960, 540)
        assert hud.clicks == [(960, 540, "left")]
        assert session._gate is not None and session._gate.bursts_triggered >= 1

        # A foreground-window change also triggers a burst.
        bursts_before = session._gate.bursts_triggered
        tracker.on_change("Untitled - Notepad")
        assert session._gate.bursts_triggered == bursts_before + 1

        # Push-to-talk from the dock callback streams 16 kHz chunks and closes the activity.
        hud.on_ptt(True)
        await wait_until(lambda: voice.listening and mic.started == 1, timeout=2.0, message="ptt press")
        assert hud.listening is True
        mic.push(b"\x07\x00" * 640)
        interaction = next(iter(server.interactions.values()))
        await wait_until(lambda: len(interaction.audio_chunks) >= 1, timeout=2.0, message="mic chunk")
        assert interaction.audio_chunks[0]["mime_type"] == "audio/pcm;rate=16000"
        hud.on_ptt(False)
        await wait_until(lambda: not voice.listening and mic.stopped >= 1, timeout=2.0, message="ptt release")
        assert interaction.audio_activity[-2:] == ["input.audio.activity_start", "input.audio.activity_end"]
        assert hud.listening is False

        stdin.push("/quit")
        exit_code = await asyncio.wait_for(task, timeout=5.0)
        assert exit_code == 0
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
    assert hud_box[0].stopped is True
    assert tracker_box[0].stopped is True


async def test_double_escape_kill_switch_stops_session_and_audio_under_50ms(make_server) -> None:
    async def behavior(session: MockSession) -> None:
        while True:
            event = await session.recv()
            kind = event.get("event_type")
            if kind in ("interaction.disconnect", "interaction.cancel"):
                return
            if kind == "input":
                await session.interaction.emit({"event_type": "output.audio.start", "stream_id": "a1"})
                await session.interaction.emit(
                    {
                        "event_type": "output.audio.append",
                        "stream_id": "a1",
                        "mime_type": "audio/pcm;rate=24000",
                        "data": base64.b64encode(b"\x09\x00" * 480).decode("ascii"),
                    }
                )

    server = await make_server(behavior=behavior)
    speaker = FakeSpeaker()
    stdin = BlockingStdin()
    console = RecordingConsole()
    status = RecordingConsole()
    switch = KillSwitch()

    def voice_factory(client, on_state):
        return VoiceController(client, FakeMic(), speaker, on_state=on_state)

    session = AgentSession(
        server.settings(),
        console=console,
        status_stream=status,
        stdin=stdin,
        interactive=False,
        screen_source_factory=None,
        voice_factory=voice_factory,
        kill_switch=switch,
    )
    task = asyncio.create_task(session.run())
    try:
        await asyncio.sleep(0.2)
        stdin.push("speak")
        await wait_until(lambda: bool(speaker.played), timeout=4.0, message="audio queued")
        stops_before = len(speaker.stop_times)

        switch.on_escape()  # First Esc: marks time only.
        assert switch.aborted is False
        first_tap = time.perf_counter()
        await asyncio.sleep(0.15)
        assert time.perf_counter() - first_tap < 0.6
        switch.on_escape()  # Second Esc inside 600 ms: abort.
        triggered_at = time.perf_counter()
        assert switch.aborted is True

        await wait_until(lambda: len(speaker.stop_times) > stops_before, timeout=0.5, message="playback flushed")
        flush_ms = (speaker.stop_times[-1] - triggered_at) * 1000.0
        assert flush_ms < 50.0, f"audio flush took {flush_ms:.2f} ms"
        exit_code = await asyncio.wait_for(task, timeout=3.0)
        assert exit_code == 0
        assert switch.latency_ms is not None and switch.latency_ms < 50.0
        assert session.kill_effective_ms is not None and session.kill_effective_ms < 50.0
        assert "kill switch: double-escape" in status.text
        assert "stopped by kill switch" in console.text

        interaction = next(iter(server.interactions.values()))
        await wait_until(
            lambda: any(event.get("event_type") == "interaction.disconnect" for _c, event in interaction.received),
            timeout=1.0,
            message="live session interrupted on kill switch",
        )
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


async def test_dock_stop_button_triggers_kill_switch(make_server) -> None:
    server = await make_server()
    hud_box: list[FakeHud] = []
    switch = KillSwitch()

    def hud_factory(**callbacks):
        hud = FakeHud(**callbacks)
        hud_box.append(hud)
        return hud

    session = AgentSession(
        server.settings(),
        console=RecordingConsole(),
        status_stream=RecordingConsole(),
        stdin=BlockingStdin(),
        interactive=False,
        screen_source_factory=None,
        hud_factory=hud_factory,
        kill_switch=switch,
    )
    task = asyncio.create_task(session.run())
    try:
        await wait_until(lambda: bool(hud_box), timeout=3.0, message="hud created")
        hud_box[0].on_stop()
        assert switch.aborted is True
        assert switch.reason == "stop-button"
        exit_code = await asyncio.wait_for(task, timeout=3.0)
        assert exit_code == 0
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
