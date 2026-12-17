"""Push-to-talk microphone capture (16 kHz PCM) and model audio playback (24 kHz PCM)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import queue
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any, Protocol

from .config import AUDIO_INPUT_RATE, AUDIO_OUTPUT_RATE, DEFAULT_AUDIO_CHUNK_MS
from .protocol import AUDIO_INPUT_MIME_TYPE, ServerEvent, ServerEventType, decode_audio_output_delta

logger = logging.getLogger(__name__)

SAMPLE_WIDTH_BYTES = 2


class AudioUnavailableError(RuntimeError):
    """No usable microphone or speaker backend (missing library or device)."""


def pcm_chunk_bytes(sample_rate: int, chunk_ms: int) -> int:
    """Bytes in one mono PCM16 chunk of chunk_ms milliseconds."""

    samples = sample_rate * chunk_ms // 1000
    return max(SAMPLE_WIDTH_BYTES * 2, samples * SAMPLE_WIDTH_BYTES)


class Microphone(Protocol):
    def start(self) -> None: ...

    def read(self, timeout: float) -> bytes | None: ...

    def stop(self) -> None: ...

    def close(self) -> None: ...


class Speaker(Protocol):
    def play(self, pcm: bytes) -> None: ...

    def stop(self) -> None: ...

    def close(self) -> None: ...

    @property
    def playing(self) -> bool: ...


class SoundDeviceMicrophone:
    """Mono 16 kHz PCM16 microphone via sounddevice; opened only while push-to-talk is held."""

    def __init__(self, sample_rate: int = AUDIO_INPUT_RATE, chunk_ms: int = DEFAULT_AUDIO_CHUNK_MS) -> None:
        self._sample_rate = sample_rate
        self._chunk_bytes = pcm_chunk_bytes(sample_rate, chunk_ms)
        self._frames_per_chunk = self._chunk_bytes // SAMPLE_WIDTH_BYTES
        self._stream: Any = None
        self._chunks: queue.Queue[bytes] = queue.Queue(maxsize=64)
        self._lock = threading.Lock()

    def _load(self) -> Any:
        try:
            import sounddevice
        except Exception as exc:  # Import or PortAudio load failure.
            raise AudioUnavailableError(f"sounddevice is unavailable ({type(exc).__name__})") from exc
        return sounddevice

    def start(self) -> None:
        with self._lock:
            if self._stream is not None:
                return
            sounddevice = self._load()
            while not self._chunks.empty():
                with contextlib.suppress(queue.Empty):
                    self._chunks.get_nowait()

            def callback(indata: Any, frames: int, time_info: Any, status: Any) -> None:
                try:
                    self._chunks.put_nowait(bytes(indata))
                except queue.Full:
                    logger.debug("microphone chunk dropped: consumer fell behind")

            try:
                stream = sounddevice.InputStream(
                    samplerate=self._sample_rate,
                    channels=1,
                    dtype="int16",
                    blocksize=self._frames_per_chunk,
                    callback=callback,
                )
                stream.start()
            except Exception as exc:
                raise AudioUnavailableError(f"microphone could not start ({exc})") from exc
            self._stream = stream

    def read(self, timeout: float) -> bytes | None:
        try:
            return self._chunks.get(timeout=timeout)
        except queue.Empty:
            return None

    def stop(self) -> None:
        with self._lock:
            stream, self._stream = self._stream, None
        if stream is not None:
            with contextlib.suppress(Exception):
                stream.stop()
            with contextlib.suppress(Exception):
                stream.close()

    def close(self) -> None:
        self.stop()


class SoundDeviceSpeaker:
    """Mono 24 kHz PCM16 playback with a flush that drops buffered audio within one block."""

    BLOCK_MS = 20

    def __init__(
        self,
        sample_rate: int = AUDIO_OUTPUT_RATE,
        *,
        on_state: Callable[[bool], None] | None = None,
    ) -> None:
        self._sample_rate = sample_rate
        self._block_frames = sample_rate * self.BLOCK_MS // 1000
        self._on_state = on_state
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self._stream: Any = None
        self._active = False
        self._closed = False

    def _load(self) -> Any:
        try:
            import sounddevice
        except Exception as exc:
            raise AudioUnavailableError(f"sounddevice is unavailable ({type(exc).__name__})") from exc
        return sounddevice

    def _callback(self, outdata: Any, frames: int, time_info: Any, status: Any) -> None:
        need = frames * SAMPLE_WIDTH_BYTES
        with self._lock:
            take = min(need, len(self._buffer))
            if take:
                outdata[:take] = self._buffer[:take]
                del self._buffer[:take]
            if take < need:
                outdata[take:need] = bytes(need - take)
            self._active = bool(self._buffer)

    def play(self, pcm: bytes) -> None:
        if not pcm or len(pcm) % 2 != 0:
            return
        with self._lock:
            if self._closed:
                return
            self._buffer.extend(pcm)
            self._active = True
        self._ensure_stream()

    def _ensure_stream(self) -> None:
        with self._lock:
            if self._stream is not None or self._closed:
                return
            sounddevice = self._load()
            try:
                stream = sounddevice.OutputStream(
                    samplerate=self._sample_rate,
                    channels=1,
                    dtype="int16",
                    blocksize=self._block_frames,
                    callback=self._callback,
                )
                stream.start()
            except Exception as exc:
                raise AudioUnavailableError(f"speaker could not start ({exc})") from exc
            self._stream = stream

    @property
    def playing(self) -> bool:
        with self._lock:
            return bool(self._buffer) or self._active

    def stop(self) -> None:
        """Drop all queued audio and abort the active stream immediately."""

        with self._lock:
            had_audio = bool(self._buffer) or self._active
            self._buffer.clear()
            self._active = False
            stream, self._stream = self._stream, None
        if stream is not None:
            with contextlib.suppress(Exception):
                stream.abort()
            with contextlib.suppress(Exception):
                stream.close()
        if had_audio and self._on_state is not None:
            with contextlib.suppress(Exception):
                self._on_state(False)

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.stop()


class VoiceController:
    """Bridges push-to-talk microphone frames and model audio on the live WebSocket."""

    def __init__(
        self,
        client: Any,
        mic: Microphone,
        speaker: Speaker,
        *,
        chunk_ms: int = DEFAULT_AUDIO_CHUNK_MS,
        on_state: Callable[[str], None] | None = None,
    ) -> None:
        self._client = client
        self._mic = mic
        self._speaker = speaker
        self._chunk_ms = chunk_ms
        self._on_state = on_state
        self._listening = False
        self._pump: asyncio.Task[None] | None = None
        self._speaking = False
        self.chunks_sent = 0
        self.bytes_sent = 0
        self.chunks_played = 0
        self.bytes_played = 0
        self.last_interrupt_latency_ms: float | None = None
        self._mic_started = False

    @property
    def listening(self) -> bool:
        return self._listening

    @property
    def speaking(self) -> bool:
        return self._speaking

    def _notify(self, state: str) -> None:
        if self._on_state is not None:
            with contextlib.suppress(Exception):
                self._on_state(state)

    def interrupt_playback(self, reason: str = "interrupt", *, force: bool = False) -> float:
        """Flush model audio now; returns the time the flush took in milliseconds."""

        started = time.perf_counter()
        if force or self._speaking or self._speaker.playing:
            try:
                self._speaker.stop()
            except Exception:  # A broken device must not block interrupting the model.
                logger.debug("speaker stop failed", exc_info=True)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        self.last_interrupt_latency_ms = elapsed_ms
        if self._speaking:
            self._speaking = False
            self._notify("idle")
        logger.debug("audio interrupted (%s) in %.2f ms", reason, elapsed_ms)
        return elapsed_ms

    async def press_to_talk(self) -> None:
        if self._listening:
            return
        self.interrupt_playback("push-to-talk")
        await self._client.send_audio_activity(start=True)
        try:
            if not self._mic_started:
                await asyncio.to_thread(self._mic.start)
                self._mic_started = True
        except Exception as exc:
            with contextlib.suppress(Exception):
                await self._client.send_audio_activity(start=False)
            raise AudioUnavailableError(f"microphone unavailable: {exc}") from exc
        self._listening = True
        self._pump = asyncio.create_task(self._pump_microphone(), name="voice-mic-pump")
        self._notify("listening")

    async def release_to_talk(self) -> None:
        if not self._listening:
            return
        self._listening = False
        pump, self._pump = self._pump, None
        if pump is not None:
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pump
        if self._mic_started:
            self._mic_started = False
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self._mic.stop)
        with contextlib.suppress(Exception):
            await self._client.send_audio_activity(start=False)
        self._notify("idle")

    async def _pump_microphone(self) -> None:
        try:
            while self._listening:
                pcm = await asyncio.to_thread(self._mic.read, 0.05)
                if pcm is None:
                    continue
                if not self._listening:
                    break
                await self._client.send_audio_chunk(pcm)
                self.chunks_sent += 1
                self.bytes_sent += len(pcm)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("microphone pump stopped: %s", exc)
            self._listening = False
            self._notify("error")

    def handle_audio_event(self, event: ServerEvent) -> bool:
        """Consume a server audio event; returns True when the event belonged to audio output."""

        kind = event.event_type
        if kind == ServerEventType.OUTPUT_AUDIO_APPEND.value:
            pcm = decode_audio_output_delta(event)
            try:
                self._speaker.play(pcm)
            except Exception as exc:
                logger.warning("speaker play failed: %s", exc)
                return True
            self.chunks_played += 1
            self.bytes_played += len(pcm)
            if not self._speaking:
                self._speaking = True
                self._notify("speaking")
            return True
        if kind == ServerEventType.OUTPUT_AUDIO_START.value:
            if not self._speaking:
                self._speaking = True
                self._notify("speaking")
            return True
        if kind == ServerEventType.OUTPUT_AUDIO_STOP.value:
            if not self._speaker.playing and self._speaking:
                self._speaking = False
                self._notify("idle")
            return True
        if kind == ServerEventType.OUTPUT_INTERRUPTED.value:
            self.interrupt_playback("server interrupt", force=True)
            return True
        return False

    async def close(self) -> None:
        await self.release_to_talk()
        self.interrupt_playback("shutdown", force=True)
        with contextlib.suppress(Exception):
            self._speaker.close()
        with contextlib.suppress(Exception):
            self._mic.close()


def encode_pcm_for_test(pcm: bytes) -> str:  # pragma: no cover - helper for manual probes
    return base64.b64encode(pcm).decode("ascii")


__all__ = [
    "AUDIO_INPUT_MIME_TYPE",
    "AudioUnavailableError",
    "Microphone",
    "SoundDeviceMicrophone",
    "SoundDeviceSpeaker",
    "Speaker",
    "VoiceController",
    "pcm_chunk_bytes",
]
