from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import queue
import time

import pytest

from cursor_agent.audio import AudioUnavailableError, VoiceController, pcm_chunk_bytes
from cursor_agent.live_client import GeminiLiveClient
from cursor_agent.protocol import (
    AUDIO_INPUT_MIME_TYPE,
    AUDIO_OUTPUT_MIME_TYPE,
    ProtocolError,
    build_audio_activity_event,
    build_audio_append_event,
    build_create_interaction_payload,
    decode_audio_output_delta,
    parse_server_event,
)

from helpers import wait_until
from mock_live_server import MockSession


class FakeMic:
    def __init__(self, chunks: list[bytes] | None = None, *, error: Exception | None = None) -> None:
        self._chunks: queue.Queue[bytes] = queue.Queue()
        for chunk in chunks or []:
            self._chunks.put(chunk)
        self.error = error
        self.started = 0
        self.stopped = 0
        self.closed = 0

    def start(self) -> None:
        if self.error is not None:
            raise self.error
        self.started += 1

    def read(self, timeout: float) -> bytes | None:
        try:
            return self._chunks.get(timeout=timeout)
        except queue.Empty:
            return None

    def stop(self) -> None:
        self.stopped += 1

    def close(self) -> None:
        self.closed += 1

    def push(self, chunk: bytes) -> None:
        self._chunks.put(chunk)


class FakeSpeaker:
    def __init__(self) -> None:
        self.played: list[bytes] = []
        self.stop_times: list[float] = []
        self.closed = 0

    def play(self, pcm: bytes) -> None:
        self.played.append(pcm)

    def stop(self) -> None:
        self.stop_times.append(time.perf_counter())

    def close(self) -> None:
        self.closed += 1

    @property
    def playing(self) -> bool:
        return bool(self.played) and not self.stop_times


def test_audio_protocol_builders_and_payload() -> None:
    pcm = b"\x01\x02" * 320  # 40 ms at 16 kHz mono PCM16
    event = build_audio_append_event(pcm)
    assert event["event_type"] == "input.audio.append"
    assert event["mime_type"] == AUDIO_INPUT_MIME_TYPE == "audio/pcm;rate=16000"
    assert base64.b64decode(event["data"]) == pcm

    assert build_audio_activity_event(True) == {"event_type": "input.audio.activity_start"}
    assert build_audio_activity_event(False) == {"event_type": "input.audio.activity_end"}

    with pytest.raises(ProtocolError):
        build_audio_append_event(b"\x00")
    with pytest.raises(ProtocolError):
        build_audio_append_event(b"")
    with pytest.raises(ProtocolError):
        build_audio_append_event(b"\x00\x00" * 10, max_chunk_bytes=10)

    output = parse_server_event(
        json.dumps(
            {
                "event_type": "output.audio.append",
                "mime_type": AUDIO_OUTPUT_MIME_TYPE,
                "data": base64.b64encode(b"\x10\x00" * 480).decode("ascii"),
                "stream_id": "s1",
            }
        ),
        max_bytes=1_000_000,
    )
    assert decode_audio_output_delta(output) == b"\x10\x00" * 480
    with pytest.raises(ProtocolError):
        decode_audio_output_delta(
            parse_server_event(
                json.dumps({"event_type": "output.audio.append", "mime_type": "audio/ogg", "data": "AAAA"}),
                max_bytes=1_000_000,
            )
        )

    plain = build_create_interaction_payload(
        model="gemini-live-1", thinking_level="minimal", system_instruction="hi", tools=[]
    )
    assert "audio_config" not in plain["generation_config"]
    voice = build_create_interaction_payload(
        model="gemini-live-1",
        thinking_level="minimal",
        system_instruction="hi",
        tools=[],
        audio_input=True,
    )
    assert voice["generation_config"]["audio_config"] == {
        "input_stream": "audio/pcm;rate=16000",
        "vad_mode": "manual",
    }


def test_pcm_chunk_size_is_40ms_at_16khz() -> None:
    assert pcm_chunk_bytes(16_000, 40) == 1280


