"""Local test server that speaks the Live Interactions REST + WebSocket protocol.

This is a test fixture only. It records what real clients send and replays recorded
server events on reconnect so the production client's resume logic can be exercised.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import threading
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from cursor_agent.config import Settings


@dataclass
class MockSession:
    server: MockLiveServer
    ws: ServerConnection
    interaction: MockInteraction
    connection_number: int
    received: list[dict[str, Any]] = field(default_factory=list)

    async def recv(self, timeout: float = 3.0) -> dict[str, Any]:
        raw = await asyncio.wait_for(self.ws.recv(), timeout=timeout)
        event = json.loads(raw)
        self.received.append(event)
        self.interaction.received.append((self.connection_number, event))
        return event

    async def send(self, event: Mapping[str, Any]) -> dict[str, Any]:
        return await self.interaction.emit(event)


@dataclass
class MockInteraction:
    id: str
    payload: dict[str, Any]
    events: list[dict[str, Any]] = field(default_factory=list)
    sessions: list[MockSession] = field(default_factory=list)
    received: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    active_session: MockSession | None = None
    _counter: itertools.count = field(default_factory=lambda: itertools.count(1))

    @property
    def connect_count(self) -> int:
        return len(self.sessions)

    def next_event_id(self) -> str:
        return f"{self.id}:e{next(self._counter)}"

    async def emit(self, event: Mapping[str, Any], *, record: bool = True) -> dict[str, Any]:
        payload = dict(event)
        if record:
            if not payload.get("event_id"):
                payload["event_id"] = self.next_event_id()
            self.events.append(payload)
        session = self.active_session
        if session is not None and payload.get("event_type") != "interaction.requires_reconnection":
            with contextlib.suppress(ConnectionClosed):
                await session.ws.send(json.dumps(payload))
        return payload

    def _received_of(self, event_type: str) -> list[dict[str, Any]]:
        return [event for _conn, event in self.received if event.get("event_type") == event_type]

    @property
    def inputs(self) -> list[dict[str, Any]]:
        return self._received_of("input")

    @property
    def video_frames(self) -> list[dict[str, Any]]:
        return self._received_of("input.video.append")

    @property
    def function_results(self) -> list[dict[str, Any]]:
        return self._received_of("function_result")

    @property
    def audio_chunks(self) -> list[dict[str, Any]]:
        return self._received_of("input.audio.append")

    @property
    def audio_activity(self) -> list[str]:
        return [
            event["event_type"]
            for _conn, event in self.received
            if event.get("event_type") in ("input.audio.activity_start", "input.audio.activity_end")
        ]

    @property
    def text_inputs(self) -> list[str]:
        texts: list[str] = []
        for event in self.inputs:
            for block in event.get("content", []):
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                    texts.append(block["text"])
        return texts


SessionBehavior = Callable[[MockSession], Awaitable[None]]


async def echo_behavior(session: MockSession) -> None:
    """Reply to each text turn with one model text step echoing the text."""

    interaction = session.interaction
    while True:
        event = await session.recv()
        kind = event.get("event_type")
        if kind in ("interaction.disconnect", "interaction.cancel", "interaction.complete"):
            return
        if kind != "input":
            continue
        texts = [
            block["text"]
            for block in event.get("content", [])
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ]
        text = " ".join(texts)
        await interaction.emit({"event_type": "step.start", "index": 0, "step": {"type": "model_output"}})
        await interaction.emit(
            {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": f"echo: {text}"}}
        )
        await interaction.emit({"event_type": "step.stop", "index": 0})
        await interaction.emit({"event_type": "interaction.status_update", "status": "idle"})


class _HttpHandler(BaseHTTPRequestHandler):
    server_version = "MockLive/0.1"

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        app: MockLiveServer = self.server.app  # type: ignore[attr-defined]
        if self.path != "/v1beta/interactions":
            self._json(404, {"error": {"code": "not_found", "message": "unknown path"}})
            return
        if app.expected_api_key is not None and self.headers.get("x-goog-api-key") != app.expected_api_key:
            self._json(401, {"error": {"code": "unauthenticated", "message": "bad or missing API key"}})
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            payload = json.loads(self.rfile.read(length))
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"error": {"code": "invalid_argument", "message": "body must be JSON"}})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": {"code": "invalid_argument", "message": "body must be an object"}})
            return
        status, body = app._handle_create(payload)
        self._json(status, body)

    def _json(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:
        return


class MockLiveServer:
    """HTTP create on one localhost port, WebSocket live stream on another."""

    def __init__(
        self,
        *,
        expected_api_key: str | None = "test-key",
        behavior: SessionBehavior | None = None,
        replay_on_connect: bool = True,
    ) -> None:
        self.expected_api_key = expected_api_key
        self.behavior = behavior
        self.replay_on_connect = replay_on_connect

        self.interactions: dict[str, MockInteraction] = {}
        self.create_requests: list[dict[str, Any]] = []
        self.connect_events: list[dict[str, Any]] = []
        self.create_failures_remaining = 0
        self.create_failure_status = 503
        self.connect_gate: asyncio.Event | None = None
        self.ws_connection_count = 0
        self.http_authorizations: list[str | None] = []

        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self._http_thread: threading.Thread | None = None
        self._ws_server: Any = None
        self.http_port = 0
        self.ws_port = 0

    @property
    def interactions_url(self) -> str:
        return f"http://127.0.0.1:{self.http_port}/v1beta/interactions"

    @property
    def live_ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.ws_port}/v1beta/interactions/live"

    def settings(self, **overrides: Any) -> Settings:
        values: dict[str, Any] = {
            "api_key": "test-key",
            "model": "gemini-live-1",
            "api_base": f"http://127.0.0.1:{self.http_port}/v1beta",
            "ws_url": self.live_ws_url,
            "connect_timeout": 2.0,
            "send_timeout": 0.2,
            "reconnect_base_delay": 0.01,
            "reconnect_max_delay": 0.02,
            "reconnect_immediate_delay": 0.0,
            "outbox_maxsize": 8,
            "inbound_maxsize": 16,
            "input_settle_seconds": 0.0,
            "ping_interval": 30.0,
            "ping_timeout": 30.0,
        }
        values.update(overrides)
        return Settings(**values)

    async def start(self) -> None:
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _HttpHandler)
        self._httpd.app = self  # type: ignore[attr-defined]
        self.http_port = int(self._httpd.server_address[1])
        self._http_thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._http_thread.start()

        self._ws_server = await serve(self._ws_handler, "127.0.0.1", 0, max_size=16_000_000)
        self.ws_port = int(self._ws_server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._ws_server is not None:
            self._ws_server.close()
            await self._ws_server.wait_closed()
            self._ws_server = None
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._http_thread is not None:
            self._http_thread.join(timeout=2.0)
            self._http_thread = None

    def _handle_create(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self._lock:
            self.create_requests.append(payload)
            if self.create_failures_remaining > 0:
                self.create_failures_remaining -= 1
                return self.create_failure_status, {
                    "error": {"code": "unavailable", "message": "simulated create failure"}
                }
            interaction_id = f"int_{next(self._ids)}"
            self.interactions[interaction_id] = MockInteraction(id=interaction_id, payload=payload)
            return 200, {"id": interaction_id, "object": "interaction"}

    async def _ws_handler(self, ws: ServerConnection) -> None:
        if self.expected_api_key is not None and ws.request.headers.get("x-goog-api-key") != self.expected_api_key:
            await ws.close(1008, "invalid api key")
            return
        try:
            event = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
        except (ConnectionClosed, TimeoutError, ValueError, json.JSONDecodeError):
            await ws.close(1002, "expected interaction.connect")
            return
        if event.get("event_type") != "interaction.connect" or not isinstance(event.get("id"), str):
            await ws.close(1002, "expected interaction.connect")
            return
        interaction = self.interactions.get(event["id"])
        if interaction is None:
            await ws.close(1008, "unknown interaction")
            return
        self.connect_events.append(dict(event))
        gate = self.connect_gate
        if gate is not None:
            gate_wait = asyncio.create_task(gate.wait())
            closed_wait = asyncio.create_task(ws.wait_closed())
            done, pending = await asyncio.wait({gate_wait, closed_wait}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(*pending, return_exceptions=True)
            if gate_wait not in done or closed_wait in done:
                return
        self.ws_connection_count += 1
        session = MockSession(
            server=self,
            ws=ws,
            interaction=interaction,
            connection_number=len(interaction.sessions) + 1,
        )
        interaction.sessions.append(session)
        interaction.active_session = session
        try:
            await ws.send(json.dumps({"event_type": "interaction.connected", "interaction_id": interaction.id}))
            if self.replay_on_connect:
                for payload in list(interaction.events):
                    await ws.send(json.dumps(payload))
            await (self.behavior or echo_behavior)(session)
        except ConnectionClosed:
            pass
        finally:
            if interaction.active_session is session:
                interaction.active_session = None
            with contextlib.suppress(Exception):
                await ws.close()
