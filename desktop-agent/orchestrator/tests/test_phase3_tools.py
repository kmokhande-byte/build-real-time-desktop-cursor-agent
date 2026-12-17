from __future__ import annotations

import copy
import time
from typing import Any

import pytest

from cursor_agent.actions import ActionError, SystemActionBackend, WindowSnapshot
from cursor_agent.input_control import InputController, Monitor
from cursor_agent.tools import ToolExecutor

from helpers import FakeInputBackend


class FakeActionBackend:
    def __init__(self) -> None:
        self.operations: list[tuple[str, Any]] = []
        self.hotkeys: list[list[str]] = []
        self.clipboard: str | None = None
        self.foreground: WindowSnapshot | None = WindowSnapshot(title="Notes - Editor", app="editor")
        self.foreground_provider: Any = None
        self.focus_result: dict[str, Any] = {
            "action": "focused",
            "window": {"title": "Notes - Editor", "app": "editor"},
        }
        self.error: ActionError | None = None

    def hotkey(self, keys: Any) -> None:
        if self.error is not None:
            raise self.error
        normalized = list(keys)
        self.hotkeys.append(normalized)
        self.operations.append(("hotkey", normalized))

    def set_clipboard(self, text: str) -> None:
        if self.error is not None:
            raise self.error
        self.clipboard = text
        self.operations.append(("clipboard_set", text))

    def get_clipboard(self) -> str:
        return self.clipboard or ""

    def foreground_window(self) -> WindowSnapshot | None:
        if callable(self.foreground_provider):
            return self.foreground_provider()
        return self.foreground

    def focus_or_launch(self, app_name: str) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        self.operations.append(("focus_or_launch", app_name))
        return copy.deepcopy(self.focus_result)


def _executor(**kwargs: Any) -> tuple[ToolExecutor, FakeInputBackend, FakeActionBackend, list[float]]:
    input_backend = FakeInputBackend()
    controller = InputController(
        [Monitor(index=1, left=0, top=0, width=1000, height=1000, primary=True)],
        backend=input_backend,
        settle_seconds=0.0,
    )
    actions = FakeActionBackend()
    sleeps: list[float] = []
    kwargs.setdefault("action_backend", actions)
    kwargs.setdefault("sleep", sleeps.append)
    executor = ToolExecutor(controller, **kwargs)
    return executor, input_backend, actions, sleeps


async def test_new_tools_are_registered_and_declared() -> None:
    executor, _, _, _ = _executor()
    names = [tool["name"] for tool in executor.declarations]
    assert names == [
        "move_and_click",
        "press_hotkey",
        "clipboard_paste",
        "focus_or_launch",
        "execute_batch",
        "request_approval",
    ]
    with_annotation, _, _, _ = _executor(annotation_sink=lambda *args: None)
    names = [tool["name"] for tool in with_annotation.declarations]
    assert names == [
        "move_and_click",
        "press_hotkey",
        "clipboard_paste",
        "focus_or_launch",
        "annotate_screen",
        "execute_batch",
        "request_approval",
    ]
    for spec in executor.declarations:
        assert spec["type"] == "function"
        assert spec["parameters"]["additionalProperties"] is False


async def test_press_hotkey_success_and_validation() -> None:
    executor, _, actions, _ = _executor()
    result = await executor.execute("call_hotkey", "press_hotkey", {"keys": ["Control", "Shift", "t"]})
    assert result.is_error is False
    assert result.result == {"ok": True, "pressed": ["ctrl", "shift", "t"]}
    assert actions.hotkeys == [["ctrl", "shift", "t"]]

    for bad_args in (
        {},
        {"keys": []},
        {"keys": ["ctrl", "ctrl", "alt", "shift", "x"]},
        {"keys": ["ctrl", "bogus"]},
        {"keys": "ctrl+c"},
        {"keys": ["ctrl", "c"], "extra": 1},
    ):
        bad = await executor.execute(f"bad_{len(bad_args)}", "press_hotkey", bad_args)
        assert bad.is_error is True
        assert bad.result["error"]["code"] == "invalid_arguments"
    assert len(actions.hotkeys) == 1


async def test_press_hotkey_maps_action_errors() -> None:
    executor, _, actions, _ = _executor()
    actions.error = ActionError("keyboard unavailable", code="input_unavailable")
    result = await executor.execute("call_err", "press_hotkey", {"keys": ["ctrl", "c"]})
    assert result.is_error is True
    assert result.result["error"]["code"] == "input_unavailable"