async def test_push_to_talk_sends_16k_chunks_and_plays_24k_audio_on_the_same_session(make_server) -> None:
    output_pcm = b"\x22\x11" * 960  # 40 ms at 24 kHz

    async def behavior(session: MockSession) -> None:
        interaction = session.interaction
        saw_start = False
        while True:
            event = await session.recv()
            kind = event.get("event_type")
            if kind in ("interaction.disconnect", "interaction.cancel"):
                return
            if kind == "input.audio.activity_start":
                saw_start = True
            elif kind == "input.audio.activity_end" and saw_start:
                await interaction.emit({"event_type": "output.audio.start", "stream_id": "a1"})
                await interaction.emit(
                    {
                        "event_type": "output.audio.append",
                        "stream_id": "a1",
                        "mime_type": AUDIO_OUTPUT_MIME_TYPE,
                        "data": base64.b64encode(output_pcm).decode("ascii"),
                    }
                )
                await interaction.emit({"event_type": "output.audio.stop", "stream_id": "a1"})

    server = await make_server(behavior=behavior)
    settings = server.settings()
    client = GeminiLiveClient(settings, system_instruction="sys", tools=[], audio_input=True)
    chunks = [b"\x01\x00" * 640, b"\x02\x00" * 640]
    mic = FakeMic(chunks)
    speaker = FakeSpeaker()
    states: list[str] = []
    voice = VoiceController(client, mic, speaker, chunk_ms=40, on_state=states.append)
    await client.start()

    async def consume_events() -> None:
        async for event in client.events():
            voice.handle_audio_event(event)

    consumer = asyncio.create_task(consume_events())
    try:
        await voice.press_to_talk()
        interaction = next(iter(server.interactions.values()))
        await wait_until(
            lambda: len(interaction.audio_chunks) >= 2, timeout=3.0, message="two mic chunks at server"
        )
        await voice.release_to_talk()
        await wait_until(lambda: speaker.played == [output_pcm], timeout=3.0, message="24k audio played")
        assert interaction.audio_activity == [
            "input.audio.activity_start",
            "input.audio.activity_end",
        ]
        first = interaction.audio_chunks[0]
        assert first["mime_type"] == "audio/pcm;rate=16000"
        assert base64.b64decode(first["data"]) == chunks[0]
        assert voice.chunks_sent == 2
        assert voice.bytes_sent == 2560
        assert voice.chunks_played == 1
        assert voice.bytes_played == len(output_pcm)
        assert "listening" in states and "speaking" in states
        create = server.create_requests[0]
        assert create["generation_config"]["audio_config"]["vad_mode"] == "manual"
        assert create["generation_config"]["audio_config"]["input_stream"] == "audio/pcm;rate=16000"
        await wait_until(lambda: mic.stopped >= 1, timeout=1.0, message="mic closed after release")
        assert mic.started == 1
    finally:
        consumer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await consumer
        await voice.close()
        await client.close()


async def test_interrupt_flushes_playback_fast_and_text_ptt_cancel_it() -> None:
    class ClientStub:
        def __init__(self) -> None:
            self.activities: list[bool] = []
            self.audio: list[bytes] = []

        async def send_audio_activity(self, *, start: bool) -> None:
            self.activities.append(start)

        async def send_audio_chunk(self, pcm: bytes) -> None:
            self.audio.append(pcm)

    client = ClientStub()
    mic = FakeMic([b"\x00\x00" * 640])
    speaker = FakeSpeaker()
    voice = VoiceController(client, mic, speaker)
    await voice.press_to_talk()
    await wait_until(lambda: len(client.audio) == 1, timeout=1.0, message="mic chunk forwarded")
    assert voice.listening is True

    await voice.press_to_talk()  # Already listening: no duplicate activity_start.
    assert client.activities.count(True) == 1

    await voice.release_to_talk()
    assert client.activities == [True, False]

    delta = parse_server_event(
        json.dumps(
            {
                "event_type": "output.audio.append",
                "mime_type": AUDIO_OUTPUT_MIME_TYPE,
                "data": base64.b64encode(b"\x01\x00" * 480).decode("ascii"),
            }
        ),
        max_bytes=1_000_000,
    )
    assert voice.handle_audio_event(delta) is True
    assert voice.speaking is True
    latency_ms = voice.interrupt_playback("test")
    assert latency_ms < 50.0
    assert speaker.stop_times
    assert voice.last_interrupt_latency_ms == latency_ms
    assert voice.speaking is False

    interrupted = parse_server_event(json.dumps({"event_type": "output.interrupted"}), max_bytes=1_000_000)
    before = len(speaker.stop_times)
    assert voice.handle_audio_event(interrupted) is True
    assert len(speaker.stop_times) == before + 1

    assert (
        voice.handle_audio_event(
            parse_server_event(
                json.dumps({"event_type": "step.delta", "index": 0, "delta": {}}), max_bytes=1_000_000
            )
        )
        is False
    )


async def test_microphone_start_failure_leaves_ptt_idle() -> None:
    class ClientStub:
        def __init__(self) -> None:
            self.activities: list[bool] = []

        async def send_audio_activity(self, *, start: bool) -> None:
            self.activities.append(start)

    client = ClientStub()
    voice = VoiceController(client, FakeMic(error=AudioUnavailableError("no device")), FakeSpeaker())
    with pytest.raises(AudioUnavailableError):
        await voice.press_to_talk()
    assert client.activities == [True, False]
    assert voice.listening is False
    await voice.close()


def test_sounddevice_classes_fail_cleanly_without_audio_hardware(monkeypatch) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "sounddevice", None)
    from cursor_agent.audio import SoundDeviceMicrophone, SoundDeviceSpeaker

    with pytest.raises(AudioUnavailableError):
        SoundDeviceMicrophone().start()
    with pytest.raises(AudioUnavailableError):
        SoundDeviceSpeaker().play(b"\x00\x00")
