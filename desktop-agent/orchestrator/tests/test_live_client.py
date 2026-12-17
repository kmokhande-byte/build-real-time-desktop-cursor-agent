from __future__ import annotations

import asyncio
import base64
import json
import time

import pytest
from websockets.exceptions import ConnectionClosed

from cursor_agent.config import Settings
from cursor_agent.live_client import (
    BackpressureError,
    FatalLiveError,
    GeminiLiveClient,
    SessionClosedError,
)
from cursor_agent.protocol import ServerEventType
from cursor_agent.session import TextStepBuffer
from cursor_agent.tools import TOOL_DECLARATIONS

from helpers import EventCollector, wait_until
from mock_live_server import MockSession, echo_behavior


def _client(settings: Settings, statuses: list[str] | None = None) -> GeminiLiveClient:
    return GeminiLiveClient(
        settings,
        system_instruction="test system instruction",
        tools=TOOL_DECLARATIONS,
        on_status=statuses.append if statuses is not None else None,
    )


def _is_text_delta(text: str):
    return lambda event: (
        event.event_type == ServerEventType.STEP_DELTA.value
        and event.data.get("delta", {}).get("text") == text
    )


def _text_from_events(events) -> list[str]:
    buffer = TextStepBuffer()
    texts: list[str] = []
    for event in events:
        text = buffer.apply(event)
        if text is not None:
            texts.append(text)
    return texts


async def test_create_stream_text_and_video_over_one_websocket(make_server) -> None:
    server = await make_server()
    statuses: list[str] = []
    client = _client(server.settings(), statuses)
    collector: EventCollector | None = None
    try:
        await client.start()
        await wait_until(
            lambda: len(server.connect_events) == 1,
            timeout=1.0,
            message="interaction.connect at the server",
        )
        interaction = server.interactions[client.interaction_id]
        payload = server.create_requests[0]
        assert payload["model"] == "gemini-live-1"
        assert payload["store"] is False
        assert payload["system_instruction"] == "test system instruction"
        assert payload["generation_config"] == {"thinking_level": "low"}
        assert payload["tools"] == TOOL_DECLARATIONS
        assert "input" not in payload
        assert server.connect_events == [{"event_type": "interaction.connect", "id": interaction.id}]
        assert any("connected" in status for status in statuses)

        collector = EventCollector(client)
        frame = b"\xff\xd8\xff\xe0frame-one\xff\xd9"
        assert client.offer_frame(frame) is True

        started = time.monotonic()
        await client.send_text("hello screen")
        await collector.wait_for(lambda event: event.event_type == ServerEventType.STEP_STOP.value, timeout=1.0)
        latency = time.monotonic() - started
        assert latency < 1.0

        await wait_until(
            lambda: len(interaction.video_frames) >= 1 and len(interaction.inputs) >= 1,
            timeout=1.0,
            message="server to receive the frame and text",
        )
        video = interaction.video_frames[0]
        assert video["mime_type"] == "image/jpeg"
        assert video["stream_id"] == "screen"
        assert base64.b64decode(video["data"]) == frame
        assert interaction.inputs[0]["content"] == [{"type": "text", "text": "hello screen"}]
        assert _text_from_events(collector.events) == ["echo: hello screen"]
        assert client.fatal_error is None
        assert client.reconnect_count == 0
    finally:
        if collector is not None:
            await collector.stop()
        await client.close()

    await wait_until(
        lambda: any(event.get("event_type") == "interaction.disconnect" for _conn, event in interaction.received),
        timeout=1.0,
        message="disconnect event",
    )


async def test_requires_reconnection_reuses_the_interaction_and_resumes(make_server) -> None:
    async def behavior(session: MockSession) -> None:
        if session.connection_number == 1:
            await session.ws.send(
                json.dumps({"event_type": "interaction.requires_reconnection", "reason": "test rotation"})
            )
            return
        await echo_behavior(session)

    server = await make_server(behavior=behavior)
    statuses: list[str] = []
    client = _client(server.settings(), statuses)
    collector: EventCollector | None = None
    try:
        await client.start()
        collector = EventCollector(client)
        await wait_until(
            lambda: client.reconnect_count == 1 and client.connected,
            timeout=2.0,
            message="client to reconnect after requires_reconnection",
        )
        interaction = server.interactions[client.interaction_id]
        assert interaction.connect_count == 2
        assert len(server.create_requests) == 1
        assert server.connect_events == [
            {"event_type": "interaction.connect", "id": interaction.id},
            {"event_type": "interaction.connect", "id": interaction.id},
        ]
        assert any("server requested reconnection" in status for status in statuses)
        assert any("reconnected and resumed" in status for status in statuses)

        await client.send_text("after reconnect")
        await collector.wait_for(_is_text_delta("echo: after reconnect"), timeout=1.0)
        assert _text_from_events(collector.events) == ["echo: after reconnect"]
        assert client.fatal_error is None
    finally:
        if collector is not None:
            await collector.stop()
        await client.close()


