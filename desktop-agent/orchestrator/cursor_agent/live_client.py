"""Gemini Live Interactions WebSocket client with reconnect and replay dedupe."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from .config import Settings
from .protocol import (
    READY_EVENT_TYPES,
    TERMINAL_EVENT_TYPES,
    ProtocolError,
    ServerEvent,
    build_audio_activity_event,
    build_audio_append_event,
    build_connect_event,
    build_create_interaction_payload,
    build_disconnect_event,
    build_function_result_event,
    build_text_input_event,
    build_video_append_event,
    encode_client_event,
    interaction_id_from_create_response,
    is_terminal_status_event,
    parse_server_event,
)

logger = logging.getLogger(__name__)

_FATAL_CLOSE_CODES = frozenset({1002, 1003, 1007, 1008, 1009})
_TRANSIENT_HTTP_CODES = frozenset({408, 425, 429})
_CLOSE_DRAIN_SECONDS = 0.5
_DISCONNECT_TIMEOUT_SECONDS = 1.0


class LiveClientError(RuntimeError):
    """Base error for the live client."""


class FatalLiveError(LiveClientError):
    """The session cannot continue (bad credentials, expired interaction, bad protocol)."""


class BackpressureError(LiveClientError):
    """The bounded outbox stayed full for longer than the send timeout."""


class SessionClosedError(LiveClientError):
    """The client is closing or closed."""


class TransientLiveError(LiveClientError):
    """A connection attempt failed in a way that is worth retrying."""


class SeenEventIds:
    """Bounded insertion-ordered set of server event ids already handled."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._ids: OrderedDict[str, None] = OrderedDict()

    def seen_before(self, event_id: str) -> bool:
        if event_id in self._ids:
            self._ids.move_to_end(event_id)
            return True
        self._ids[event_id] = None
        if len(self._ids) > self._limit:
            self._ids.popitem(last=False)
        return False

    def __len__(self) -> int:
        return len(self._ids)


def _close_code(exc: ConnectionClosed) -> int | None:
    """Prefer the peer's close code, then our own (for locally failed frames such as 1009)."""

    for frame in (getattr(exc, "rcvd", None), getattr(exc, "sent", None)):
        code = getattr(frame, "code", None)
        if isinstance(code, int):
            return code
    return None


def _http_error_detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        text = response.text.strip()
        return text[:300] if text else f"HTTP {response.status_code}"
    if isinstance(body, Mapping):
        error = body.get("error")
        if isinstance(error, Mapping) and isinstance(error.get("message"), str):
            return error["message"][:300]
        if isinstance(error, str):
            return error[:300]
    return f"HTTP {response.status_code}"


