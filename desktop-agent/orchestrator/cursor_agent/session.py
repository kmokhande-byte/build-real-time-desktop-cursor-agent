"""Live agent session: input pump, event routing, tool dispatch, and shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, TextIO

from .actions import ActionBackend
from .approval_gate import SensitiveActionGate
from .audio import AudioUnavailableError
from .capture import FrameGate, MssScreenSource, ScreenSource, ScreenStreamer
from .config import ConfigurationError, Settings
from .input_control import ClickOutcome, InputBackend, InputController
from .kill_switch import KillSwitch
from .live_client import (
    BackpressureError,
    FatalLiveError,
    GeminiLiveClient,
    SessionClosedError,
    drain_pending_frames,
)
from .playbooks import Playbook, PlaybookStore
from .privacy import PrivacyBlocklist, PrivacyMatch
from .protocol import (
    ProtocolError,
    ServerEvent,
    ServerEventType,
    TERMINAL_STATUSES,
    status_from_event,
)
from .tools import FunctionCall, ToolExecutor, ToolResult, parse_function_call

logger = logging.getLogger(__name__)

_AUDIO_OUTPUT_EVENTS: frozenset[str] = frozenset(
    {
        ServerEventType.OUTPUT_AUDIO_START.value,
        ServerEventType.OUTPUT_AUDIO_APPEND.value,
        ServerEventType.OUTPUT_AUDIO_STOP.value,
        ServerEventType.OUTPUT_INTERRUPTED.value,
    }
)

SYSTEM_INSTRUCTION = """You are a desktop cursor agent controlling the user's computer through tools.

You receive JPEG frames of the monitor the user is working on (slow while idle, faster for a second after
clicks or window changes), text messages, and push-to-talk voice turns. Use move_and_click to click something
on screen. Coordinates are normalized 0-1000 relative to the monitor frame you last saw: (0, 0) is the
top-left edge and (1000, 1000) is the bottom-right edge. Aim for the center of the target, and use clicks=2
only for a deliberate double-click. Call move_and_click only when the user asks you to click, open, select,
or press something on screen; answer other requests in text without clicking. Use press_hotkey for keyboard
shortcuts, clipboard_paste for long or unicode text, and focus_or_launch to switch to or start an app. For a
short sequence of steps, use execute_batch with expected_window set to the app you are working in: the batch
stops immediately if the kill switch fires or another window takes focus. Use annotate_screen to put a
temporary highlight ring or arrow with a short label on a point you are explaining.

