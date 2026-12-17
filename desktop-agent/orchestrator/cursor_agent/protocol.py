"""Wire contract for the Gemini Live Interactions API (v1beta)."""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

PROTOCOL_VERSION: Final = "v1beta"
SCHEMA_VERSION: Final = 1
MAX_OUTBOUND_BYTES: Final = 1_000_000
VIDEO_MIME_TYPE: Final = "image/jpeg"
AUDIO_INPUT_MIME_TYPE: Final = "audio/pcm;rate=16000"
AUDIO_OUTPUT_MIME_TYPE: Final = "audio/pcm;rate=24000"
DEFAULT_MAX_AUDIO_CHUNK_BYTES: Final = 32_000


class ProtocolError(ValueError):
    """A message does not match the Live Interactions wire contract."""


class ClientEventType(StrEnum):
    CONNECT = "interaction.connect"
    DISCONNECT = "interaction.disconnect"
    CANCEL = "interaction.cancel"
    INPUT = "input"
    VIDEO_APPEND = "input.video.append"
    AUDIO_ACTIVITY_START = "input.audio.activity_start"
    AUDIO_ACTIVITY_END = "input.audio.activity_end"
    AUDIO_APPEND = "input.audio.append"
    FUNCTION_RESULT = "function_result"


class ServerEventType(StrEnum):
    CONNECTED = "interaction.connected"
    CREATED = "interaction.created"
    REQUIRES_RECONNECTION = "interaction.requires_reconnection"
    COMPLETED = "interaction.completed"
    CANCELLED = "interaction.cancelled"
    STATUS_UPDATE = "interaction.status_update"
    STEP_START = "step.start"
    STEP_DELTA = "step.delta"
    STEP_STOP = "step.stop"
    FUNCTION_CALL = "function_call"
    ERROR = "error"
    OUTPUT_INTERRUPTED = "output.interrupted"
    OUTPUT_AUDIO_START = "output.audio.start"
    OUTPUT_AUDIO_APPEND = "output.audio.append"
    OUTPUT_AUDIO_STOP = "output.audio.stop"
    OUTPUT_TRANSCRIPT_START = "output.transcript.start"
    OUTPUT_TRANSCRIPT_DELTA = "output.transcript.delta"
    OUTPUT_TRANSCRIPT_STOP = "output.transcript.stop"


READY_EVENT_TYPES: Final = frozenset({ServerEventType.CONNECTED.value, ServerEventType.CREATED.value})
TERMINAL_EVENT_TYPES: Final = frozenset({ServerEventType.COMPLETED.value, ServerEventType.CANCELLED.value})
TERMINAL_STATUSES: Final = frozenset({"completed", "cancelled", "failed", "incomplete", "budget_exceeded"})
THINKING_LEVELS: Final = frozenset({"minimal", "low", "medium", "high"})

_CLIENT_REQUIRED_FIELDS: Final[dict[str, frozenset[str]]] = {
    ClientEventType.CONNECT.value: frozenset({"event_type", "id"}),
    ClientEventType.DISCONNECT.value: frozenset({"event_type"}),
    ClientEventType.CANCEL.value: frozenset({"event_type"}),
    ClientEventType.INPUT.value: frozenset({"event_type", "content"}),
    ClientEventType.VIDEO_APPEND.value: frozenset({"event_type", "mime_type", "data", "stream_id"}),
    ClientEventType.AUDIO_ACTIVITY_START.value: frozenset({"event_type"}),
    ClientEventType.AUDIO_ACTIVITY_END.value: frozenset({"event_type"}),
    ClientEventType.AUDIO_APPEND.value: frozenset({"event_type", "mime_type", "data"}),
    ClientEventType.FUNCTION_RESULT.value: frozenset(
        {"event_type", "call_id", "name", "is_error", "result"}
    ),
}
_CLIENT_ALLOWED_FIELDS: Final = {
    ClientEventType.CONNECT.value: frozenset({"event_type", "id"}),
    ClientEventType.DISCONNECT.value: frozenset({"event_type"}),
    ClientEventType.CANCEL.value: frozenset({"event_type"}),
    ClientEventType.INPUT.value: frozenset({"event_type", "content"}),
    ClientEventType.VIDEO_APPEND.value: frozenset({"event_type", "mime_type", "data", "stream_id"}),
    ClientEventType.AUDIO_ACTIVITY_START.value: frozenset({"event_type"}),
    ClientEventType.AUDIO_ACTIVITY_END.value: frozenset({"event_type"}),
    ClientEventType.AUDIO_APPEND.value: frozenset({"event_type", "mime_type", "data"}),
    ClientEventType.FUNCTION_RESULT.value: frozenset(
        {"event_type", "call_id", "name", "is_error", "result"}
    ),
}


