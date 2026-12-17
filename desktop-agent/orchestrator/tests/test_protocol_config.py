from __future__ import annotations

import base64
import json
import math

import pytest

from cursor_agent.config import ConfigurationError, Settings
from cursor_agent.protocol import (
    ProtocolError,
    build_cancel_event,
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
    status_from_event,
)
from cursor_agent.tools import MOVE_AND_CLICK_TOOL


def test_settings_defaults_and_urls() -> None:
    settings = Settings(api_key="k")
    assert settings.model == "gemini-live-1"
    assert settings.thinking_level == "low"
    assert settings.fps == 1.0
    assert settings.jpeg_quality == 70
    assert (settings.max_width, settings.max_height) == (1280, 720)
    assert settings.outbox_maxsize == 32
    assert settings.api_base == "https://generativelanguage.googleapis.com/v1beta"
    assert settings.interactions_url == "https://generativelanguage.googleapis.com/v1beta/interactions"
    assert settings.live_ws_url == "wss://generativelanguage.googleapis.com/v1beta/interactions/live"


def test_settings_from_env_reads_values_and_applies_overrides() -> None:
    env = {
        "GOOGLE_API_KEY": "google-key",
        "GEMINI_MODEL": "gemini-env-model",
        "GEMINI_API_BASE": "http://localhost:8080/v1beta/",
        "GEMINI_THINKING_LEVEL": "minimal",
        "DESKTOP_AGENT_FPS": "0.5",
        "DESKTOP_AGENT_JPEG_QUALITY": "65",
    }
    settings = Settings.from_env(env, model="gemini-override")
    assert settings.api_key == "google-key"
    assert settings.model == "gemini-override"
    assert settings.api_base == "http://localhost:8080/v1beta"
    assert settings.live_ws_url == "ws://localhost:8080/v1beta/interactions/live"
    assert settings.thinking_level == "minimal"
    assert settings.fps == 0.5
    assert settings.jpeg_quality == 65

    keyed = Settings.from_env({"GEMINI_API_KEY": "primary", "GOOGLE_API_KEY": "fallback"})
    assert keyed.api_key == "primary"

    explicit_ws = Settings.from_env({"GEMINI_LIVE_WS_URL": "ws://127.0.0.1:9000/custom"})
    assert explicit_ws.live_ws_url == "ws://127.0.0.1:9000/custom"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"fps": 0},
        {"fps": 1.01},
        {"fps": True},
        {"jpeg_quality": 0},
        {"jpeg_quality": 96},
        {"thinking_level": "LOW"},
        {"api_base": "ftp://example.test"},
        {"ws_url": "http://example.test/live"},
        {"reconnect_base_delay": 0.5, "reconnect_max_delay": 0.1},
        {"outbox_maxsize": 0},
        {"max_inbound_bytes": 10},
    ],
)
def test_settings_reject_invalid_values(kwargs: dict[str, object]) -> None:
    with pytest.raises(ConfigurationError):
        Settings(**kwargs)


def test_settings_reject_bad_environment_numbers() -> None:
    with pytest.raises(ConfigurationError, match="DESKTOP_AGENT_FPS"):
        Settings.from_env({"DESKTOP_AGENT_FPS": "fast"})


def test_require_api_key() -> None:
    with pytest.raises(ConfigurationError, match="GEMINI_API_KEY"):
        Settings().require_api_key()
    with pytest.raises(ConfigurationError):
        Settings(api_key="   ").require_api_key()
    assert Settings(api_key=" key ").require_api_key() == "key"


def test_create_interaction_payload_is_live_unstored_and_has_no_input() -> None:
    tools = [MOVE_AND_CLICK_TOOL]
    payload = build_create_interaction_payload(
        model="gemini-live-1",
        thinking_level="low",
        system_instruction="Be useful.",
        tools=tools,
    )
    assert payload == {
        "model": "gemini-live-1",
        "store": False,
        "system_instruction": "Be useful.",
        "generation_config": {"thinking_level": "low"},
        "tools": [MOVE_AND_CLICK_TOOL],
    }
    assert "input" not in payload
    assert payload["tools"][0] is not MOVE_AND_CLICK_TOOL

    with pytest.raises(ProtocolError):
        build_create_interaction_payload(
            model="gemini-live-1", thinking_level="LOW", system_instruction="x", tools=[]
        )
    with pytest.raises(ProtocolError):
        build_create_interaction_payload(
            model="gemini-live-1", thinking_level="low", system_instruction=" ", tools=[]
        )


def test_text_and_control_event_builders() -> None:
    event = build_text_input_event("  hello world  ", max_chars=20)
    assert event == {"event_type": "input", "content": [{"type": "text", "text": "hello world"}]}
    assert json.loads(encode_client_event(event)) == event
    assert build_connect_event(" int_1 ") == {"event_type": "interaction.connect", "id": "int_1"}
    assert build_disconnect_event() == {"event_type": "interaction.disconnect"}
    assert build_cancel_event() == {"event_type": "interaction.cancel"}

    with pytest.raises(ProtocolError):
        build_text_input_event("   ", max_chars=20)
    with pytest.raises(ProtocolError, match="limit is 3"):
        build_text_input_event("four", max_chars=3)
    with pytest.raises(ProtocolError):
        build_connect_event("  ")