After a tool call, rely on its result. Never say something was clicked unless the result says it was. If the
result is an error, only retry when the changed arguments clearly fix the problem; otherwise explain briefly.
Keep replies short and concrete. The user sees your text replies and a one-line report of each click."""

_STEP_EVENTS = frozenset(
    {
        ServerEventType.STEP_START.value,
        ServerEventType.STEP_DELTA.value,
        ServerEventType.STEP_STOP.value,
    }
)


def _step_index(event: ServerEvent) -> int | None:
    index = event.data.get("index", 0)
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        return None
    return index


class TextStepBuffer:
    """Collect step.delta text by step index and release it on step.stop."""

    def __init__(self) -> None:
        self._steps: dict[int, list[str]] = {}

    def apply(self, event: ServerEvent) -> str | None:
        if event.event_type not in _STEP_EVENTS:
            return None
        index = _step_index(event)
        if index is None:
            return None
        if event.event_type == ServerEventType.STEP_START.value:
            self._steps[index] = []
            return None
        if event.event_type == ServerEventType.STEP_DELTA.value:
            delta = event.data.get("delta")
            if not isinstance(delta, Mapping) or delta.get("type") != "text":
                return None
            text = delta.get("text")
            if not isinstance(text, str):
                return None
            self._steps.setdefault(index, []).append(text)
            return None
        text = "".join(self._steps.pop(index, []))
        return text if text.strip() else None

    def clear(self) -> None:
        self._steps.clear()


class AgentSession:
    """Owns one CLI run: screen setup, live client, text input, and event handling."""

    def __init__(
        self,
        settings: Settings,
        *,
        console: TextIO | None = None,
        status_stream: TextIO | None = None,
        stdin: TextIO | None = None,
        interactive: bool = False,
        screen_source_factory: Callable[[], ScreenSource] | None = MssScreenSource,
        input_backend: InputBackend | None = None,
        hud_factory: Callable[..., Any] | None = None,
        voice_factory: Callable[[GeminiLiveClient, Callable[[str], None]], Any] | None = None,
        hotkeys_factory: Callable[..., Any] | None = None,
        window_tracker_factory: Callable[[Callable[[str], None]], Any] | None = None,
        kill_switch: KillSwitch | None = None,
        hud: Any | None = None,
        action_backend: ActionBackend | None = None,
        approval_responder: Callable[[str], Any] | None = None,
        playbook_store: PlaybookStore | None = None,
    ) -> None:
        self._settings = settings
        self._console = console or sys.stdout
        self._status_stream = status_stream or sys.stderr
        self._stdin = stdin or sys.stdin
        self._interactive = interactive
        self._screen_source_factory = screen_source_factory
        self._input_backend = input_backend
        self._hud_factory = hud_factory
        self._voice_factory = voice_factory
        self._hotkeys_factory = hotkeys_factory
        self._window_tracker_factory = window_tracker_factory
        self._action_backend = action_backend
        self._approval_responder = approval_responder
        self._playbook_store = playbook_store
        self._approval_gate: SensitiveActionGate | None = None
        self._privacy = PrivacyBlocklist(extra_patterns=tuple(settings.privacy_blocklist))
        self._last_playbook_process: str | None = None
        self._last_playbooks: tuple[Playbook, ...] = ()
        self._kill_switch = kill_switch or KillSwitch(
            double_tap_seconds=settings.esc_double_tap_seconds,
            move_pixels=settings.kill_move_pixels,
        )

        self._streamer: ScreenStreamer | None = None
        self._gate: FrameGate | None = None
        self._controller: InputController | None = None
        self._client: GeminiLiveClient | None = None
        self._tools: ToolExecutor | None = None
        self._hud: Any = hud
        self._voice: Any = None
        self._hotkeys: Any = None
        self._window_tracker: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ui_text_queue: asyncio.Queue[str] | None = None
        self._abort_event: asyncio.Event | None = None
        self._kill_reason: str | None = None
        self.kill_effective_ms: float | None = None
        self._step_buffer = TextStepBuffer()

    # ---- Phase 4: foreground snapshot, approval gate, privacy, playbooks ----

    def _window_fields(self) -> tuple[str | None, str | None]:
        tracker = self._window_tracker
        raw = getattr(tracker, "current", None) if tracker is not None else None
        if not raw:
            return None, None
        # xprop output: _NET_WM_NAME = "Title", WM_CLASS = "instance", "Class"
        title: str | None = raw
        app: str | None = None
        if "WM_CLASS" in raw:
            head, _, tail = raw.partition("WM_CLASS")
            title = head.strip() or None
            quoted = re.findall(r'"([^"]+)"', tail)
            if quoted:
                # WM_CLASS lists (instance, class); the class name is the stable key
                app = quoted[-1]
        return title, app

    def _foreground_snapshot(self) -> Any:
        title, app = self._window_fields()

        class _Snapshot:
            pass

        snapshot = _Snapshot()
        snapshot.title = title
        snapshot.app = app
        return snapshot

    def _privacy_match(self) -> PrivacyMatch | None:
        title, app = self._window_fields()
        return self._privacy.match(title, app)

    def _on_window_change(self, title: str) -> None:
        gate = self._gate
        if gate is not None:
            gate.note_window_change(time.time())
        title_name, app = self._window_fields()
        match = self._privacy.match(title_name, app)
        if match is not None:
            self._status(f"video paused by privacy blocklist: {match}")
        self._maybe_inject_playbooks(title_name, app)

    def _maybe_inject_playbooks(self, title: str | None, app: str | None) -> None:
        store = self._playbook_store
        if store is None or not self._settings.playbook_enabled:
            return
        process = (app or "").split(",")[0].strip() or (title or "").split(" — ")[0].strip()
        if not process or process == self._last_playbook_process:
            return
        self._last_playbook_process = process
        try:
            self._last_playbooks = store.for_process(process, limit=self._settings.playbook_limit)
        except Exception:
            logger.debug("playbook lookup failed", exc_info=True)
            self._last_playbooks = ()
            return
        if self._last_playbooks:
            lines = "; ".join(book.to_context() for book in self._last_playbooks)
            self._status(f"playbooks for {process}: {lines}")

    def _approval_summary(self, summary: str) -> str:
        return summary

    def _write(self, text: str) -> None:
        print(text, file=self._console, flush=True)

    def _write_prompt(self) -> None:
        self._console.write("you> ")
        self._console.flush()

    def _status(self, message: str) -> None:
        print(f"[agent] {message}", file=self._status_stream, flush=True)
        hud = self._hud
        if hud is not None:
            with contextlib.suppress(Exception):
                hud.set_status(message)

    def _on_frame(self, frame: Any) -> bool:
        client = self._client
        if client is None:
            return False
        return client.offer_frame(frame.jpeg)

    def _schedule(self, coroutine: Any) -> None:
        loop = self._loop
        if loop is None:
            coroutine.close()
            return
        try:
            asyncio.run_coroutine_threadsafe(coroutine, loop)
        except RuntimeError:
            coroutine.close()

    def _on_hud_text(self, text: str) -> None:
        loop, queue = self._loop, self._ui_text_queue
        if loop is None or queue is None:
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(queue.put_nowait, text)

    def _on_ptt_request(self, pressed: bool) -> None:
        self._schedule(self._set_ptt(pressed))

    def _on_stop_request(self) -> None:
        self._kill_switch.trigger("stop-button")

    def _on_voice_state(self, state: str) -> None:
        hud = self._hud
        if hud is not None:
            with contextlib.suppress(Exception):
                hud.set_listening(state == "listening")
                hud.set_speaking(state == "speaking")

    def _on_click(self, outcome: ClickOutcome) -> None:
        gate = self._gate
        if gate is not None:
            gate.trigger_burst()
        hud = self._hud
        if hud is not None:
            with contextlib.suppress(Exception):
                hud.click(outcome.pixel_x, outcome.pixel_y, outcome.request.button)

    def _on_window_change(self, title: str) -> None:
        gate = self._gate
        if gate is not None:
            gate.trigger_burst()
        title_name, app = self._window_fields()
        match = self._privacy.match(title_name, app)
        if match is not None:
            self._status(f"video paused by privacy blocklist: {match}")
        self._maybe_inject_playbooks(title_name, app)

    def _on_kill_trigger(self, reason: str) -> None:
        loop = self._loop
        if loop is None:
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(self._on_kill_in_loop, reason)

    def _on_kill_in_loop(self, reason: str) -> None:
        if self._abort_event is None or self._abort_event.is_set():
            return
        triggered_at = self._kill_switch.triggered_at
        if triggered_at is not None:
            self.kill_effective_ms = (time.monotonic() - triggered_at) * 1000.0
        self._kill_reason = reason
        voice = self._voice
        if voice is not None:
            with contextlib.suppress(Exception):
                voice.interrupt_playback("kill switch")
        hud = self._hud
        if hud is not None:
            with contextlib.suppress(Exception):
                hud.clear_annotations()
        latency = f" ({self.kill_effective_ms:.1f} ms)" if self.kill_effective_ms is not None else ""
        self._status(f"kill switch: {reason}{latency} — stopping")
        self._abort_event.set()

    async def _wait_abort(self) -> None:
        assert self._abort_event is not None
        await self._abort_event.wait()
        voice = self._voice
        if voice is not None:
            with contextlib.suppress(Exception):
                await voice.release_to_talk()

    async def _submit_text(self, text: str) -> bool:
        client = self._client
        if client is None:
            return False
        voice = self._voice
        if voice is not None:
            with contextlib.suppress(Exception):
                voice.interrupt_playback("text input")
        try:
            await client.send_text(text)
        except (ProtocolError, BackpressureError) as exc:
            self._write(f"[input] {exc}")
        except SessionClosedError:
            return False
        return True

    async def _set_ptt(self, pressed: bool) -> None:
        voice = self._voice
        if voice is None:
            return
        try:
            if pressed:
                await voice.press_to_talk()
            else:
                await voice.release_to_talk()
        except AudioUnavailableError as exc:
            self._status(f"microphone unavailable ({exc})")
            self._on_voice_state("idle")
        except SessionClosedError:
            return
        except Exception as exc:
            self._status(f"voice error ({type(exc).__name__}: {exc})")
            self._on_voice_state("idle")

    async def _pump_ui_text(self) -> None:
        queue = self._ui_text_queue
        if queue is None:
            return
        while True:
            text = (await queue.get()).strip()
            if not text:
                continue
            if text in ("/quit", "/exit"):
                return
            await self._submit_text(text)

    def attach_hud(self, hud: Any) -> None:
        """Attach a HUD built on the main thread before the session starts."""

        self._hud = hud

    def submit_hud_text(self, text: str) -> None:
        self._on_hud_text(text)

    def set_push_to_talk(self, pressed: bool) -> None:
        self._on_ptt_request(pressed)

    def request_stop(self) -> None:
        self._on_stop_request()

    def _open_hud(self) -> None:
        if self._hud is not None:
            self._status("HUD ready: click-through overlay + dock")
            return
        factory = self._hud_factory
        if factory is None:
            return
        try:
            hud = factory(
                on_text=self._on_hud_text,
                on_ptt=self._on_ptt_request,
                on_stop=self._on_stop_request,
            )
            hud.start()
        except Exception as exc:
            self._status(f"HUD disabled ({type(exc).__name__}: {exc})")
            return
        self._hud = hud
        self._status("HUD ready: click-through overlay + dock")

    async def _open_voice(self, client: GeminiLiveClient) -> None:
        factory = self._voice_factory
        if factory is None:
            return
        try:
            voice = factory(client, self._on_voice_state)
            if inspect.isawaitable(voice):
                voice = await voice
            self._voice = voice
        except Exception as exc:
            self._status(f"voice disabled ({type(exc).__name__}: {exc})")
            return
        self._status(f"voice ready: hold {self._settings.push_to_talk} to talk (mic muted by default)")

    def _start_hotkeys(self) -> None:
        factory = self._hotkeys_factory
        if factory is None:
            return
        try:
            listener = factory(
                self._kill_switch,
                self._on_ptt_request,
            )
            listener.start()
        except Exception as exc:
            self._status(f"global hotkeys disabled ({type(exc).__name__}: {exc})")
            return
        self._hotkeys = listener

    def _start_window_tracking(self) -> None:
        factory = self._window_tracker_factory
        if factory is None or self._gate is None:
            return
        try:
            tracker = factory(self._on_window_change)
            tracker.start()
        except Exception as exc:
            self._status(f"window tracking disabled ({type(exc).__name__}: {exc})")
            return
        self._window_tracker = tracker

    def _build_approval_gate(self) -> SensitiveActionGate | None:
        if not self._settings.approval_enabled:
            return None
        gate = SensitiveActionGate(
            self._approval_responder,
            timeout=self._settings.approval_timeout,
        )
        self._approval_gate = gate
        return gate

    async def _open_screen(self) -> None:
        factory = self._screen_source_factory
        if factory is None:
            return
        gate: FrameGate | None = None
        if self._settings.adaptive_gating:
            gate = FrameGate(
                idle_fps=self._settings.idle_fps,
                burst_fps=self._settings.burst_fps,
                burst_seconds=self._settings.burst_seconds,
            )
        self._gate = gate
        streamer = ScreenStreamer(
            factory(),
            on_frame=self._on_frame,
            fps=self._settings.max_stream_fps if gate is not None else self._settings.fps,
            quality=self._settings.jpeg_quality,
            max_width=self._settings.max_width,
            max_height=self._settings.max_height,
            on_status=self._status,
            gate=gate,
            privacy_check=self._privacy_match,
        )
        try:
            await streamer.open()
        except Exception as exc:
            self._status(f"screen capture disabled ({type(exc).__name__}: {exc})")
            await streamer.stop()
            return
        controller = InputController(
            streamer.monitors,
            backend=self._input_backend,
            settle_seconds=self._settings.input_settle_seconds,
        )
        streamer.set_monitor_selector(lambda: controller.locate_monitor(fallback=streamer.current_monitor))
        self._streamer = streamer
        self._controller = controller
        rate_text = (
            f"idle {self._settings.idle_fps:g} FPS, burst {self._settings.burst_fps:g} FPS for "
            f"{self._settings.burst_seconds:g}s after click/window change"
            if gate is not None
            else f"{self._settings.fps:g} FPS"
        )
        self._status(
            f"screen ready: {len(streamer.monitors)} monitor(s), "
            f"{streamer.monitors[0].width}x{streamer.monitors[0].height}, target <= "
            f"{self._settings.max_width}x{self._settings.max_height}, {rate_text}"
        )

    def _screen_tool_available(self) -> bool:
        return self._streamer is not None and self._controller is not None

    async def _pump_input(self) -> None:
        client = self._client
        if client is None:
            return
        loop = asyncio.get_running_loop()
        lines: asyncio.Queue[str] = asyncio.Queue()

        def deliver(line: str) -> None:
            try:
                loop.call_soon_threadsafe(lines.put_nowait, line)
            except RuntimeError:
                pass

        def read_stdin() -> None:
            try:
                while True:
                    line = self._stdin.readline()
                    deliver(line)
                    if line == "":
                        return
            except Exception:
                deliver("")

        threading.Thread(target=read_stdin, name="stdin-reader", daemon=True).start()
        while True:
            if self._interactive:
                self._write_prompt()
            line = await lines.get()
            if line == "":
                return
            text = line.strip()
            if not text:
                continue
            if text in ("/quit", "/exit"):
                return
            if not await self._submit_text(text):
                return

    async def _handle_function_call(self, call: FunctionCall) -> None:
        client = self._client
        if client is None:
            return
        if self._tools is None:
            result = ToolResult(
                call_id=call.call_id,
                name=call.name,
                result={
                    "ok": False,
                    "error": {
                        "code": "tool_unavailable",
                        "message": "Screen control is disabled, so clicks cannot be performed in this session.",
                    },
                },
                is_error=True,
            )
        else:
            result = await self._tools.execute(call.call_id, call.name, call.arguments)
        if result.is_error:
            error = result.result.get("error")
            message = error.get("message", "tool failed") if isinstance(error, Mapping) else "tool failed"
            self._write(f"[tool] {result.name or 'tool'} failed: {message}")
        else:
            pixel = result.result.get("pixel", {})
            self._write(
                f"[tool] {result.name} -> pixel ({pixel.get('x')}, {pixel.get('y')}) "
                f"on monitor {result.result.get('monitor')}"
            )
        try:
            await client.send_function_result(
                call_id=result.call_id,
                name=result.name,
                result=result.result,
                is_error=result.is_error,
            )
        except (ProtocolError, BackpressureError) as exc:
            self._write(f"[tool] result not sent: {exc}")
        except SessionClosedError:
            logger.debug("session closed before the tool result was sent")

    def _handle_error_event(self, event: ServerEvent) -> None:
        error = event.data.get("error")
        if isinstance(error, Mapping):
            code = error.get("code", "error")
            message = error.get("message", "")
            self._write(f"[error] {code}: {message}")
        else:
            self._write("[error] server reported an error")

    async def _consume_events(self) -> None:
        client = self._client
        if client is None:
            return
        async for event in client.events():
            kind = event.event_type
            if kind == ServerEventType.OUTPUT_INTERRUPTED.value:
                self._step_buffer.clear()
            if kind in _AUDIO_OUTPUT_EVENTS:
                voice = self._voice
                if voice is not None:
                    try:
                        voice.handle_audio_event(event)
                    except ProtocolError as exc:
                        self._write(f"[audio] {exc}")
                    except Exception as exc:
                        logger.warning("audio output handling failed: %s", exc)
                continue
            if kind in _STEP_EVENTS:
                text = self._step_buffer.apply(event)
                if text is not None:
                    self._write(text.strip())
            elif kind == ServerEventType.FUNCTION_CALL.value:
                try:
                    call = parse_function_call(event)
                except ProtocolError as exc:
                    self._write(f"[tool] invalid function_call: {exc}")
                    continue
                await self._handle_function_call(call)
            elif kind == ServerEventType.ERROR.value:
                self._handle_error_event(event)
            elif kind == ServerEventType.STATUS_UPDATE.value:
                status = status_from_event(event)
                if status in TERMINAL_STATUSES:
                    self._status(f"session {status}")
            elif kind == ServerEventType.COMPLETED.value:
                self._status("session completed")
            elif kind == ServerEventType.CANCELLED.value:
                self._status("session cancelled")
            else:
                logger.debug("ignored server event %s", kind)

    async def _cleanup(self) -> None:
        for name in ("_window_tracker", "_hotkeys"):
            resource = getattr(self, name)
            setattr(self, name, None)
            if resource is not None:
                with contextlib.suppress(Exception):
                    resource.stop()
        voice, self._voice = self._voice, None
        if voice is not None:
            with contextlib.suppress(Exception):
                await voice.close()
        hud, self._hud = self._hud, None
        if hud is not None:
            with contextlib.suppress(Exception):
                hud.stop()
        if self._streamer is not None:
            with contextlib.suppress(Exception):
                await self._streamer.stop()
        if self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.close()
        self._kill_switch.disarm()

    async def run(self) -> int:
        exit_code = 0
        tasks: list[asyncio.Task[None]] = []
        self._loop = asyncio.get_running_loop()
        self._ui_text_queue = asyncio.Queue()
        self._abort_event = asyncio.Event()
        self._kill_switch.add_listener(self._on_kill_trigger)
        try:
            await self._open_screen()
            self._open_hud()
            screen_ok = self._screen_tool_available()
            if screen_ok and self._controller is not None:
                streamer = self._streamer
                hud = self._hud
                self._tools = ToolExecutor(
                    self._controller,
                    monitor_provider=(lambda: streamer.current_monitor) if streamer is not None else None,
                    annotation_sink=(
                        (lambda x, y, shape, label: hud.annotate(x, y, shape, label))
                        if hud is not None
                        else None
                    ),
                    on_click=self._on_click,
                    before_action=self._kill_switch.arm,
                    after_action=self._kill_switch.disarm,
                    is_aborted=lambda: self._kill_switch.aborted,
                    action_backend=self._action_backend,
                    batch_settle_seconds=self._settings.input_settle_seconds,
                    approval_gate=self._build_approval_gate(),
                )
                tools = self._tools.declarations
            else:
                self._tools = None
                tools = []
            voice_requested = self._voice_factory is not None
            client = GeminiLiveClient(
                self._settings,
                system_instruction=SYSTEM_INSTRUCTION,
                tools=tools,
                on_status=self._status,
                audio_input=voice_requested,
            )
            self._client = client
            await self._open_voice(client)
            self._start_hotkeys()
            self._start_window_tracking()
            try:
                await client.start()
            except ConfigurationError as exc:
                self._status(str(exc))
                return 2
            except FatalLiveError as exc:
                self._status(f"live session failed: {exc}")
                return 1

            if self._streamer is not None:
                try:
                    await self._streamer.start()
                except Exception as exc:
                    self._status(
                        f"screen capture failed to start ({type(exc).__name__}: {exc}); continuing without clicks"
                    )
                    await self._streamer.stop()
                    self._streamer = None
                    self._tools = None

            input_task = asyncio.create_task(self._pump_input(), name="input-pump")
            events_task = asyncio.create_task(self._consume_events(), name="event-consumer")
            ui_task = asyncio.create_task(self._pump_ui_text(), name="ui-text-pump")
            abort_task = asyncio.create_task(self._wait_abort(), name="kill-wait")
            tasks = [input_task, events_task, ui_task, abort_task]
            done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if events_task in done:
                exc = events_task.exception()
                if exc is not None:
                    self._write(f"[agent] session loop failed ({type(exc).__name__}: {exc})")
                    exit_code = 1
            elif abort_task in done:
                self._write(f"[agent] stopped by kill switch ({self._kill_reason or 'abort'})")
                exit_code = 0
            else:
                finished = input_task if input_task in done else ui_task
                exc = finished.exception()
                if exc is not None:
                    self._write(f"[agent] input loop failed ({type(exc).__name__}: {exc})")
                    exit_code = 1
                await drain_pending_frames(client)
                await client.close()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(events_task, timeout=2.0)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            await self._cleanup()
            self._loop = None
            self._ui_text_queue = None
            self._abort_event = None
        client = self._client
        if client is not None and client.fatal_error is not None:
            self._write(f"[live] {client.fatal_error}")
            return 1
        return exit_code