async def test_clipboard_paste_sets_clipboard_then_sends_paste_shortcut() -> None:
    executor, _, actions, sleeps = _executor()
    result = await executor.execute("call_paste", "clipboard_paste", {"text": "hello café"})
    assert result.is_error is False
    assert result.result["pasted"] is True
    assert result.result["chars"] == len("hello café")
    assert actions.operations == [("clipboard_set", "hello café"), ("hotkey", ["ctrl", "v"])]
    assert sleeps == [0.03]

    bad = await executor.execute("call_empty", "clipboard_paste", {"text": ""})
    assert bad.is_error is True and bad.result["error"]["code"] == "invalid_arguments"
    too_long = await executor.execute("call_long", "clipboard_paste", {"text": "x" * 8001})
    assert too_long.is_error is True and too_long.result["error"]["code"] == "invalid_arguments"
    not_string = await executor.execute("call_num", "clipboard_paste", {"text": 5})
    assert not_string.is_error is True


async def test_clipboard_paste_clipboard_error_maps_code() -> None:
    executor, _, actions, _ = _executor()
    actions.error = ActionError("no clipboard tool", code="clipboard_unavailable")
    result = await executor.execute("call_clip_err", "clipboard_paste", {"text": "hi"})
    assert result.is_error is True
    assert result.result["error"]["code"] == "clipboard_unavailable"


async def test_focus_or_launch_returns_backend_outcome() -> None:
    executor, _, actions, _ = _executor()
    focused = await executor.execute("call_focus", "focus_or_launch", {"app_name": " editor "})
    assert focused.is_error is False
    assert focused.result["action"] == "focused"
    assert focused.result["window"]["app"] == "editor"
    assert actions.operations == [("focus_or_launch", "editor")]

    actions.focus_result = {"action": "launched", "app": "calc", "pid": 4242}
    launched = await executor.execute("call_launch", "focus_or_launch", {"app_name": "calc"})
    assert launched.result == {"ok": True, "action": "launched", "app": "calc", "pid": 4242}

    actions.error = ActionError("no open window or executable matches 'zzz'", code="app_not_found")
    missing = await executor.execute("call_missing", "focus_or_launch", {"app_name": "zzz"})
    assert missing.is_error is True
    assert missing.result["error"]["code"] == "app_not_found"

    for bad_args in ({}, {"app_name": ""}, {"app_name": "   "}, {"app_name": 3}, {"app": "x"}):
        bad = await executor.execute(f"bad_focus_{hash(str(bad_args))}", "focus_or_launch", bad_args)
        assert bad.is_error is True
        assert bad.result["error"]["code"] == "invalid_arguments"


async def test_batch_runs_steps_in_order_with_default_settle() -> None:
    executor, backend, actions, sleeps = _executor()
    result = await executor.execute(
        "call_batch",
        "execute_batch",
        {
            "expected_window": "editor",
            "actions": [
                {"action": "press_hotkey", "arguments": {"keys": ["ctrl", "a"]}},
                {"action": "clipboard_paste", "arguments": {"text": "abc"}},
                {"action": "move_and_click", "arguments": {"x": 500, "y": 500}},
                {"action": "press_hotkey", "arguments": {"keys": ["ctrl", "v"]}},
                {"action": "focus_or_launch", "arguments": {"app_name": "editor"}},
            ],
        },
    )
    assert result.is_error is False
    assert result.result["ok"] is True
    assert result.result["completed"] == 5
    assert result.result["total"] == 5
    assert [step["index"] for step in result.result["steps"]] == [1, 2, 3, 4, 5]
    assert [step["action"] for step in result.result["steps"]] == [
        "press_hotkey",
        "clipboard_paste",
        "move_and_click",
        "press_hotkey",
        "focus_or_launch",
    ]
    assert all(step["ok"] for step in result.result["steps"])
    assert len(backend.clicks) == 1
    assert actions.hotkeys == [["ctrl", "a"], ["ctrl", "v"], ["ctrl", "v"]]
    assert actions.clipboard == "abc"
    # Four inter-step gaps plus clipboard_paste's own 30 ms clipboard settle.
    assert sleeps == [0.03, 0.03, 0.03, 0.03, 0.03]


async def test_batch_custom_settle_and_step_latency() -> None:
    executor, _, _, sleeps = _executor()
    result = await executor.execute(
        "call_latency",
        "execute_batch",
        {
            "settle_ms": 0,
            "actions": [
                {"action": "press_hotkey", "arguments": {"keys": ["ctrl", "a"]}},
                {"action": "move_and_click", "arguments": {"x": 100, "y": 200}},
                {"action": "press_hotkey", "arguments": {"keys": ["ctrl", "c"]}},
            ],
        },
    )
    assert result.is_error is False
    assert sleeps == []
    for step in result.result["steps"]:
        assert step["elapsed_ms"] < 20.0, step