def test_video_append_builder_encodes_base64_and_enforces_limit() -> None:
    jpeg = b"\xff\xd8\xff\xe0fake-jpeg-body\xff\xd9"
    event = build_video_append_event(jpeg, stream_id="screen", max_frame_bytes=100)
    assert event["event_type"] == "input.video.append"
    assert event["mime_type"] == "image/jpeg"
    assert event["stream_id"] == "screen"
    assert base64.b64decode(event["data"]) == jpeg
    assert "data:" not in event["data"]
    with pytest.raises(ProtocolError, match="limit is 4"):
        build_video_append_event(jpeg, stream_id="screen", max_frame_bytes=4)
    with pytest.raises(ProtocolError):
        build_video_append_event(b"", stream_id="screen", max_frame_bytes=100)


def test_function_result_builder_and_encoder_validation() -> None:
    event = build_function_result_event(
        call_id="call_1",
        name="move_and_click",
        result={"clicked": True, "pixel": {"x": 1, "y": 2}},
        is_error=False,
    )
    assert event["event_type"] == "function_result"
    assert event["call_id"] == "call_1"
    assert event["is_error"] is False
    assert json.loads(encode_client_event(event))["result"]["clicked"] is True

    with pytest.raises(ProtocolError, match="unknown fields"):
        encode_client_event({**build_disconnect_event(), "extra": 1})
    with pytest.raises(ProtocolError, match="missing fields"):
        encode_client_event({"event_type": "interaction.connect"})
    with pytest.raises(ProtocolError, match="unsupported"):
        encode_client_event({"event_type": "interaction.unknown"})
    with pytest.raises(ProtocolError, match="not JSON-serializable"):
        encode_client_event(build_function_result_event(call_id="c", name="n", result={"bad": {1, 2}}, is_error=False))
    with pytest.raises(ProtocolError, match="limit is 5"):
        encode_client_event(build_disconnect_event(), max_bytes=5)
    with pytest.raises(ProtocolError):
        build_function_result_event(call_id=" ", name="move_and_click", result={}, is_error=True)


def test_parse_server_event_normalizes_metadata_and_accepts_unknown_types() -> None:
    raw = json.dumps(
        {
            "event_type": "step.delta",
            "event_id": "int_1:e7",
            "index": 0,
            "delta": {"type": "text", "text": "hi"},
        }
    )
    event = parse_server_event(raw, max_bytes=10_000, now=lambda: 123.5)
    assert event.event_type == "step.delta"
    assert event.type == "step.delta"
    assert event.event_id == "int_1:e7"
    assert event.received_at == 123.5
    assert event.schema_version == 1
    assert event.data["delta"]["text"] == "hi"

    bytes_event = parse_server_event(raw.encode("utf-8"), max_bytes=10_000)
    assert bytes_event.event_type == "step.delta"
    unknown = parse_server_event(b'{"event_type":"future.event","event_id":""}', max_bytes=100)
    assert unknown.event_type == "future.event"
    assert unknown.event_id is None


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ("not json", "not valid JSON"),
        ("[]", "JSON object"),
        ('{"index": 1}', "no event_type"),
        (b"\xff\xfe", "not UTF-8"),
    ],
)
def test_parse_server_event_rejects_malformed_messages(payload: str | bytes, match: str) -> None:
    with pytest.raises(ProtocolError, match=match):
        parse_server_event(payload, max_bytes=1_000)


def test_parse_server_event_rejects_oversized_message() -> None:
    with pytest.raises(ProtocolError, match="limit is 8"):
        parse_server_event('{"event_type":"step.stop"}', max_bytes=8)


def test_interaction_id_from_create_response() -> None:
    assert interaction_id_from_create_response({"id": "int_9"}) == "int_9"
    assert interaction_id_from_create_response({"interaction": {"id": "int_10"}}) == "int_10"
    with pytest.raises(ProtocolError):
        interaction_id_from_create_response({"object": "interaction"})
    with pytest.raises(ProtocolError):
        interaction_id_from_create_response([])


def test_terminal_status_detection() -> None:
    def event(kind: str, **data: object):
        return parse_server_event(json.dumps({"event_type": kind, **data}), max_bytes=10_000)

    assert status_from_event(event("interaction.status_update", status="idle")) == "idle"
    assert status_from_event(event("interaction.status_update", interaction={"status": "completed"})) == "completed"
    assert is_terminal_status_event(event("interaction.status_update", status="failed"))
    assert is_terminal_status_event(event("interaction.completed"))
    assert not is_terminal_status_event(event("interaction.status_update", status="in_progress"))
    assert not is_terminal_status_event(event("interaction.status_update", status="requires_action"))
    assert not is_terminal_status_event(event("step.stop"))
    assert math.isfinite(event("step.stop").received_at)