async def test_reconnect_replays_missed_events_and_dedupes_by_event_id(make_server) -> None:
    drop_now = asyncio.Event()
    reconnect_gate = asyncio.Event()

    async def behavior(session: MockSession) -> None:
        interaction = session.interaction
        if session.connection_number == 1:
            await interaction.emit({"event_type": "step.start", "index": 0, "step": {"type": "model_output"}})
            await interaction.emit({"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": "first "}})
            await drop_now.wait()
            # The reconnect must wait at the gate so these two events are truly missed.
            server.connect_gate = reconnect_gate
            interaction.active_session = None
            await interaction.emit({"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": "second "}})
            await interaction.emit({"event_type": "step.stop", "index": 0})
            await session.ws.close(code=1011, reason="simulated drop")
            return
        await echo_behavior(session)

    server = await make_server(behavior=behavior)
    client = _client(server.settings())
    collector: EventCollector | None = None
    try:
        await client.start()
        collector = EventCollector(client)
        await collector.wait_for(_is_text_delta("first "), timeout=1.0)
        interaction = server.interactions[client.interaction_id]
        drop_now.set()

        await wait_until(lambda: len(interaction.events) == 4, timeout=1.0, message="missed events recorded")
        await wait_until(
            lambda: len(server.connect_events) == 2,
            timeout=1.0,
            message="reconnect attempt waiting at the gate",
        )
        assert client.reconnect_count == 0
        assert client.connected is False

        reconnected_at = time.monotonic()
        reconnect_gate.set()
        await wait_until(lambda: client.reconnect_count == 1, timeout=1.0, message="resume after gate opens")
        resume_latency = time.monotonic() - reconnected_at
        await collector.wait_for(
            lambda event: event.event_type == ServerEventType.STEP_STOP.value and event.data.get("index") == 0,
            timeout=1.0,
        )

        assert resume_latency < 1.0
        assert _text_from_events(collector.events) == ["first second "]
        replayed_ids = [event.event_id for event in collector.events if event.event_id is not None]
        assert replayed_ids == ["int_1:e1", "int_1:e2", "int_1:e3", "int_1:e4"]
        assert len(replayed_ids) == len(set(replayed_ids))
        assert interaction.connect_count == 2
        assert len(server.create_requests) == 1
        assert client.fatal_error is None
    finally:
        reconnect_gate.set()
        drop_now.set()
        if collector is not None:
            await collector.stop()
        await client.close()


async def test_completed_interaction_ends_the_event_stream_without_reconnecting(make_server) -> None:
    async def behavior(session: MockSession) -> None:
        await session.ws.send(
            json.dumps(
                {
                    "event_type": "interaction.completed",
                    "interaction_id": session.interaction.id,
                    "status": "completed",
                }
            )
        )

    server = await make_server(behavior=behavior)
    client = _client(server.settings())
    collector: EventCollector | None = None
    try:
        await client.start()
        collector = EventCollector(client)
        await collector.wait_closed(timeout=1.0)
        forwarded = [event.event_type for event in collector.events if event.event_type != "interaction.connected"]
        assert forwarded == ["interaction.completed"]
        assert client.fatal_error is None
        interaction = server.interactions[client.interaction_id]
        assert interaction.connect_count == 1
        assert len(server.connect_events) == 1
    finally:
        if collector is not None:
            await collector.stop()
        await client.close()


async def test_create_auth_failure_is_fatal_and_not_retried(make_server) -> None:
    server = await make_server(expected_api_key="the-right-key")
    statuses: list[str] = []
    client = _client(server.settings(api_key="the-wrong-key"), statuses)
    with pytest.raises(FatalLiveError, match="create rejected: HTTP 401"):
        await client.start()
    assert server.create_requests == []
    assert server.connect_events == []
    assert client.fatal_error is None
    await client.close()


async def test_transient_create_failures_retry_with_backoff_then_succeed(make_server) -> None:
    server = await make_server()
    server.create_failures_remaining = 2
    statuses: list[str] = []
    client = _client(server.settings(reconnect_base_delay=0.01, reconnect_max_delay=0.02), statuses)
    try:
        await client.start()
        assert len(server.create_requests) == 3
        assert client.interaction_id in server.interactions
        assert sum("create failed" in status for status in statuses) == 2
    finally:
        await client.close()