class GeminiLiveClient:
    """One live interaction, one active socket, one bounded outbox and inbound buffer."""

    def __init__(
        self,
        settings: Settings,
        *,
        system_instruction: str,
        tools: list[dict[str, Any]],
        on_status: Callable[[str], None] | None = None,
        audio_input: bool = False,
    ) -> None:
        self._settings = settings
        self._system_instruction = system_instruction
        self._tools = tools
        self._on_status = on_status
        self._audio_input = audio_input

        self._outbox: asyncio.Queue[str] = asyncio.Queue(maxsize=settings.outbox_maxsize)
        self._inbound: asyncio.Queue[ServerEvent] = asyncio.Queue(maxsize=settings.inbound_maxsize)
        self._seen_ids = SeenEventIds(settings.seen_event_limit)

        self._interaction_id: str | None = None
        self._ws: ClientConnection | None = None
        self._write_lock = asyncio.Lock()
        self._supervisor: asyncio.Task[None] | None = None
        self._sender: asyncio.Task[None] | None = None
        self._connected = asyncio.Event()
        self._closing = asyncio.Event()
        self._ended = asyncio.Event()
        self._closed = asyncio.Event()

        self._last_frame_enqueued: dict[str, float] = {}
        self._frames_dropped = 0
        self._audio_chunks_dropped = 0
        self._reconnects = 0
        self._fatal_error: FatalLiveError | None = None
        self._started = False

    @property
    def interaction_id(self) -> str | None:
        return self._interaction_id

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    @property
    def fatal_error(self) -> FatalLiveError | None:
        return self._fatal_error

    @property
    def frames_dropped(self) -> int:
        return self._frames_dropped

    @property
    def audio_chunks_dropped(self) -> int:
        return self._audio_chunks_dropped

    @property
    def reconnect_count(self) -> int:
        return self._reconnects

    @property
    def pending_outbox(self) -> int:
        return self._outbox.qsize()

    def _status(self, message: str) -> None:
        logger.info(message)
        if self._on_status is not None:
            try:
                self._on_status(message)
            except Exception:  # A status printer must never break the live session.
                logger.debug("status callback failed", exc_info=True)

    async def start(self) -> None:
        if self._started:
            raise LiveClientError("client already started")
        api_key = self._settings.require_api_key()
        self._started = True
        try:
            self._interaction_id = await self._create_interaction_with_retry(api_key)
        except BaseException:
            self._ended.set()
            self._closed.set()
            raise
        self._status(f"interaction ready ({self._interaction_id})")
        self._supervisor = asyncio.create_task(self._supervisor_loop(), name="live-client-supervisor")

    async def _create_interaction_with_retry(self, api_key: str) -> str:
        payload = build_create_interaction_payload(
            model=self._settings.model,
            thinking_level=self._settings.thinking_level,
            system_instruction=self._system_instruction,
            tools=self._tools,
            audio_input=self._audio_input,
        )
        failures = 0
        while not self._closing.is_set():
            try:
                return await self._create_interaction(api_key, payload)
            except TransientLiveError as exc:
                failures += 1
                delay = self._backoff_delay(failures)
                self._status(f"create failed ({exc}); retrying in {delay:.2f}s")
                await self._sleep_unless_closing(delay)
        raise SessionClosedError("client closed before the interaction was created")

    async def _create_interaction(self, api_key: str, payload: dict[str, Any]) -> str:
        timeout = httpx.Timeout(self._settings.connect_timeout)
        try:
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as http:
                response = await http.post(
                    self._settings.interactions_url,
                    headers={"x-goog-api-key": api_key},
                    json=payload,
                )
        except httpx.HTTPError as exc:
            raise TransientLiveError(f"create request failed ({type(exc).__name__})") from exc
        if response.status_code in _TRANSIENT_HTTP_CODES or response.status_code >= 500:
            raise TransientLiveError(f"create returned HTTP {response.status_code}")
        if response.status_code >= 400:
            raise FatalLiveError(f"create rejected: HTTP {response.status_code}: {_http_error_detail(response)}")
        try:
            body = response.json()
            return interaction_id_from_create_response(body)
        except (ValueError, ProtocolError) as exc:
            raise FatalLiveError(f"create returned an unexpected body: {exc}") from exc

    async def _open_socket(self, api_key: str) -> ClientConnection:
        try:
            return await connect(
                self._settings.live_ws_url,
                additional_headers={"x-goog-api-key": api_key},
                max_size=self._settings.max_inbound_bytes,
                open_timeout=self._settings.connect_timeout,
                ping_interval=self._settings.ping_interval,
                ping_timeout=self._settings.ping_timeout,
                close_timeout=2.0,
            )
        except InvalidStatus as exc:
            code = exc.response.status_code
            if code in _TRANSIENT_HTTP_CODES or code >= 500:
                raise TransientLiveError(f"WebSocket handshake returned HTTP {code}") from exc
            raise FatalLiveError(f"WebSocket handshake rejected with HTTP {code}") from exc
        except (OSError, TimeoutError, WebSocketException) as exc:
            raise TransientLiveError(f"WebSocket connect failed ({type(exc).__name__})") from exc

    def _backoff_delay(self, failures: int) -> float:
        ceiling = min(
            self._settings.reconnect_max_delay,
            self._settings.reconnect_base_delay * (2 ** max(0, failures - 1)),
        )
        return random.uniform(0.0, ceiling)

    async def _sleep_unless_closing(self, delay: float) -> None:
        if delay <= 0:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._closing.wait(), timeout=delay)

    async def _supervisor_loop(self) -> None:
        api_key = self._settings.require_api_key()
        failures = 0
        first_connection = True
        try:
            while not self._closing.is_set():
                ws: ClientConnection | None = None
                sender: asyncio.Task[None] | None = None
                ready = False
                terminal = False
                reconnect_requested = False
                failure_reason: str | None = None
                try:
                    ws = await self._open_socket(api_key)
                    if self._closing.is_set():
                        break
                    self._ws = ws
                    handshake_deadline = asyncio.get_running_loop().time() + self._settings.connect_timeout
                    async with self._write_lock:
                        await ws.send(encode_client_event(build_connect_event(self._interaction_id or "")))
                    while not self._closing.is_set():
                        if ready:
                            raw = await ws.recv()
                        else:
                            remaining = handshake_deadline - asyncio.get_running_loop().time()
                            if remaining <= 0:
                                raise TransientLiveError("timed out waiting for interaction.connected")
                            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                        event = parse_server_event(raw, max_bytes=self._settings.max_inbound_bytes)
                        action = await self._handle_event(event)
                        if action == "ready" and not ready:
                            ready = True
                            failures = 0
                            self._connected.set()
                            sender = asyncio.create_task(
                                self._sender_loop(ws), name="live-client-sender"
                            )
                            self._sender = sender
                            if first_connection:
                                first_connection = False
                                self._status("connected")
                            else:
                                self._reconnects += 1
                                self._status("reconnected and resumed")
                        elif action == "reconnect":
                            reconnect_requested = True
                            self._status("server requested reconnection")
                            break
                        elif action == "terminal":
                            terminal = True
                            break
                except FatalLiveError as exc:
                    self._fatal_error = exc
                    self._status(f"session failed: {exc}")
                    break
                except ProtocolError as exc:
                    self._fatal_error = FatalLiveError(f"protocol error: {exc}")
                    self._status(f"session failed: {self._fatal_error}")
                    break
                except TransientLiveError as exc:
                    failure_reason = str(exc)
                except ConnectionClosed as exc:
                    code = _close_code(exc)
                    if self._closing.is_set():
                        break
                    if code in _FATAL_CLOSE_CODES:
                        self._fatal_error = FatalLiveError(f"server closed the WebSocket with code {code}")
                        self._status(f"session failed: {self._fatal_error}")
                        break
                    failure_reason = f"connection closed ({code if code is not None else 'unknown'})"
                except TimeoutError:
                    failure_reason = "timed out waiting for interaction.connected"
                except OSError as exc:
                    failure_reason = f"socket error ({type(exc).__name__})"
                finally:
                    if not ready:
                        self._connected.clear()
                    if sender is not None:
                        sender.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await sender
                        self._sender = None
                    self._ws = None
                    if ws is not None:
                        with contextlib.suppress(Exception):
                            await ws.close()
                    self._connected.clear()

                if self._closing.is_set() or terminal or self._fatal_error is not None:
                    break
                if reconnect_requested:
                    failures = 0
                    delay = self._settings.reconnect_immediate_delay
                    self._status(f"reconnecting in {delay:.2f}s")
                else:
                    failures += 1
                    delay = self._backoff_delay(failures)
                    self._status(f"{failure_reason}; reconnecting in {delay:.2f}s (attempt {failures})")
                await self._sleep_unless_closing(delay)
        finally:
            self._connected.clear()
            self._ended.set()
            self._closed.set()

    async def _sender_loop(self, ws: ClientConnection) -> None:
        """Drain the outbox for one connection; a popped event is never replayed after a drop."""

        while True:
            text = await self._outbox.get()
            try:
                async with self._write_lock:
                    await ws.send(text)
            except ConnectionClosed:
                logger.debug("dropped queued event because the socket closed")
                return

    async def _handle_event(self, event: ServerEvent) -> str:
        if event.event_type in READY_EVENT_TYPES:
            if event.event_id is None or not self._seen_ids.seen_before(event.event_id):
                await self._emit(event)
            return "ready"
        if event.event_id is not None and self._seen_ids.seen_before(event.event_id):
            logger.debug("ignored replayed event id=%s", event.event_id)
            return "duplicate"
        if event.event_type == "interaction.requires_reconnection":
            return "reconnect"
        if event.event_type in TERMINAL_EVENT_TYPES or is_terminal_status_event(event):
            await self._emit(event)
            return "terminal"
        await self._emit(event)
        return "ok"

    async def _emit(self, event: ServerEvent) -> None:
        await self._inbound.put(event)

    async def send_text(self, text: str) -> None:
        event_text = encode_client_event(build_text_input_event(text, max_chars=self._settings.max_text_chars))
        await self._enqueue(event_text, label="text turn")

    async def send_audio_activity(self, *, start: bool) -> None:
        """Open or close a push-to-talk audio turn on the manual-VAD input stream."""

        event_text = encode_client_event(build_audio_activity_event(start))
        await self._enqueue(event_text, label="audio activity")

    async def send_audio_chunk(self, pcm: bytes) -> None:
        """Queue one 16 kHz PCM16 chunk; audio is dropped rather than queued past backpressure."""

        if self._closing.is_set() or self._ended.is_set():
            raise SessionClosedError("live session is closed")
        try:
            text = encode_client_event(build_audio_append_event(pcm))
        except ProtocolError as exc:
            logger.warning("audio chunk rejected: %s", exc)
            return
        try:
            self._outbox.put_nowait(text)
        except asyncio.QueueFull:
            self._audio_chunks_dropped += 1

    async def send_function_result(
        self,
        *,
        call_id: str,
        name: str,
        result: Any,
        is_error: bool,
    ) -> None:
        event_text = encode_client_event(
            build_function_result_event(call_id=call_id, name=name, result=result, is_error=is_error)
        )
        await self._enqueue(event_text, label="function result")

    async def _enqueue(self, text: str, *, label: str) -> None:
        if self._closing.is_set() or self._ended.is_set():
            raise SessionClosedError("live session is closed")
        try:
            await asyncio.wait_for(self._outbox.put(text), timeout=self._settings.send_timeout)
        except TimeoutError as exc:
            raise BackpressureError(
                f"outbox stayed full for {self._settings.send_timeout:.2f}s; {label} was not queued"
            ) from exc

    def offer_frame(self, jpeg: bytes, *, stream_id: str = "screen") -> bool:
        """Queue a JPEG frame unless the client is closed, rate-limited, or backpressured."""

        if self._closing.is_set() or self._ended.is_set():
            return False
        now = time.monotonic()
        last = self._last_frame_enqueued.get(stream_id)
        if last is not None and now - last < (1.0 / self._settings.max_stream_fps):
            return False
        try:
            text = encode_client_event(
                build_video_append_event(jpeg, stream_id=stream_id, max_frame_bytes=self._settings.max_frame_bytes)
            )
        except ProtocolError as exc:
            logger.warning("frame rejected: %s", exc)
            return False
        try:
            self._outbox.put_nowait(text)
        except asyncio.QueueFull:
            self._frames_dropped += 1
            return False
        self._last_frame_enqueued[stream_id] = now
        return True

    async def events(self) -> AsyncIterator[ServerEvent]:
        """Yield normalized server events in order until the session ends and the queue drains."""

        while True:
            try:
                event = await asyncio.wait_for(self._inbound.get(), timeout=0.1)
            except TimeoutError:
                if self._ended.is_set() and self._inbound.empty():
                    return
                continue
            yield event

    async def wait_closed(self) -> None:
        await self._ended.wait()

    async def close(self) -> None:
        if self._closed.is_set() and self._supervisor is None:
            self._closing.set()
            self._ended.set()
            return
        if self._closing.is_set():
            await self._closed.wait()
            return
        self._closing.set()
        await self._best_effort_disconnect()
        if self._supervisor is not None:
            self._supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._supervisor
        self._ended.set()
        self._closed.set()

    async def _best_effort_disconnect(self) -> None:
        ws = self._ws
        if ws is None or not self._connected.is_set():
            return
        try:
            text = encode_client_event(build_disconnect_event())
            async with asyncio.timeout(_DISCONNECT_TIMEOUT_SECONDS):
                async with self._write_lock:
                    await ws.send(text)
        except Exception:  # Shutdown is best-effort; the socket is closed next.
            logger.debug("disconnect event was not sent", exc_info=True)


async def drain_pending_frames(client: GeminiLiveClient, timeout: float = _CLOSE_DRAIN_SECONDS) -> None:
    """Let the sender catch up briefly before shutdown so a final function_result can leave."""

    if timeout <= 0:
        return
    deadline = asyncio.get_running_loop().time() + timeout
    while client.pending_outbox > 0 and not client.fatal_error and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)


def event_summary(event: ServerEvent) -> str:
    """A short, safe description for logs and status output."""

    return f"{event.event_type} id={event.event_id or '-'} size={len(json.dumps(dict(event.data)))}"