async def test_batch_kill_switch_aborts_before_next_step() -> None:
    aborted = {"flag": False}
    executor, backend, actions, _ = _executor(is_aborted=lambda: aborted["flag"])
    original = actions.hotkey
    calls = {"count": 0}

    def hotkey_and_abort_after_first(keys: Any) -> None:
        original(keys)
        calls["count"] += 1
        if calls["count"] == 1:
            aborted["flag"] = True

    actions.hotkey = hotkey_and_abort_after_first  # type: ignore[method-assign]
    result = await executor.execute(
        "call_abort",
        "execute_batch",
        {
            "settle_ms": 0,
            "actions": [
                {"action": "press_hotkey", "arguments": {"keys": ["ctrl", "a"]}},
                {"action": "move_and_click", "arguments": {"x": 100, "y": 100}},
                {"action": "press_hotkey", "arguments": {"keys": ["ctrl", "c"]}},
            ],
        },
    )
    assert result.is_error is True
    assert result.result["ok"] is False
    assert result.result["completed"] == 1
    assert result.result["error"]["code"] == "aborted"
    assert len(result.result["steps"]) == 1
    assert backend.clicks == []
    assert actions.hotkeys == [["ctrl", "a"]]


async def test_batch_kill_switch_set_before_start_runs_nothing() -> None:
    executor, backend, actions, sleeps = _executor(is_aborted=lambda: True)
    result = await executor.execute(
        "call_abort_start",
        "execute_batch",
        {"actions": [{"action": "move_and_click", "arguments": {"x": 10, "y": 10}}]},
    )
    assert result.is_error is True
    assert result.result["error"]["code"] == "aborted"
    assert backend.clicks == [] and actions.operations == [] and sleeps == []


async def test_batch_expected_window_mismatch_aborts_before_first_step() -> None:
    executor, backend, actions, _ = _executor()
    result = await executor.execute(
        "call_window_mismatch",
        "execute_batch",
        {
            "expected_window": "spreadsheet",
            "actions": [{"action": "press_hotkey", "arguments": {"keys": ["ctrl", "a"]}}],
        },
    )
    assert result.is_error is True
    assert result.result["error"]["code"] == "window_changed"
    assert result.result["completed"] == 0
    assert actions.operations == []


async def test_batch_expected_window_checked_before_each_step() -> None:
    snapshots = iter(
        [
            WindowSnapshot(title="Notes - Editor", app="editor"),
            WindowSnapshot(title="Notes - Editor", app="editor"),
            WindowSnapshot(title="Terminal", app="terminal"),
        ]
    )
    executor, backend, actions, _ = _executor(
        foreground_provider=lambda: next(snapshots, WindowSnapshot(title="Terminal", app="terminal"))
    )
    result = await executor.execute(
        "call_window_change",
        "execute_batch",
        {
            "expected_window": "editor",
            "settle_ms": 0,
            "actions": [
                {"action": "press_hotkey", "arguments": {"keys": ["ctrl", "a"]}},
                {"action": "move_and_click", "arguments": {"x": 100, "y": 100}},
                {"action": "press_hotkey", "arguments": {"keys": ["ctrl", "c"]}},
            ],
        },
    )
    assert result.is_error is True
    assert result.result["error"]["code"] == "window_changed"
    assert result.result["completed"] == 1
    assert len(result.result["steps"]) == 1
    assert backend.clicks == []
    assert actions.hotkeys == [["ctrl", "a"]]


async def test_batch_expected_window_without_foreground_provider_aborts() -> None:
    executor, _, actions, _ = _executor()
    executor._actions.foreground_window = lambda: None  # type: ignore[method-assign]
    result = await executor.execute(
        "call_no_guard",
        "execute_batch",
        {
            "expected_window": "editor",
            "actions": [{"action": "press_hotkey", "arguments": {"keys": ["ctrl", "a"]}}],
        },
    )
    assert result.is_error is True
    assert result.result["error"]["code"] == "window_guard_unavailable"
    assert actions.operations == []


