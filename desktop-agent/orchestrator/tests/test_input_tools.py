from __future__ import annotations

import math

import pytest

from cursor_agent.input_control import (
    ClickRequest,
    ClickValidationError,
    InputController,
    InputUnavailableError,
    Monitor,
    normalized_to_pixel,
)
from cursor_agent.protocol import ProtocolError, parse_server_event
from cursor_agent.tools import (
    MOVE_AND_CLICK_TOOL,
    ToolExecutor,
    parse_function_call,
)

from helpers import FakeInputBackend


def _monitors() -> list[Monitor]:
    return [
        Monitor(index=1, left=0, top=0, width=1920, height=1080, primary=True),
        Monitor(index=2, left=1920, top=0, width=1920, height=1080, primary=False),
    ]


def test_normalized_mapping_covers_full_pixel_bounds() -> None:
    monitor = Monitor(index=1, left=0, top=0, width=1920, height=1080, primary=True)
    assert monitor.from_normalized(0, 0) == (0, 0)
    assert monitor.from_normalized(1000, 1000) == (1919, 1079)
    assert monitor.from_normalized(500, 500) == (960, 540)
    assert normalized_to_pixel(monitor, 250, 750) == (480, 809)
    assert monitor.contains(0, 0)
    assert monitor.contains(1919, 1079)
    assert not monitor.contains(1920, 0)
    assert not monitor.contains(-1, 0)


def test_normalized_mapping_on_negative_origin_monitor() -> None:
    monitor = Monitor(index=2, left=-1920, top=-200, width=1920, height=1080)
    assert monitor.from_normalized(0, 0) == (-1920, -200)
    assert monitor.from_normalized(1000, 1000) == (-1, 879)
    assert monitor.from_normalized(500, 500) == (-960, 340)
    assert monitor.contains(-1920, -200)
    assert monitor.contains(-1, 879)


@pytest.mark.parametrize("x", [-0.1, 1000.1, math.nan, math.inf, True, "5", None])
def test_monitor_mapping_rejects_invalid_coordinates(x: object) -> None:
    monitor = Monitor(index=1, left=0, top=0, width=100, height=100, primary=True)
    with pytest.raises(ClickValidationError):
        monitor.from_normalized(x, 0)  # type: ignore[arg-type]


def test_click_request_defaults_and_validation() -> None:
    request = ClickRequest.from_mapping({"x": 10, "y": 20.5})
    assert request == ClickRequest(x=10.0, y=20.5, button="left", clicks=1)
    double = ClickRequest.from_mapping({"x": 0, "y": 1000, "button": "right", "clicks": 2})
    assert double.button == "right" and double.clicks == 2

    bad_payloads = [
        {},
        {"x": 1},
        {"x": 1, "y": 2, "extra": 3},
        {"x": -1, "y": 2},
        {"x": 1, "y": 1001},
        {"x": True, "y": 2},
        {"x": 1, "y": 2, "button": "back"},
        {"x": 1, "y": 2, "clicks": 0},
        {"x": 1, "y": 2, "clicks": 3},
        {"x": 1, "y": 2, "clicks": 1.0},
    ]
    for payload in bad_payloads:
        with pytest.raises(ClickValidationError):
            ClickRequest.from_mapping(payload)


def test_input_controller_uses_monitor_under_cursor_and_records_click() -> None:
    backend = FakeInputBackend(position=(2100, 300))
    controller = InputController(_monitors(), backend=backend, settle_seconds=0.03)

    assert controller.locate_monitor().index == 2
    request = ClickRequest.from_mapping({"x": 500, "y": 500, "button": "right", "clicks": 2})
    outcome = controller.click_normalized(request)

    assert outcome.monitor.index == 2
    assert (outcome.pixel_x, outcome.pixel_y) == (2880, 540)
    assert len(backend.clicks) == 1
    click = backend.clicks[0]
    assert (click.x, click.y, click.button, click.clicks, click.settle_seconds) == (
        2880,
        540,
        "right",
        2,
        0.03,
    )
    assert outcome.to_result() == {
        "clicked": True,
        "pixel": {"x": 2880, "y": 540},
        "normalized": {"x": 500.0, "y": 500.0},
        "button": "right",
        "clicks": 2,
        "monitor": 2,
    }


def test_input_controller_falls_back_when_cursor_cannot_be_read() -> None:
    backend = FakeInputBackend(available=False)
    monitors = _monitors()
    primary, secondary = monitors
    controller = InputController(monitors, backend=backend)
    assert controller.locate_monitor() is primary
    assert controller.locate_monitor(fallback=secondary) is secondary


def test_input_controller_clamps_to_explicit_monitor() -> None:
    backend = FakeInputBackend(position=(0, 0))
    controller = InputController(_monitors(), backend=backend)
    request = ClickRequest(x=1000, y=1000)
    outcome = controller.click_normalized(request, monitor=_monitors()[0])
    assert (outcome.pixel_x, outcome.pixel_y) == (1919, 1079)