async def test_outbox_is_bounded_frames_are_rate_limited_and_text_waits_then_raises() -> None:
    settings = Settings(api_key="k", outbox_maxsize=2, send_timeout=0.05, max_frame_bytes=1024)
    client = GeminiLiveClient(settings, system_instruction="test", tools=[])
    frame = b"\xff\xd8" + b"a" * 100
    try:
        assert client.offer_frame(frame, stream_id="screen") is True
        assert client.offer_frame(frame, stream_id="screen") is False  # under 1 FPS for this stream
        assert client.frames_dropped == 0
        assert client.pending_outbox == 1

        assert client.offer_frame(frame, stream_id="second") is True
        assert client.offer_frame(frame, stream_id="third") is False  # outbox is full: newest frame dropped
        assert client.frames_dropped == 1
        assert client.pending_outbox == 2

        assert client.offer_frame(b"x" * 1025, stream_id="oversize") is False
        assert client.frames_dropped == 1

        started = time.monotonic()
        with pytest.raises(BackpressureError, match="outbox stayed full"):
            await client.send_text("one")
        assert time.monotonic() - started >= 0.04
        assert client.pending_outbox == 2
    finally:
        await client.close()

    assert client.offer_frame(frame, stream_id="after-close") is False
    with pytest.raises(SessionClosedError):
        await client.send_text("closed")


async def test_oversized_server_message_is_fatal(make_server) -> None:
    async def behavior(session: MockSession) -> None:
        await session.ws.send(json.dumps({"event_type": "step.delta", "text": "x" * 5000}))

    server = await make_server(behavior=behavior)
    client = _client(server.settings(max_inbound_bytes=1024))
    collector: EventCollector | None = None
    try:
        await client.start()
        collector = EventCollector(client)
        await collector.wait_closed(timeout=2.0)
        assert client.fatal_error is not None
        assert "1009" in str(client.fatal_error)
        assert next(iter(server.interactions.values())).connect_count == 1
    finally:
        if collector is not None:
            await collector.stop()
        await client.close()


async def test_malformed_server_json_is_fatal(make_server) -> None:
    async def behavior(session: MockSession) -> None:
        await session.ws.send("this is not json")

    server = await make_server(behavior=behavior)
    client = _client(server.settings())
    collector: EventCollector | None = None
    try:
        await client.start()
        collector = EventCollector(client)
        await collector.wait_closed(timeout=2.0)
        assert client.fatal_error is not None
        assert "protocol error" in str(client.fatal_error)
        assert next(iter(server.interactions.values())).connect_count == 1
    finally:
        if collector is not None:
            await collector.stop()
        await client.close()


async def test_two_clients_receive_within_a_second_and_server_survives_a_vanished_client(make_server) -> None:
    server = await make_server()
    settings = server.settings(outbox_maxsize=16)
    client_a = _client(settings)
    client_b = _client(settings)
    collector_a: EventCollector | None = None
    collector_b: EventCollector | None = None
    try:
        await asyncio.gather(client_a.start(), client_b.start())
        assert client_a.interaction_id is not None and client_b.interaction_id is not None
        assert client_a.interaction_id != client_b.interaction_id
        collector_a = EventCollector(client_a)
        collector_b = EventCollector(client_b)

        started = time.monotonic()
        await asyncio.gather(client_a.send_text("alpha"), client_b.send_text("beta"))
        await asyncio.gather(
            collector_a.wait_for(_is_text_delta("echo: alpha"), timeout=1.0),
            collector_b.wait_for(_is_text_delta("echo: beta"), timeout=1.0),
        )
        assert time.monotonic() - started < 1.0
        assert "echo: beta" not in [event.data.get("delta", {}).get("text") for event in collector_a.events]
        assert "echo: alpha" not in [event.data.get("delta", {}).get("text") for event in collector_b.events]

        interaction_a = server.interactions[client_a.interaction_id]
        interaction_b = server.interactions[client_b.interaction_id]
        session_a = interaction_a.active_session
        assert session_a is not None
        session_a.ws.transport.abort()  # vanish without a close frame or disconnect event
        await client_a.close()
        await wait_until(
            lambda: interaction_a.active_session is None,
            timeout=1.0,
            message="server to notice the vanished client",
        )

        restored_at = time.monotonic()
        await client_b.send_text("beta again")
        await collector_b.wait_for(_is_text_delta("echo: beta again"), timeout=1.0)
        assert time.monotonic() - restored_at < 1.0
        assert interaction_b.active_session is not None
        assert client_b.connected is True
        assert client_b.fatal_error is None
        assert _text_from_events(collector_b.events) == ["echo: beta", "echo: beta again"]
    finally:
        if collector_a is not None:
            await collector_a.stop()
        if collector_b is not None:
            await collector_b.stop()
        await client_a.close()
        await client_b.close()