async def test_batch_step_failure_stops_remaining_steps() -> None:
    executor, backend, actions, _ = _executor()
    executor._actions.hotkey = lambda keys: (_ for _ in ()).throw(ActionError("boom", code="input_unavailable"))  # type: ignore[method-assign]
    result = await executor.execute(
        "call_step_fail",
        "execute_batch",
        {
            "settle_ms": 0,
            "actions": [
                {"action": "press_hotkey", "arguments": {"keys": ["ctrl", "a"]}},
                {"action": "move_and_click", "arguments": {"x": 10, "y": 10}},
            ],
        },
    )
    assert result.is_error is True
    assert result.result["error"]["code"] == "step_failed"
    assert result.result["completed"] == 0
    first = result.result["steps"][0]
    assert first["ok"] is False
    assert first["result"]["error"]["code"] == "input_unavailable"
    assert backend.clicks == []


async def test_batch_validates_every_step_before_running_any() -> None:
    executor, backend, actions, _ = _executor()
    result = await executor.execute(
        "call_invalid_step",
        "execute_batch",
        {
            "actions": [
                {"action": "press_hotkey", "arguments": {"keys": ["ctrl", "a"]}},
                {"action": "move_and_click", "arguments": {"x": 99999, "y": 1}},
            ]
        },
    )
    assert result.is_error is True
    assert result.result["error"]["code"] == "invalid_arguments"
    assert actions.operations == []
    assert backend.clicks == []


async def test_batch_input_validation_limits() -> None:
    executor, _, _, _ = _executor(batch_max_actions=3)
    base_action = {"action": "press_hotkey", "arguments": {"keys": ["ctrl", "a"]}}
    for args in (
        {"actions": []},
        {"actions": [base_action] * 4},
        {"actions": [{"action": "execute_batch", "arguments": {"actions": [base_action]}}]},
        {"actions": [{"action": "unknown_tool"}]},
        {"actions": [{"action": "annotate_screen", "arguments": {"x": 1, "y": 1, "shape": "ring"}}]},
        {"actions": [{"action": "press_hotkey"}], "settle_ms": -1},
        {"actions": [base_action], "expected_window": "   "},
        {"actions": [base_action], "extra": True},
        {"actions": "nope"},
    ):
        result = await executor.execute(f"bad_batch_{hash(str(args))}", "execute_batch", args)
        assert result.is_error is True
        assert result.result["error"]["code"] == "invalid_arguments", args


async def test_batch_supports_annotate_with_overlay() -> None:
    annotations: list[tuple[int, int, str, str]] = []
    executor, _, _, _ = _executor(annotation_sink=lambda *args: annotations.append(args))
    result = await executor.execute(
        "call_annotate_batch",
        "execute_batch",
        {
            "settle_ms": 0,
            "actions": [
                {"action": "annotate_screen", "arguments": {"x": 500, "y": 500, "shape": "ring", "label": "OK"}},
            ],
        },
    )
    assert result.is_error is False
    assert annotations == [(500, 500, "ring", "OK")]


async def test_single_tool_reports_aborted() -> None:
    executor, backend, actions, _ = _executor(is_aborted=lambda: True)
    result = await executor.execute("call_single_abort", "press_hotkey", {"keys": ["ctrl", "c"]})
    assert result.is_error is True
    assert result.result["error"]["code"] == "aborted"
    assert actions.operations == []


def test_system_action_backend_focus_falls_back_to_launch() -> None:
    launched: list[list[str]] = []
    backend = SystemActionBackend(
        platform="linux",
        which=lambda name: "/usr/bin/firefox" if name == "firefox" else None,
        launcher=lambda command: (launched.append(command), 9876)[1],
    )
    # Force the native path off so the test exercises the platform fallback only.
    backend._native_probed = True
    backend._native = None
    backend._fallback_focus = lambda query: None  # type: ignore[method-assign]
    assert backend.focus_or_launch("firefox") == {"action": "launched", "app": "firefox", "pid": 9876}
    assert launched == [["/usr/bin/firefox"]]
    with pytest.raises(ActionError) as excinfo:
        backend.focus_or_launch("does-not-exist")
    assert excinfo.value.code == "app_not_found"


async def test_batch_five_steps_under_twenty_ms_with_fake_hardware() -> None:
    executor, _, _, _ = _executor()
    steps = [{"action": "press_hotkey", "arguments": {"keys": ["ctrl", "a"]}} for _ in range(5)]
    started = time.perf_counter()
    result = await executor.execute("call_fast", "execute_batch", {"actions": steps, "settle_ms": 0})
    total_ms = (time.perf_counter() - started) * 1000.0
    assert result.is_error is False
    assert result.result["completed"] == 5
    assert all(step["elapsed_ms"] < 20.0 for step in result.result["steps"])
    assert total_ms < 200.0