def _executor(
    backend: FakeInputBackend | None = None,
    provider=None,
) -> tuple[ToolExecutor, FakeInputBackend]:
    fake_backend = backend or FakeInputBackend(position=(100, 100))
    controller = InputController(_monitors(), backend=fake_backend, settle_seconds=0.03)
    return ToolExecutor(controller, monitor_provider=provider), fake_backend


async def test_tool_executes_once_per_call_id_even_on_replay() -> None:
    executor, backend = _executor()
    first = await executor.execute("call_1", "move_and_click", {"x": 250, "y": 750})
    assert first.is_error is False
    assert first.result["clicked"] is True
    assert first.result["pixel"] == {"x": 480, "y": 809}
    assert first.result["monitor"] == 1

    replay = await executor.execute("call_1", "move_and_click", {"x": 900, "y": 900, "button": "right"})
    assert replay is first
    assert len(backend.clicks) == 1
    assert (backend.clicks[0].x, backend.clicks[0].y) == (480, 809)
    assert executor.cached("call_1") is first


async def test_tool_validation_and_unknown_tool_errors_are_reported_without_clicking() -> None:
    executor, backend = _executor()
    unknown = await executor.execute("call_2", "delete_everything", {})
    assert unknown.is_error is True
    assert unknown.result == {
        "ok": False,
        "error": {"code": "unknown_tool", "message": "unknown tool: delete_everything"},
    }

    invalid = await executor.execute("call_3", "move_and_click", {"x": 2000, "y": 10})
    assert invalid.is_error is True
    assert invalid.result["error"]["code"] == "invalid_arguments"
    assert "between 0 and 1000" in invalid.result["error"]["message"]

    not_object = await executor.execute("call_4", "move_and_click", None)
    assert not_object.is_error is True
    assert not_object.result["error"]["code"] == "invalid_arguments"
    assert backend.clicks == []


async def test_tool_requires_call_id() -> None:
    executor, _backend = _executor()
    with pytest.raises(ProtocolError):
        await executor.execute("  ", "move_and_click", {"x": 1, "y": 1})


async def test_tool_reports_unavailable_input_as_error_result() -> None:
    executor, backend = _executor(FakeInputBackend(available=False))
    result = await executor.execute("call_5", "move_and_click", {"x": 100, "y": 100})
    assert result.is_error is True
    assert result.result["error"]["code"] == "input_unavailable"
    assert "unavailable" in result.result["error"]["message"]
    assert backend.clicks == []


async def test_tool_targets_the_last_streamed_monitor_not_the_current_cursor_monitor() -> None:
    secondary = _monitors()[1]
    executor, backend = _executor(provider=lambda: secondary)
    result = await executor.execute("call_6", "move_and_click", {"x": 500, "y": 500})
    assert result.is_error is False
    assert result.result["monitor"] == 2
    assert result.result["pixel"] == {"x": 2880, "y": 540}
    assert backend.position_xy == (100, 100)


def test_parse_function_call_validates_shape() -> None:
    def event(**data: object):
        return parse_server_event(
            '{"event_type":"function_call","call_id":"call_1","name":"move_and_click",'
            '"arguments":{"x":10,"y":20}}',
            max_bytes=10_000,
        ) if not data else parse_server_event(
            __import__("json").dumps({"event_type": "function_call", **data}), max_bytes=10_000
        )

    call = parse_function_call(event())
    assert call.call_id == "call_1"
    assert call.name == "move_and_click"
    assert call.arguments == {"x": 10, "y": 20}

    no_args = parse_function_call(event(call_id="c", name="move_and_click"))
    assert no_args.arguments == {}
    empty_args = parse_function_call(event(call_id="c", name="move_and_click", arguments=None))
    assert empty_args.arguments == {}

    with pytest.raises(ProtocolError, match="call_id"):
        parse_function_call(event(name="move_and_click", arguments={}))
    with pytest.raises(ProtocolError, match="name"):
        parse_function_call(event(call_id="c", arguments={}))
    with pytest.raises(ProtocolError, match="JSON object"):
        parse_function_call(event(call_id="c", name="move_and_click", arguments=[1, 2]))


def test_tool_declaration_matches_live_interactions_json_schema() -> None:
    assert MOVE_AND_CLICK_TOOL["type"] == "function"
    assert MOVE_AND_CLICK_TOOL["name"] == "move_and_click"
    parameters = MOVE_AND_CLICK_TOOL["parameters"]
    assert parameters["type"] == "object"
    assert set(parameters["required"]) == {"x", "y"}
    assert set(parameters["properties"]) == {"x", "y", "button", "clicks"}
    assert parameters["properties"]["x"]["type"] == "number"
    assert parameters["properties"]["x"]["minimum"] == 0
    assert parameters["properties"]["x"]["maximum"] == 1000
    assert parameters["properties"]["button"]["enum"] == ["left", "right", "middle"]
    assert parameters["properties"]["clicks"]["enum"] == [1, 2]
    assert parameters["additionalProperties"] is False