@dataclass(frozen=True, slots=True)
class ServerEvent:
    """Normalized server event with a schema version, id, and local receive time."""

    event_type: str
    data: Mapping[str, Any]
    event_id: str | None
    received_at: float
    schema_version: int = SCHEMA_VERSION

    @property
    def type(self) -> str:
        return self.event_type


def _non_empty_str(name: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProtocolError(f"{name} must be a non-empty string")
    return value.strip()


def _require_json_object(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ProtocolError(f"{name} must be a JSON object")
    return dict(value)


def build_connect_event(interaction_id: str) -> dict[str, Any]:
    return {
        "event_type": ClientEventType.CONNECT.value,
        "id": _non_empty_str("interaction_id", interaction_id),
    }


def build_disconnect_event() -> dict[str, Any]:
    return {"event_type": ClientEventType.DISCONNECT.value}


def build_cancel_event() -> dict[str, Any]:
    return {"event_type": ClientEventType.CANCEL.value}


def build_text_input_event(text: str, *, max_chars: int) -> dict[str, Any]:
    if not isinstance(text, str):
        raise ProtocolError("text input must be a string")
    normalized = text.strip()
    if not normalized:
        raise ProtocolError("text input must not be empty")
    if len(normalized) > max_chars:
        raise ProtocolError(f"text input is {len(normalized)} characters; limit is {max_chars}")
    return {
        "event_type": ClientEventType.INPUT.value,
        "content": [{"type": "text", "text": normalized}],
    }


def build_video_append_event(jpeg: bytes, *, stream_id: str, max_frame_bytes: int) -> dict[str, Any]:
    if not isinstance(jpeg, (bytes, bytearray)) or not jpeg:
        raise ProtocolError("video frame must be non-empty JPEG bytes")
    if len(jpeg) > max_frame_bytes:
        raise ProtocolError(f"video frame is {len(jpeg)} bytes; limit is {max_frame_bytes}")
    return {
        "event_type": ClientEventType.VIDEO_APPEND.value,
        "mime_type": VIDEO_MIME_TYPE,
        "data": base64.b64encode(bytes(jpeg)).decode("ascii"),
        "stream_id": _non_empty_str("stream_id", stream_id),
    }


def build_audio_activity_event(activity_start: bool) -> dict[str, Any]:
    event_type = (
        ClientEventType.AUDIO_ACTIVITY_START if activity_start else ClientEventType.AUDIO_ACTIVITY_END
    )
    return {"event_type": event_type.value}


def build_audio_append_event(
    pcm: bytes,
    *,
    max_chunk_bytes: int = DEFAULT_MAX_AUDIO_CHUNK_BYTES,
) -> dict[str, Any]:
    """A 16 kHz mono little-endian signed 16-bit PCM chunk for the live input stream."""

    if not isinstance(pcm, (bytes, bytearray)) or not pcm:
        raise ProtocolError("audio chunk must be non-empty PCM bytes")
    if len(pcm) > max_chunk_bytes:
        raise ProtocolError(f"audio chunk is {len(pcm)} bytes; limit is {max_chunk_bytes}")
    if len(pcm) % 2 != 0:
        raise ProtocolError("PCM16 audio chunk must have an even byte length")
    return {
        "event_type": ClientEventType.AUDIO_APPEND.value,
        "mime_type": AUDIO_INPUT_MIME_TYPE,
        "data": base64.b64encode(bytes(pcm)).decode("ascii"),
    }


def decode_audio_output_delta(event: ServerEvent) -> bytes:
    """Decode a 24 kHz PCM delta from an output.audio.append server event."""

    if event.event_type != ServerEventType.OUTPUT_AUDIO_APPEND.value:
        raise ProtocolError("event is not an audio output delta")
    mime_type = event.data.get("mime_type")
    if mime_type not in (None, AUDIO_OUTPUT_MIME_TYPE):
        raise ProtocolError(f"unsupported audio output mime_type: {mime_type!r}")
    data = event.data.get("data")
    if not isinstance(data, str) or not data:
        raise ProtocolError("audio output delta has no data")
    try:
        pcm = base64.b64decode(data, validate=True)
    except ValueError as exc:
        raise ProtocolError("audio output delta is not valid base64") from exc
    if len(pcm) % 2 != 0:
        raise ProtocolError("audio output delta has an odd byte length")
    return pcm


def build_function_result_event(
    *,
    call_id: str,
    name: str,
    result: Any,
    is_error: bool,
) -> dict[str, Any]:
    return {
        "event_type": ClientEventType.FUNCTION_RESULT.value,
        "call_id": _non_empty_str("call_id", call_id),
        "name": _non_empty_str("name", name),
        "is_error": bool(is_error),
        "result": result,
    }


def encode_client_event(event: Mapping[str, Any], *, max_bytes: int = MAX_OUTBOUND_BYTES) -> str:
    """Validate a client event's shape, then encode it as compact UTF-8 JSON."""

    encoded = _require_json_object(event, "event")
    event_type = encoded.get("event_type")
    if event_type not in _CLIENT_REQUIRED_FIELDS:
        raise ProtocolError(f"unsupported client event_type: {event_type!r}")
    allowed = _CLIENT_ALLOWED_FIELDS[event_type]
    required = _CLIENT_REQUIRED_FIELDS[event_type]
    keys = set(encoded)
    missing = required - keys
    if missing:
        raise ProtocolError(f"{event_type} is missing fields: {', '.join(sorted(missing))}")
    unknown = keys - allowed
    if unknown:
        raise ProtocolError(f"{event_type} has unknown fields: {', '.join(sorted(unknown))}")
    try:
        text = json.dumps(encoded, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ProtocolError(f"{event_type} is not JSON-serializable: {exc}") from exc
    size = len(text.encode("utf-8"))
    if size > max_bytes:
        raise ProtocolError(f"client event is {size} bytes; limit is {max_bytes}")
    return text


def parse_server_event(
    payload: str | bytes,
    *,
    max_bytes: int,
    now: Callable[[], float] = time.time,
) -> ServerEvent:
    """Parse one server message, rejecting oversized or malformed payloads."""

    if isinstance(payload, bytes):
        size = len(payload)
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError("server message is not UTF-8") from exc
    elif isinstance(payload, str):
        text = payload
        size = len(text.encode("utf-8"))
    else:
        raise ProtocolError("server message must be text or bytes")
    if size > max_bytes:
        raise ProtocolError(f"server message is {size} bytes; limit is {max_bytes}")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"server message is not valid JSON: {exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise ProtocolError("server message must be a JSON object")
    event_type = parsed.get("event_type")
    if not isinstance(event_type, str) or not event_type.strip():
        raise ProtocolError("server message has no event_type")
    event_id = parsed.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        event_id = None
    return ServerEvent(
        event_type=event_type,
        data=parsed,
        event_id=event_id,
        received_at=now(),
    )


def build_create_interaction_payload(
    *,
    model: str,
    thinking_level: str,
    system_instruction: str,
    tools: list[dict[str, Any]],
    audio_input: bool = False,
) -> dict[str, Any]:
    """Body for POST /interactions that opens a stored=false live interaction."""

    if not isinstance(model, str) or not model.strip():
        raise ProtocolError("model must not be empty")
    if thinking_level not in THINKING_LEVELS:
        raise ProtocolError(f"unsupported thinking_level: {thinking_level!r}")
    instruction = _non_empty_str("system_instruction", system_instruction)
    if not isinstance(tools, list) or not all(isinstance(tool, dict) for tool in tools):
        raise ProtocolError("tools must be a list of objects")
    generation_config: dict[str, Any] = {"thinking_level": thinking_level}
    if audio_input:
        # Push-to-talk controls the turn boundary explicitly, so input VAD is off.
        generation_config["audio_config"] = {
            "input_stream": AUDIO_INPUT_MIME_TYPE,
            "vad_mode": "manual",
        }
    return {
        "model": model.strip(),
        "store": False,
        "system_instruction": instruction,
        "generation_config": generation_config,
        "tools": [dict(tool) for tool in tools],
    }


def interaction_id_from_create_response(payload: object) -> str:
    data = _require_json_object(payload, "create interaction response")
    interaction_id = data.get("id")
    if not interaction_id and isinstance(data.get("interaction"), Mapping):
        interaction_id = data["interaction"].get("id")
    return _non_empty_str("interaction id", interaction_id)


def status_from_event(event: ServerEvent) -> str | None:
    """Return the status carried by a status update or lifecycle event, if any."""

    status = event.data.get("status")
    if isinstance(status, str):
        return status
    interaction = event.data.get("interaction")
    if isinstance(interaction, Mapping):
        nested = interaction.get("status")
        if isinstance(nested, str):
            return nested
    return None


def is_terminal_status_event(event: ServerEvent) -> bool:
    if event.event_type == ServerEventType.COMPLETED.value:
        return True
    if event.event_type != ServerEventType.STATUS_UPDATE.value:
        return False
    return status_from_event(event) in TERMINAL_STATUSES
