"""Tool declarations, validation, idempotent execution, and result formatting."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .actions import (
    ActionBackend,
    ActionError,
    SystemActionBackend,
    WindowSnapshot,
    validate_hotkey_keys,
)
from .input_control import (
    ClickOutcome,
    ClickRequest,
    ClickValidationError,
    InputController,
    InputUnavailableError,
    Monitor,
    _coordinate,
)
from .protocol import ProtocolError, ServerEvent, ServerEventType
from .approval_gate import ApprovalDeniedError, SensitiveActionGate, summarize_arguments

logger = logging.getLogger(__name__)

MOVE_AND_CLICK_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "move_and_click",
    "description": (
        "Move the visible mouse cursor to a point on the monitor frame you last saw and click it. "
        "Coordinates are normalized 0-1000 within that monitor: x=0 is the left edge, x=1000 the right edge, "
        "y=0 is the top edge, y=1000 the bottom edge. Aim for the center of the target. "
        "Use this for any request to click, open, select, or press something on screen. "
        "One call performs one point's click sequence."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "x": {
                "type": "number",
                "minimum": 0,
                "maximum": 1000,
                "description": "Horizontal position from left (0) to right (1000).",
            },
            "y": {
                "type": "number",
                "minimum": 0,
                "maximum": 1000,
                "description": "Vertical position from top (0) to bottom (1000).",
            },
            "button": {
                "type": "string",
                "enum": ["left", "right", "middle"],
                "description": "Mouse button; default left.",
            },
            "clicks": {
                "type": "integer",
                "enum": [1, 2],
                "description": "1 for a single click, 2 for a double click; default 1.",
            },
        },
        "required": ["x", "y"],
        "additionalProperties": False,
    },
}

ANNOTATE_SCREEN_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "annotate_screen",
    "description": (
        "Show a temporary highlight ring (or arrow) and short label on the overlay at a point on the "
        "monitor frame you last saw. Coordinates are normalized 0-1000 within that monitor. "
        "Use it to point the user at something before or while explaining it."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "x": {
                "type": "number",
                "minimum": 0,
                "maximum": 1000,
                "description": "Horizontal position from left (0) to right (1000).",
            },
            "y": {
                "type": "number",
                "minimum": 0,
                "maximum": 1000,
                "description": "Vertical position from top (0) to bottom (1000).",
            },
            "shape": {
                "type": "string",
                "enum": ["ring", "arrow"],
                "description": "Highlight shape; default ring.",
            },
            "label": {
                "type": "string",
                "maxLength": 80,
                "description": "Optional short caption shown next to the highlight.",
            },
        },
        "required": ["x", "y"],
        "additionalProperties": False,
    },
}

PRESS_HOTKEY_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "press_hotkey",
    "description": (
        "Press a keyboard shortcut on the foreground window. Keys are pressed in order and released in "
        "reverse order, e.g. [\"ctrl\", \"c\"] or [\"ctrl\", \"shift\", \"t\"]. Use after focusing the target window."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "keys": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 4,
                "description": "Modifier(s) then key, such as [\"ctrl\", \"l\"].",
            }
        },
        "required": ["keys"],
        "additionalProperties": False,
    },
}

CLIPBOARD_PASTE_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "clipboard_paste",
    "description": (
        "Copy text to the system clipboard and paste it into the focused field with the paste shortcut "
        "(Ctrl+V, or Cmd+V on macOS). Use this for typing long or unicode text instead of per-key typing."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "text": {
                "type": "string",
                "minLength": 1,
                "maxLength": 8000,
                "description": "Exact text to paste.",
            }
        },
        "required": ["text"],
        "additionalProperties": False,
    },
}

FOCUS_OR_LAUNCH_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "focus_or_launch",
    "description": (
        "Bring an existing window matching app_name (application or window title) to the foreground, "
        "or launch that application if no matching window is open."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "app_name": {
                "type": "string",
                "minLength": 1,
                "maxLength": 120,
                "description": "Application name, executable name, or part of a window title.",
            }
        },
        "required": ["app_name"],
        "additionalProperties": False,
    },
}

REQUEST_APPROVAL_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "request_approval",
    "description": (
        "Ask the human to approve a sensitive step before you attempt it, e.g. before sending a message, "
        "deleting data, or paying. The approval prompt shows action_summary; the next tool call that the "
        "gate would pause can then be approved quickly. Returns whether the responder approved."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action_summary": {
                "type": "string",
                "minLength": 1,
                "maxLength": 200,
                "description": "One line describing the action, e.g. 'Send the composed reply in Gmail'.",
            }
        },
        "required": ["action_summary"],
        "additionalProperties": False,
    },
}

BATCH_ACTIONS = ("move_and_click", "press_hotkey", "clipboard_paste", "focus_or_launch", "annotate_screen")

EXECUTE_BATCH_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "execute_batch",
    "description": (
        "Run 1 to 5 ordered micro-steps as one speculative batch. Each step is checked against the kill "
        "switch and, when expected_window is set, the foreground window before it runs; a mismatch, "
        "an aborted step, or a failed step stops the remaining steps immediately. Steps are validated "
        "together first. Use this for short click/hotkey/paste sequences, not for unrelated actions."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "expected_window": {
                "type": "string",
                "maxLength": 120,
                "description": "Application name or window title that must stay in the foreground.",
            },
            "settle_ms": {
                "type": "integer",
                "minimum": 0,
                "maximum": 1000,
                "description": "Delay between steps in milliseconds; default 30.",
            },
            "actions": {
                "type": "array",
                "minItems": 1,
                "maxItems": 5,
                "items": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": list(BATCH_ACTIONS),
                            "description": "Tool name to run for this step.",
                        },
                        "arguments": {
                            "type": "object",
                            "description": "Arguments for that tool.",
                        },
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["actions"],
        "additionalProperties": False,
    },
}

TOOL_DECLARATIONS: list[dict[str, Any]] = [MOVE_AND_CLICK_TOOL]
ANNOTATION_SHAPES = ("ring", "arrow")
MAX_BATCH_ACTIONS = 5


@dataclass(frozen=True, slots=True)
class AnnotateRequest:
    x: float
    y: float
    shape: str = "ring"
    label: str = ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> AnnotateRequest:
        if not isinstance(raw, Mapping):
            raise ClickValidationError("arguments must be a JSON object")
        unknown = set(raw) - {"x", "y", "shape", "label"}
        if unknown:
            raise ClickValidationError(f"unknown arguments: {', '.join(sorted(unknown))}")
        if "x" not in raw or "y" not in raw:
            raise ClickValidationError("x and y are required")
        x = _coordinate("x", raw["x"])
        y = _coordinate("y", raw["y"])
        shape = raw.get("shape", "ring")
        if shape not in ANNOTATION_SHAPES:
            raise ClickValidationError(f"shape must be one of {', '.join(ANNOTATION_SHAPES)}")
        label = raw.get("label", "")
        if not isinstance(label, str):
            raise ClickValidationError("label must be a string")
        label = label.strip()
        if len(label) > 80:
            raise ClickValidationError("label must be 80 characters or fewer")
        return cls(x=x, y=y, shape=shape, label=label)


@dataclass(frozen=True, slots=True)
class HotkeyRequest:
    keys: tuple[str, ...]

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> HotkeyRequest:
        if not isinstance(raw, Mapping):
            raise ClickValidationError("arguments must be a JSON object")
        unknown = set(raw) - {"keys"}
        if unknown:
            raise ClickValidationError(f"unknown arguments: {', '.join(sorted(unknown))}")
        if "keys" not in raw:
            raise ClickValidationError("keys is required")
        try:
            keys = validate_hotkey_keys(raw["keys"])
        except ValueError as exc:
            raise ClickValidationError(str(exc)) from exc
        return cls(keys=tuple(keys))


@dataclass(frozen=True, slots=True)
class ClipboardPasteRequest:
    text: str

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ClipboardPasteRequest:
        if not isinstance(raw, Mapping):
            raise ClickValidationError("arguments must be a JSON object")
        unknown = set(raw) - {"text"}
        if unknown:
            raise ClickValidationError(f"unknown arguments: {', '.join(sorted(unknown))}")
        if "text" not in raw:
            raise ClickValidationError("text is required")
        text = raw["text"]
        if not isinstance(text, str):
            raise ClickValidationError("text must be a string")
        if not text:
            raise ClickValidationError("text must not be empty")
        if len(text) > 8_000:
            raise ClickValidationError("text must be 8000 characters or fewer")
        return cls(text=text)


@dataclass(frozen=True, slots=True)
class FocusOrLaunchRequest:
    app_name: str

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> FocusOrLaunchRequest:
        if not isinstance(raw, Mapping):
            raise ClickValidationError("arguments must be a JSON object")
        unknown = set(raw) - {"app_name"}
        if unknown:
            raise ClickValidationError(f"unknown arguments: {', '.join(sorted(unknown))}")
        if "app_name" not in raw:
            raise ClickValidationError("app_name is required")
        name = raw["app_name"]
        if not isinstance(name, str):
            raise ClickValidationError("app_name must be a string")
        name = name.strip()
        if not name:
            raise ClickValidationError("app_name must not be empty")
        if len(name) > 120:
            raise ClickValidationError("app_name must be 120 characters or fewer")
        return cls(app_name=name)


@dataclass(frozen=True, slots=True)
class BatchAction:
    action: str
    arguments: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class BatchRequest:
    actions: tuple[BatchAction, ...]
    expected_window: str | None = None
    settle_seconds: float | None = None

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, Any],
        *,
        max_actions: int = MAX_BATCH_ACTIONS,
        annotation_available: bool = True,
    ) -> BatchRequest:
        if not isinstance(raw, Mapping):
            raise ClickValidationError("arguments must be a JSON object")
        unknown = set(raw) - {"actions", "expected_window", "settle_ms"}
        if unknown:
            raise ClickValidationError(f"unknown arguments: {', '.join(sorted(unknown))}")
        if "actions" not in raw:
            raise ClickValidationError("actions is required")
        actions_raw = raw["actions"]
        if not isinstance(actions_raw, list) or not actions_raw:
            raise ClickValidationError("actions must be a non-empty array")
        if len(actions_raw) > max_actions:
            raise ClickValidationError(f"actions must contain at most {max_actions} steps")
        actions: list[BatchAction] = []
        for index, item in enumerate(actions_raw):
            if not isinstance(item, Mapping):
                raise ClickValidationError(f"action {index + 1} must be a JSON object")
            extra = set(item) - {"action", "arguments"}
            if extra:
                raise ClickValidationError(f"action {index + 1} has unknown fields: {', '.join(sorted(extra))}")
            name = item.get("action")
            if not isinstance(name, str) or name not in BATCH_ACTIONS:
                raise ClickValidationError(
                    f"action {index + 1} must be one of {', '.join(BATCH_ACTIONS)}"
                )
            if name == "annotate_screen" and not annotation_available:
                raise ClickValidationError(f"action {index + 1}: annotate_screen requires the overlay")
            arguments = item.get("arguments", {})
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, Mapping):
                raise ClickValidationError(f"action {index + 1} arguments must be a JSON object")
            actions.append(BatchAction(action=name, arguments=dict(arguments)))
        expected = raw.get("expected_window")
        expected_window: str | None = None
        if expected is not None:
            if not isinstance(expected, str) or not expected.strip():
                raise ClickValidationError("expected_window must be a non-empty string")
            expected_window = expected.strip()
            if len(expected_window) > 120:
                raise ClickValidationError("expected_window must be 120 characters or fewer")
        settle_seconds: float | None = None
        if "settle_ms" in raw and raw["settle_ms"] is not None:
            settle_ms = raw["settle_ms"]
            if isinstance(settle_ms, bool) or not isinstance(settle_ms, (int, float)):
                raise ClickValidationError("settle_ms must be a number")
            if settle_ms < 0 or settle_ms > 1000:
                raise ClickValidationError("settle_ms must be between 0 and 1000")
            settle_seconds = float(settle_ms) / 1000.0
        return cls(actions=tuple(actions), expected_window=expected_window, settle_seconds=settle_seconds)


@dataclass(frozen=True, slots=True)
class _ToolSpec:
    name: str
    declaration: dict[str, Any]
    parse: Callable[[Mapping[str, Any]], Any]
    run: Callable[[Any], ToolResult]


@dataclass(frozen=True, slots=True)
class FunctionCall:
    call_id: str
    name: str
    arguments: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class ToolResult:
    call_id: str
    name: str
    result: dict[str, Any]
    is_error: bool


def _error_result(call_id: str, name: str, code: str, message: str) -> ToolResult:
    return ToolResult(
        call_id=call_id,
        name=name,
        result={"ok": False, "error": {"code": code, "message": message}},
        is_error=True,
    )


def parse_function_call(event: ServerEvent) -> FunctionCall:
    """Extract call_id, name, and arguments from a function_call server event."""

    if event.event_type != ServerEventType.FUNCTION_CALL.value:
        raise ProtocolError("event is not a function_call")
    call_id = event.data.get("call_id")
    name = event.data.get("name")
    if not isinstance(call_id, str) or not call_id.strip():
        raise ProtocolError("function_call has no call_id")
    if not isinstance(name, str) or not name.strip():
        raise ProtocolError("function_call has no name")
    arguments = event.data.get("arguments", {})
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, Mapping):
        raise ProtocolError("function_call arguments must be a JSON object")
    return FunctionCall(call_id=call_id.strip(), name=name.strip(), arguments=dict(arguments))


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    action_summary: str

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ApprovalRequest:
        if not isinstance(raw, Mapping):
            raise ClickValidationError("arguments must be a JSON object")
        unknown = set(raw) - {"action_summary"}
        if unknown:
            raise ClickValidationError(f"unknown arguments: {', '.join(sorted(unknown))}")
        summary = raw.get("action_summary")
        if not isinstance(summary, str) or not summary.strip():
            raise ClickValidationError("action_summary must be a non-empty string")
        if len(summary) > 200:
            raise ClickValidationError("action_summary must be 200 characters or fewer")
        return cls(action_summary=summary.strip())


class ToolExecutor:
    """Validate and run model tool calls once per call_id, caching the result for replays."""

    def __init__(
        self,
        input_controller: InputController,
        *,
        monitor_provider: Callable[[], Monitor | None] | None = None,
        cache_size: int = 512,
        annotation_sink: Callable[[int, int, str, str], None] | None = None,
        on_click: Callable[[ClickOutcome], None] | None = None,
        before_action: Callable[[], None] | None = None,
        after_action: Callable[[], None] | None = None,
        is_aborted: Callable[[], bool] | None = None,
        action_backend: ActionBackend | None = None,
        foreground_provider: Callable[[], WindowSnapshot | None] | None = None,
        batch_settle_seconds: float = 0.03,
        batch_max_actions: int = MAX_BATCH_ACTIONS,
        sleep: Callable[[float], None] = time.sleep,
        approval_gate: SensitiveActionGate | None = None,
    ) -> None:
        if cache_size < 1:
            raise ValueError("cache_size must be positive")
        if batch_settle_seconds < 0:
            raise ValueError("batch_settle_seconds must not be negative")
        if batch_max_actions < 1 or batch_max_actions > MAX_BATCH_ACTIONS:
            raise ValueError(f"batch_max_actions must be between 1 and {MAX_BATCH_ACTIONS}")
        self._input = input_controller
        self._monitor_provider = monitor_provider
        self._cache: OrderedDict[str, ToolResult] = OrderedDict()
        self._cache_size = cache_size
        self._annotation_sink = annotation_sink
        self._on_click = on_click
        self._before_action = before_action
        self._after_action = after_action
        self._is_aborted = is_aborted
        self._actions: ActionBackend = action_backend if action_backend is not None else SystemActionBackend()
        self._foreground_provider = foreground_provider
        self._batch_settle_seconds = batch_settle_seconds
        self._batch_max_actions = batch_max_actions
        self._sleep = sleep
        self._approval_gate = approval_gate
        self._registry: dict[str, _ToolSpec] = {}
        self._register_tools()

    def _register_tools(self) -> None:
        self._registry["move_and_click"] = _ToolSpec(
            name="move_and_click",
            declaration=MOVE_AND_CLICK_TOOL,
            parse=ClickRequest.from_mapping,
            run=self._execute_sync,
        )
        self._registry["press_hotkey"] = _ToolSpec(
            name="press_hotkey",
            declaration=PRESS_HOTKEY_TOOL,
            parse=HotkeyRequest.from_mapping,
            run=self._hotkey_sync,
        )
        self._registry["clipboard_paste"] = _ToolSpec(
            name="clipboard_paste",
            declaration=CLIPBOARD_PASTE_TOOL,
            parse=ClipboardPasteRequest.from_mapping,
            run=self._clipboard_paste_sync,
        )
        self._registry["focus_or_launch"] = _ToolSpec(
            name="focus_or_launch",
            declaration=FOCUS_OR_LAUNCH_TOOL,
            parse=FocusOrLaunchRequest.from_mapping,
            run=self._focus_or_launch_sync,
        )
        if self._annotation_sink is not None:
            self._registry["annotate_screen"] = _ToolSpec(
                name="annotate_screen",
                declaration=ANNOTATE_SCREEN_TOOL,
                parse=AnnotateRequest.from_mapping,
                run=self._annotate_sync,
            )
        self._registry["execute_batch"] = _ToolSpec(
            name="execute_batch",
            declaration=EXECUTE_BATCH_TOOL,
            parse=self._parse_batch,
            run=self._execute_batch_sync,
        )
        self._registry["request_approval"] = _ToolSpec(
            name="request_approval",
            declaration=REQUEST_APPROVAL_TOOL,
            parse=ApprovalRequest.from_mapping,
            run=self._request_approval_sync,
        )

    @property
    def declarations(self) -> list[dict[str, Any]]:
        return [spec.declaration for spec in self._registry.values()]

    @property
    def approval_gate(self) -> SensitiveActionGate | None:
        return self._approval_gate

    def _request_approval_sync(self, request: ApprovalRequest) -> dict[str, Any]:
        """Run in a worker when the session calls the sync path; the async path awaits directly."""

        gate = self._approval_gate
        if gate is None:
            return {"approved": False, "reason": "no approval responder configured"}
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            return {"approved": False, "reason": "request_approval requires the async tool path"}
        return {"approved": False, "reason": "request_approval requires the async tool path"}

    async def _request_approval_async(self, request: ApprovalRequest) -> dict[str, Any]:
        gate = self._approval_gate
        if gate is None:
            return {"approved": False, "reason": "no approval responder configured"}
        decision = await gate.review("request_approval", request.action_summary, self._foreground_snapshot())
        return {"approved": decision.approved, "reason": decision.message}

    def _approval_summary(self, name: str, parsed: object) -> str:
        arguments: Mapping[str, Any]
        if isinstance(parsed, BatchRequest):
            arguments = {"actions": [{"action": step.action, "arguments": dict(step.arguments)} for step in parsed.actions]}
        elif parsed is None:
            arguments = {}
        else:
            arguments = {
                key: value
                for key, value in getattr(parsed, "__dict__", {}).items()
            }
        return summarize_arguments(name, arguments)

    async def _review_approval(self, name: str, call_id: str, parsed: object) -> ToolResult | None:
        """Run the gate for a parsed request; return an error result when refused."""

        gate = self._approval_gate
        if gate is None:
            return None
        snapshot = self._foreground_snapshot()
        summary = self._approval_summary(name, parsed)
        try:
            decision = await gate.review(name, summary, snapshot)
        except ApprovalDeniedError as exc:
            return _error_result(call_id, name, "approval_denied", str(exc))
        if decision.approved:
            return None
        return _error_result(call_id, name, "approval_denied", decision.message)

    def cached(self, call_id: str) -> ToolResult | None:
        return self._cache.get(call_id)

    def _remember(self, result: ToolResult) -> ToolResult:
        self._cache[result.call_id] = result
        self._cache.move_to_end(result.call_id)
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)
        return result

    def _target_monitor(self) -> Monitor:
        monitor: Monitor | None = None
        if self._monitor_provider is not None:
            try:
                monitor = self._monitor_provider()
            except Exception:
                logger.debug("monitor provider failed", exc_info=True)
        if monitor is None:
            monitor = self.locate_monitor()
        return monitor

    def locate_monitor(self) -> Monitor:
        return self._input.locate_monitor()

    def _is_aborted_now(self) -> bool:
        if self._is_aborted is None:
            return False
        try:
            return bool(self._is_aborted())
        except Exception:
            logger.debug("is_aborted callback failed", exc_info=True)
            return False

    def _aborted_result(self, name: str) -> ToolResult:
        return _error_result("", name, "aborted", "aborted by kill switch")

    def _execute_sync(self, request: ClickRequest) -> ToolResult:
        if self._is_aborted_now():
            return self._aborted_result("move_and_click")
        monitor = self._target_monitor()
        try:
            outcome = self._input.click_normalized(request, monitor=monitor)
        except InputUnavailableError as exc:
            return _error_result("", "move_and_click", "input_unavailable", str(exc))
        except Exception as exc:
            logger.exception("move_and_click failed")
            return _error_result("", "move_and_click", "click_failed", f"cursor click failed ({type(exc).__name__})")
        if self._on_click is not None:
            try:
                self._on_click(outcome)
            except Exception:
                logger.debug("click callback failed", exc_info=True)
        return ToolResult(
            call_id="",
            name="move_and_click",
            result=outcome.to_result(),
            is_error=False,
        )

    def _annotate_sync(self, request: AnnotateRequest) -> ToolResult:
        if self._is_aborted_now():
            return self._aborted_result("annotate_screen")
        if self._annotation_sink is None:
            return _error_result("", "annotate_screen", "annotation_unavailable", "overlay is not running")
        monitor = self._target_monitor()
        pixel_x, pixel_y = monitor.from_normalized(request.x, request.y)
        try:
            self._annotation_sink(pixel_x, pixel_y, request.shape, request.label)
        except Exception as exc:
            logger.exception("annotate_screen failed")
            return _error_result("", "annotate_screen", "annotation_failed", f"annotation failed ({type(exc).__name__})")
        return ToolResult(
            call_id="",
            name="annotate_screen",
            result={
                "annotated": True,
                "pixel": {"x": pixel_x, "y": pixel_y},
                "shape": request.shape,
                "label": request.label,
                "monitor": monitor.index,
            },
            is_error=False,
        )

    def _hotkey_sync(self, request: HotkeyRequest) -> ToolResult:
        if self._is_aborted_now():
            return self._aborted_result("press_hotkey")
        try:
            self._actions.hotkey(request.keys)
        except ActionError as exc:
            return _error_result("", "press_hotkey", exc.code, str(exc))
        except InputUnavailableError as exc:
            return _error_result("", "press_hotkey", "input_unavailable", str(exc))
        except Exception as exc:
            logger.exception("press_hotkey failed")
            return _error_result("", "press_hotkey", "hotkey_failed", f"hotkey failed ({type(exc).__name__})")
        return ToolResult(
            call_id="",
            name="press_hotkey",
            result={"ok": True, "pressed": list(request.keys)},
            is_error=False,
        )

    @staticmethod
    def _paste_keys() -> list[str]:
        return ["super", "v"] if sys.platform == "darwin" else ["ctrl", "v"]

    def _clipboard_paste_sync(self, request: ClipboardPasteRequest) -> ToolResult:
        if self._is_aborted_now():
            return self._aborted_result("clipboard_paste")
        try:
            self._actions.set_clipboard(request.text)
        except ActionError as exc:
            return _error_result("", "clipboard_paste", exc.code, str(exc))
        except Exception as exc:
            logger.exception("clipboard_paste clipboard write failed")
            return _error_result(
                "", "clipboard_paste", "clipboard_unavailable", f"clipboard write failed ({type(exc).__name__})"
            )
        if self._batch_settle_seconds > 0:
            self._sleep(self._batch_settle_seconds)
        if self._is_aborted_now():
            return self._aborted_result("clipboard_paste")
        keys = self._paste_keys()
        try:
            self._actions.hotkey(keys)
        except ActionError as exc:
            return _error_result("", "clipboard_paste", exc.code, str(exc))
        except Exception as exc:
            logger.exception("clipboard_paste shortcut failed")
            return _error_result(
                "", "clipboard_paste", "paste_failed", f"paste shortcut failed ({type(exc).__name__})"
            )
        return ToolResult(
            call_id="",
            name="clipboard_paste",
            result={"ok": True, "pasted": True, "chars": len(request.text), "keys": keys},
            is_error=False,
        )

    def _focus_or_launch_sync(self, request: FocusOrLaunchRequest) -> ToolResult:
        if self._is_aborted_now():
            return self._aborted_result("focus_or_launch")
        try:
            outcome = self._actions.focus_or_launch(request.app_name)
        except ActionError as exc:
            return _error_result("", "focus_or_launch", exc.code, str(exc))
        except Exception as exc:
            logger.exception("focus_or_launch failed")
            return _error_result(
                "", "focus_or_launch", "focus_failed", f"focus or launch failed ({type(exc).__name__})"
            )
        return ToolResult(
            call_id="",
            name="focus_or_launch",
            result={"ok": True, **dict(outcome)},
            is_error=False,
        )

    def _parse_batch(self, raw: Mapping[str, Any]) -> BatchRequest:
        request = BatchRequest.from_mapping(
            raw,
            max_actions=self._batch_max_actions,
            annotation_available=self._annotation_sink is not None,
        )
        for index, action in enumerate(request.actions):
            spec = self._registry.get(action.action)
            if spec is None or action.action == "execute_batch":
                raise ClickValidationError(f"step {index + 1}: unsupported batch action {action.action}")
            try:
                spec.parse(action.arguments)
            except ClickValidationError as exc:
                raise ClickValidationError(f"step {index + 1}: {exc}") from exc
        return request

    def _foreground_snapshot(self) -> WindowSnapshot | None:
        provider: Callable[[], WindowSnapshot | None] | None = self._foreground_provider
        if provider is None:
            backend = self._actions
            provider = getattr(backend, "foreground_window", None)
        if provider is None:
            return None
        try:
            snapshot = provider()
        except Exception:
            logger.debug("foreground provider failed", exc_info=True)
            return None
        if isinstance(snapshot, WindowSnapshot) or snapshot is None:
            return snapshot
        if isinstance(snapshot, Mapping):
            bounds = snapshot.get("bounds")
            return WindowSnapshot(
                title=str(snapshot.get("title") or ""),
                app=str(snapshot.get("app") or ""),
                id=int(snapshot.get("id") or 0),
                bounds=bounds if isinstance(bounds, Mapping) else None,
            )
        return None

    @staticmethod
    def _window_matches(expected: str, snapshot: WindowSnapshot) -> bool:
        needle = " ".join(expected.lower().split())
        app = " ".join(snapshot.app.lower().split())
        title = " ".join(snapshot.title.lower().split())
        if not needle:
            return True
        if needle in app or needle in title:
            return True
        if app and len(app) >= 3 and app in needle:
            return True
        return False

    def _window_guard_failure(self, expected: str | None) -> tuple[str, str] | None:
        if expected is None:
            return None
        snapshot = self._foreground_snapshot()
        if snapshot is None:
            return "window_guard_unavailable", "foreground window is unavailable; cannot verify expected_window"
        if self._window_matches(expected, snapshot):
            return None
        actual = snapshot.app or snapshot.title or "unknown"
        return "window_changed", f"expected window {expected!r} but foreground is {actual!r}"

    def _execute_batch_sync(self, request: BatchRequest) -> ToolResult:
        parsed_steps: list[tuple[str, _ToolSpec, Any]] = []
        for action in request.actions:
            spec = self._registry[action.action]
            parsed_steps.append((action.action, spec, spec.parse(action.arguments)))
        settle = self._batch_settle_seconds if request.settle_seconds is None else request.settle_seconds
        steps: list[dict[str, Any]] = []
        abort_code: str | None = None
        abort_message = ""

        failure = self._window_guard_failure(request.expected_window)
        if failure is not None:
            abort_code, abort_message = failure

        for index, (action_name, spec, parsed) in enumerate(parsed_steps):
            if abort_code is not None:
                break
            if self._is_aborted_now():
                abort_code, abort_message = "aborted", "aborted by kill switch"
                break
            failure = self._window_guard_failure(request.expected_window)
            if failure is not None:
                abort_code, abort_message = failure
                break
            started = time.perf_counter()
            try:
                partial = spec.run(parsed)
            except Exception as exc:
                logger.exception("batch step %s failed", index + 1)
                aborted = self._is_aborted_now()
                partial = _error_result(
                    "",
                    action_name,
                    "aborted" if aborted else "step_failed",
                    "aborted by kill switch" if aborted else f"step failed ({type(exc).__name__})",
                )
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
            steps.append(
                {
                    "index": index + 1,
                    "action": action_name,
                    "ok": not partial.is_error,
                    "elapsed_ms": elapsed_ms,
                    "result": partial.result,
                }
            )
            if partial.is_error:
                error = partial.result.get("error")
                code = str(error.get("code") or "step_failed") if isinstance(error, Mapping) else "step_failed"
                message = (
                    str(error.get("message") or "step failed") if isinstance(error, Mapping) else "step failed"
                )
                abort_code = "aborted" if code == "aborted" else "step_failed"
                abort_message = message if code == "aborted" else f"step {index + 1} failed: {message}"
                break
            if index + 1 < len(parsed_steps) and settle > 0:
                self._sleep(settle)
                if self._is_aborted_now():
                    abort_code, abort_message = "aborted", "aborted by kill switch"
                    break

        completed = sum(1 for step in steps if step["ok"])
        payload: dict[str, Any] = {
            "ok": abort_code is None,
            "completed": completed,
            "total": len(parsed_steps),
            "steps": steps,
        }
        if abort_code is not None:
            payload["error"] = {"code": abort_code, "message": abort_message}
            return ToolResult(call_id="", name="execute_batch", result=payload, is_error=True)
        return ToolResult(call_id="", name="execute_batch", result=payload, is_error=False)

    def _run_watched(self, runner: Callable[[], ToolResult], name: str) -> ToolResult:
        if self._is_aborted_now():
            return self._aborted_result(name)
        if self._before_action is not None:
            try:
                self._before_action()
            except Exception:
                logger.debug("before_action callback failed", exc_info=True)
        try:
            return runner()
        finally:
            if self._after_action is not None:
                try:
                    self._after_action()
                except Exception:
                    logger.debug("after_action callback failed", exc_info=True)

    async def execute(self, call_id: str, name: str, arguments: Mapping[str, Any] | None) -> ToolResult:
        call_id = call_id.strip() if isinstance(call_id, str) else ""
        name = name.strip() if isinstance(name, str) else ""
        if not call_id:
            raise ProtocolError("cannot execute a tool call without call_id")
        cached = self._cache.get(call_id)
        if cached is not None:
            return cached
        spec = self._registry.get(name)
        if spec is None:
            return self._remember(_error_result(call_id, name, "unknown_tool", f"unknown tool: {name}"))
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, Mapping):
            return self._remember(
                _error_result(call_id, name, "invalid_arguments", "arguments must be a JSON object")
            )
        try:
            parsed = spec.parse(arguments)
        except ClickValidationError as exc:
            return self._remember(_error_result(call_id, name, "invalid_arguments", str(exc)))
        if name == "request_approval":
            request = parsed if isinstance(parsed, ApprovalRequest) else None
            if request is None:
                return self._remember(
                    _error_result(call_id, name, "invalid_arguments", "request_approval arguments are invalid")
                )
            payload = await self._request_approval_async(request)
            return self._remember(ToolResult(call_id=call_id, name=name, result=payload, is_error=False))
        refused = await self._review_approval(name, call_id, parsed)
        if refused is not None:
            return self._remember(refused)
        partial = await asyncio.to_thread(self._run_watched, lambda: spec.run(parsed), name)
        result = ToolResult(call_id=call_id, name=name, result=partial.result, is_error=partial.is_error)
        return self._remember(result)
