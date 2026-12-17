"""Sensitive-action approval gate and terminal-window checks.

Consequential tools (clicks, hotkeys, clipboard paste, app focus/launch, batches) are
reviewed here before they touch the desktop. The gate looks at the action the model
asked for plus the foreground window: keyword-matched sensitive actions and any action
while a terminal window is in the foreground pause the tool and ask a responder
(CLI prompt, dock button, or a test double) for explicit approval.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

logger = logging.getLogger(__name__)

DEFAULT_SENSITIVE_KEYWORDS: tuple[str, ...] = (
    "send",
    "delete",
    "remove",
    "submit order",
    "pay",
    "confirm",
    "purchase",
    "checkout",
    "sign out",
    "unsubscribe",
    "empty trash",
)

DEFAULT_TERMINAL_KEYWORDS: tuple[str, ...] = (
    "terminal",
    "console",
    "shell",
    "cmd.exe",
    "cmd",
    "powershell",
    "pwsh",
    "bash",
    "zsh",
    "fish",
    "xterm",
    "alacritty",
    "konsole",
    "gnome-terminal",
    "windows terminal",
    "iterm",
    "tmux",
)

DEFAULT_APPROVAL_TIMEOUT = 120.0

#: Tools whose effect the user can undo with a normal click (annotations are visual only).
EXEMPT_TOOLS: frozenset[str] = frozenset({"annotate_screen", "request_approval"})


class ApprovalDeniedError(RuntimeError):
    """The responder refused (or timed out on) a sensitive action."""


@dataclass(frozen=True, slots=True)
class ApprovalDecision:
    approved: bool
    reason: str | None = None

    @property
    def message(self) -> str:
        base = self.reason or "sensitive action requires explicit approval"
        return base if self.approved else base


def _window_fields(title: str | None, app: str | None) -> str:
    return " ".join(f"{title or ''} {app or ''}".lower().split())


def summarize_arguments(name: str, arguments: Mapping[str, object]) -> str:
    """One human-readable line describing the tool call, for prompts and audit logs."""

    if name == "move_and_click":
        return (
            f"click at ({arguments.get('x')}, {arguments.get('y')}) "
            f"button={arguments.get('button', 'left')} clicks={arguments.get('clicks', 1)}"
        )
    if name == "press_hotkey":
        return f"press hotkey {'+'.join(str(k) for k in arguments.get('keys', []))}"
    if name == "clipboard_paste":
        text = str(arguments.get("text", ""))
        shown = text if len(text) <= 60 else text[:57] + "..."
        return f"paste text {shown!r}"
    if name == "focus_or_launch":
        return f"focus or launch {arguments.get('app_name')!r}"
    if name == "execute_batch":
        actions = arguments.get("actions") or []
        steps = ", ".join(str(step.get("action")) for step in actions if isinstance(step, Mapping))
        return f"run batch of {len(actions)} step(s): {steps}"
    if name == "request_approval":
        return str(arguments.get("action_summary", "unspecified action"))
    return name


class SensitiveActionGate:
    """Pause consequential actions and wait for explicit approval.

    ``responder`` receives a one-line summary and resolves to True (approved) or
    False (denied). It may be sync or async; a timeout counts as a denial.
    """

    def __init__(
        self,
        responder: Callable[[str], Awaitable[bool] | bool] | None = None,
        *,
        sensitive_keywords: tuple[str, ...] = DEFAULT_SENSITIVE_KEYWORDS,
        terminal_keywords: tuple[str, ...] = DEFAULT_TERMINAL_KEYWORDS,
        timeout: float = DEFAULT_APPROVAL_TIMEOUT,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self._responder = responder
        self._sensitive = tuple(k.lower() for k in sensitive_keywords)
        self._terminal = tuple(k.lower() for k in terminal_keywords)
        self._timeout = timeout
        self._sleep = sleep
        self.requests = 0
        self.approvals = 0
        self.denials = 0

    @property
    def timeout(self) -> float:
        return self._timeout

    def is_sensitive(self, summary: str) -> str | None:
        lowered = summary.lower()
        for keyword in self._sensitive:
            if keyword in lowered:
                return keyword
        return None

    def is_terminal_window(self, title: str | None, app: str | None) -> str | None:
        fields = _window_fields(title, app)
        if not fields:
            return None
        for keyword in self._terminal:
            if keyword in fields:
                return keyword
        return None

    def needs_review(self, tool_name: str, summary: str, snapshot: object | None) -> str | None:
        """Return why the action must be approved, or None when it can run directly."""

        if tool_name in EXEMPT_TOOLS:
            return None
        if self.is_sensitive(summary):
            return "sensitive keyword"
        window = getattr(snapshot, "title", None), getattr(snapshot, "app", None)
        if self.is_terminal_window(window[0], window[1]):
            return "terminal window"
        return None

    async def review(
        self,
        tool_name: str,
        summary: str,
        snapshot: object | None = None,
    ) -> ApprovalDecision:
        """Approve immediately when nothing sensitive is involved, else ask the responder."""

        why = self.needs_review(tool_name, summary, snapshot)
        if why is None:
            return ApprovalDecision(approved=True, reason=None)
        prompt = f"{summary} ({why})"
        responder = self._responder
        if responder is None:
            self.denials += 1
            return ApprovalDecision(approved=False, reason=f"no approval responder configured: {prompt}")
        self.requests += 1
        try:
            outcome = responder(prompt)
            if isinstance(outcome, Awaitable) or hasattr(outcome, "__await__"):
                outcome = await asyncio.wait_for(outcome, timeout=self._timeout)
        except TimeoutError:
            self.denials += 1
            return ApprovalDecision(approved=False, reason=f"approval timed out: {prompt}")
        except Exception:
            logger.exception("approval responder failed")
            self.denials += 1
            return ApprovalDecision(approved=False, reason=f"approval responder failed: {prompt}")
        if outcome:
            self.approvals += 1
            return ApprovalDecision(approved=True, reason=f"approved: {prompt}")
        self.denials += 1
        return ApprovalDecision(approved=False, reason=f"denied by the user: {prompt}")
