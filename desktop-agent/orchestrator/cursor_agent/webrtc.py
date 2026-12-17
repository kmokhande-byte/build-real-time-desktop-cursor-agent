"""WebRTC transport upgrade for the Gemini Live session.

The Live API supports WebRTC as a lower-latency alternative to the WebSocket
(`/v1beta/interactions/live`) transport: the browser/native peer exchanges SDP with the
Gemini endpoint over HTTP, then sends the same client events (text, video, audio,
function results) over the resulting data channel. This module keeps the event protocol
identical — `protocol.py` builders and parsers are reused untouched — and only swaps the
pipe underneath `GeminiLiveClient`.

`aiortc` is an optional dependency: the module imports lazily so the WebSocket transport
keeps working when it is not installed.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from .config import Settings
from .protocol import ServerEvent, parse_server_event

logger = logging.getLogger(__name__)

DEFAULT_WEBRTC_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
SDP_TIMEOUT_SECONDS = 10.0


class WebRtcError(RuntimeError):
    """The WebRTC transport could not be negotiated or used."""


class WebRtcTransportUnavailable(WebRtcError):
    """aiortc is not installed; fall back to the WebSocket transport."""


def _require_aiortc() -> Any:
    try:
        import aiortc  # noqa: F401
    except Exception as exc:  # pragma: no cover - exercised only without aiortc
        raise WebRtcTransportUnavailable(
            "aiortc is not installed; run `pip install aiortc[webrtc]` or use --transport websocket"
        ) from exc
    import aiortc

    return aiortc


class WebRtcDataChannelTransport:
    """Negotiate a Gemini Live WebRTC session and expose a send/recv pair.

    The Live WebRTC handshake:
      1. Build a local offer with one bidirectional data channel (ordered, no SCTP
         streams needed for JSON events).
      2. POST the offer SDP to `{base}/models/{model}:connect` with the API key.
      3. Apply the answer SDP and wait for the data channel to open.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        base_url: str = DEFAULT_WEBRTC_BASE_URL,
        post_sdp: Callable[[str, str, str], Awaitable[str]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._base_url = base_url.rstrip("/")
        self._post_sdp = post_sdp
        self._clock = clock
        self._pc: Any = None
        self._channel: Any = None
        self._queue: asyncio.Queue[ServerEvent] = asyncio.Queue(maxsize=256)
        self._closed = False
        self._ready = asyncio.Event()

    @property
    def is_ready(self) -> bool:
        return self._ready.is_set()

    async def connect(self, *, model: str | None = None) -> None:
        aiortc = _require_aiortc()
        model_name = model or self._settings.model
        api_key = self._settings.require_api_key()
        offer = await self._create_offer(aiortc)
        answer_sdp = await self._exchange_sdp(model_name, api_key, offer)
        await self._apply_answer(aiortc, answer_sdp)
        await self._wait_channel_open()

    async def _create_offer(self, aiortc: Any) -> str:
        pc = aiortc.RTCPeerConnection(configuration=aiortc.RTCConfiguration([]))
        self._pc = pc
        self._channel = pc.createDataChannel("gemini", ordered=True)
        self._channel.on("open", self._on_channel_open)
        self._channel.on("message", self._on_message)
        pc.on("connectionstatechange", self._on_state_change)
        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)
        return pc.localDescription.sdp

    async def _exchange_sdp(self, model: str, api_key: str, offer_sdp: str) -> str:
        if self._post_sdp is not None:
            return await self._post_sdp(model, api_key, offer_sdp)
        import httpx

        url = f"{self._base_url}/models/{model}:connect"
        async with httpx.AsyncClient(timeout=SDP_TIMEOUT_SECONDS) as client:
            response = await client.post(
                url,
                headers={
                    "x-goog-api-key": api_key,
                    "Content-Type": "application/json",
                },
                json={"sdp": offer_sdp},
            )
        if response.status_code >= 400:
            raise WebRtcError(f"WebRTC SDP exchange failed: HTTP {response.status_code}: {response.text[:200]}")
        body = response.json()
        sdp = body.get("sdp")
        if not isinstance(sdp, str) or not sdp:
            raise WebRtcError("WebRTC SDP exchange returned no answer sdp")
        return sdp

    async def _apply_answer(self, aiortc: Any, answer_sdp: str) -> None:
        pc = self._pc
        if pc is None:
            raise WebRtcError("connect() called before the offer was created")
        from aiortc.sdp import Description as _  # noqa: F401  (parity with aiortc API)

        await pc.setRemoteDescription(aiortc.RTCSessionDescription(sdp=answer_sdp, type="answer"))

    async def _wait_channel_open(self) -> None:
        deadline = self._clock() + SDP_TIMEOUT_SECONDS
        while not self._ready.is_set():
            if self._closed:
                raise WebRtcError("WebRTC transport closed before the data channel opened")
            if self._clock() > deadline:
                raise WebRtcError("WebRTC data channel did not open in time")
            await asyncio.sleep(0.02)

    def _on_channel_open(self) -> None:
        self._ready.set()

    def _on_state_change(self) -> None:
        pc = self._pc
        state = getattr(pc, "connectionState", None)
        if state in ("failed", "closed"):
            self._ready.clear()

    def _on_message(self, raw: Any) -> None:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        try:
            event = parse_server_event(json.loads(raw))
        except Exception:
            logger.debug("dropping malformed WebRTC message", exc_info=True)
            return
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            logger.warning("WebRTC inbound queue full; dropping event %s", event.type)

    def send_text(self, payload: str) -> None:
        self._send_raw(payload)

    def send_video(self, jpeg: bytes, mime_type: str = "image/jpeg") -> dict[str, Any]:
        payload = {
            "realtimeInput": {
                "mediaChunks": [
                    {"mimeType": mime_type, "data": base64.b64encode(jpeg).decode("ascii")}
                ]
            }
        }
        self._send_raw(json.dumps(payload))
        return payload

    def send_audio(self, pcm_16k: bytes) -> dict[str, Any]:
        payload = {
            "realtimeInput": {
                "mediaChunks": [
                    {"mimeType": "audio/pcm;rate=16000", "data": base64.b64encode(pcm_16k).decode("ascii")}
                ]
            }
        }
        self._send_raw(json.dumps(payload))
        return payload

    def _send_raw(self, text: str) -> None:
        channel = self._channel
        if channel is None or not self._ready.is_set():
            raise WebRtcError("WebRTC data channel is not open")
        channel.send(text)

    async def events(self) -> AsyncIterator[ServerEvent]:
        while True:
            if self._closed and self._queue.empty():
                return
            yield await self._queue.get()

    async def close(self) -> None:
        self._closed = True
        self._ready.clear()
        pc = self._pc
        self._pc = None
        self._channel = None
        if pc is not None:
            try:
                await pc.close()
            except Exception:
                logger.debug("WebRTC peer connection close failed", exc_info=True)
