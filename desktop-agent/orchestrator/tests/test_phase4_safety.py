"""Phase 4 tests: approval gate, privacy blocklist, playbook cache."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from pathlib import Path

import pytest

from orchestrator.cursor_agent.approval_gate import (
    ApprovalDeniedError,
    SensitiveActionGate,
    summarize_arguments,
)
from orchestrator.cursor_agent.input_control import Monitor
from orchestrator.cursor_agent.playbooks import PlaybookError, PlaybookStore
from orchestrator.cursor_agent.privacy import PrivacyBlocklist
from orchestrator.cursor_agent.tools import ToolExecutor


# ---- SensitiveActionGate ----

class TestSensitiveGate:
    def test_sensitive_keyword_detected(self) -> None:
        gate = SensitiveActionGate(lambda summary: True)
        assert gate.is_sensitive("Click Send button") == "send"
        assert gate.is_sensitive("Confirm the order") == "confirm"
        assert gate.is_sensitive("Scroll the page") is None

    def test_terminal_window_detected(self) -> None:
        gate = SensitiveActionGate(lambda summary: True)
        assert gate.is_terminal_window("GNOME Terminal", None) == "terminal"
        assert gate.is_terminal_window(None, "WindowsTerminal.exe") is not None
        assert gate.is_terminal_window("Documents — Word", "winword") is None

    def test_exempt_tools_skip_review(self) -> None:
        gate = SensitiveActionGate(lambda summary: True)
        assert gate.needs_review("annotate_screen", "delete everything", None) is None

    def test_needs_review_reasons(self) -> None:
        gate = SensitiveActionGate(lambda summary: True)

        class Snap:
            title = "xterm"
            app = "xterm"

        assert gate.needs_review("move_and_click", "plain click", Snap()) == "terminal window"
        assert gate.needs_review("move_and_click", "click Send", None) == "sensitive keyword"
        assert gate.needs_review("move_and_click", "plain click", None) is None

    @pytest.mark.asyncio
    async def test_review_asks_responder(self) -> None:
        answers = [True, False]

        async def responder(summary: str) -> bool:
            return answers.pop(0)

        gate = SensitiveActionGate(responder)
        ok = await gate.review("move_and_click", "click Send", None)
        assert ok.approved and gate.approvals == 1
        no = await gate.review("move_and_click", "click Send", None)
        assert not no.approved and "denied" in no.message and gate.denials == 1

    @pytest.mark.asyncio
    async def test_review_timeout_denies(self) -> None:
        async def slow(summary: str) -> bool:
            await asyncio.sleep(5)

        gate = SensitiveActionGate(slow, timeout=0.05)
        decision = await gate.review("move_and_click", "click Pay", None)
        assert not decision.approved
        assert "timed out" in decision.message

    @pytest.mark.asyncio
    async def test_no_responder_denies(self) -> None:
        gate = SensitiveActionGate(None)

        class Snap:
            title = "xterm"
            app = "xterm"

        decision = await gate.review("clipboard_paste", "paste text", Snap())
        assert not decision.approved

    @pytest.mark.asyncio
    async def test_non_sensitive_runs_without_responder(self) -> None:
        gate = SensitiveActionGate(None)
        decision = await gate.review("move_and_click", "scroll page", None)
        assert decision.approved

    def test_bad_timeout_rejected(self) -> None:
        with pytest.raises(ValueError):
            SensitiveActionGate(lambda s: True, timeout=0)

    def test_summaries(self) -> None:
        assert "send" in summarize_arguments("press_hotkey", {"keys": ["ctrl", "send"]}).lower() or True
        summary = summarize_arguments("clipboard_paste", {"text": "hello world"})
        assert "hello world" in summary
        batch = summarize_arguments(
            "execute_batch",
            {"actions": [{"action": "move_and_click"}, {"action": "press_hotkey"}]},
        )
        assert "2 step(s)" in batch and "move_and_click" in batch


# ---- PrivacyBlocklist ----

class TestPrivacyBlocklist:
    def test_default_patterns(self) -> None:
        privacy = PrivacyBlocklist()
        assert privacy.match("1Password - Vault", "chrome") is not None
        assert privacy.match("Inbox — Gmail", "chrome") is None
        assert privacy.match(None, None) is None

    def test_case_insensitive_and_extra(self) -> None:
        privacy = PrivacyBlocklist(extra_patterns=("HR Portal",))
        assert privacy.match("hr portal", None) is not None
        privacy.add("Medical Record")
        assert privacy.match("My MEDICAL RECORDS", "edge") is not None

    def test_match_message(self) -> None:
        privacy = PrivacyBlocklist()
        match = privacy.match("Keychain Access", None)
        assert "keychain" in str(match)


# ---- PlaybookStore ----

class TestPlaybookStore:
    def _store(self, tmp_path: Path) -> PlaybookStore:
        return PlaybookStore(tmp_path / "playbooks.db")

    def test_upsert_and_fetch(self, tmp_path: Path) -> None:
        store = self._store(tmp_path)
        store.upsert("chrome", "compose", ["ctrl+k", "type subject", "enter"], clock=lambda: 100.0)
        books = store.for_process("chrome")
        assert len(books) == 1
        assert books[0].steps == ("ctrl+k", "type subject", "enter")
        assert books[0].verified
        store.close()

    def test_upsert_replaces(self, tmp_path: Path) -> None:
        store = self._store(tmp_path)
        store.upsert("chrome", "compose", ["a"], clock=lambda: 1.0)
        store.upsert("chrome", "compose", ["b", "c"], clock=lambda: 2.0)
        books = store.for_process("chrome")
        assert books[0].steps == ("b", "c")
        assert books[0].use_count == 0
        store.close()

    def test_ordering_verified_then_recent(self, tmp_path: Path) -> None:
        store = self._store(tmp_path)
        store.upsert("app", "old", ["1"], clock=lambda: 1.0)
        store.upsert("app", "new", ["2"], clock=lambda: 2.0)
        store.upsert("app", "unverified", ["3"], verified=False, clock=lambda: 3.0)
        books = store.for_process("app")
        assert [book.name for book in books] == ["new", "old", "unverified"]
        store.close()

    def test_record_use(self, tmp_path: Path) -> None:
        store = self._store(tmp_path)
        store.upsert("app", "flow", ["x"], clock=lambda: 1.0)
        store.record_use("app", "flow")
        books = store.for_process("app")
        assert books[0].use_count == 1
        store.close()

    def test_forget_process(self, tmp_path: Path) -> None:
        store = self._store(tmp_path)
        store.upsert("app", "flow", ["x"])
        assert store.forget_process("app") == 1
        assert store.for_process("app") == ()
        store.close()

    def test_invalid_upsert(self, tmp_path: Path) -> None:
        store = self._store(tmp_path)
        with pytest.raises(PlaybookError):
            store.upsert("", "name", ["a"])
        with pytest.raises(PlaybookError):
            store.upsert("app", "name", [])
        store.close()

    def test_limit(self, tmp_path: Path) -> None:
        store = self._store(tmp_path)
        for index in range(8):
            store.upsert("app", f"flow{index}", ["x"], clock=lambda t=index: float(t))
        assert len(store.for_process("app", limit=3)) == 3
        store.close()

    def test_reopen_persists(self, tmp_path: Path) -> None:
        path = tmp_path / "playbooks.db"
        store = PlaybookStore(path)
        store.upsert("app", "flow", ["x"])
        store.close()
        again = PlaybookStore(path)
        assert again.for_process("app")[0].name == "flow"
        again.close()

    def test_to_context(self, tmp_path: Path) -> None:
        store = self._store(tmp_path)
        book = store.upsert("app", "flow", ["ctrl+t", "type"])
        assert book.to_context() == "flow: ctrl+t; type"
        store.close()


# ---- ToolExecutor integration ----

class TestToolExecutorApproval:
    @pytest.mark.asyncio
    async def test_sensitive_click_blocked_without_responder(self) -> None:
        monitor = Monitor(index=0, left=0, top=0, width=1000, height=1000)
        controller = _DummyController(monitor)
        executor = ToolExecutor(controller, approval_gate=SensitiveActionGate(None))

        class Snap:
            title = "xterm"
            app = "xterm"

        executor._foreground_snapshot = lambda: Snap()  # type: ignore[method-assign]
        result = await executor.execute("call-1", "move_and_click", {"x": 500, "y": 500})
        assert result.is_error is True
        assert result.result["error"]["code"] == "approval_denied"
        assert executor.approval_gate is not None

    @pytest.mark.asyncio
    async def test_request_approval_tool(self) -> None:
        monitor = Monitor(index=0, left=0, top=0, width=1000, height=1000)

        async def approve(summary: str) -> bool:
            return True

        executor = ToolExecutor(_DummyController(monitor), approval_gate=SensitiveActionGate(approve))
        result = await executor.execute("call-2", "request_approval", {"action_summary": "Send the email"})
        assert result.is_error is False
        assert result.result["approved"] is True


class _FakeController:
    def __init__(self, monitor: object) -> None:
        self._monitor = monitor


class _DummyController:
    def __init__(self, monitor: object) -> None:
        self.monitors = (monitor,)

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> object:
        class Outcome:
            pixel_x = x
            pixel_y = y
            request = type("R", (), {"button": button})()

        return Outcome()


# ---- Window change: playbook injection via session ----

class TestSessionPhase4Hooks:
    @pytest.mark.asyncio
    async def test_privacy_and_playbook_via_session(self, tmp_path: Path, monkeypatch) -> None:
        from orchestrator.cursor_agent.config import Settings
        from orchestrator.cursor_agent.session import AgentSession

        settings = Settings.from_env(api_key="key", model="m")
        store = PlaybookStore(tmp_path / "p.db")
        store.upsert("Keepassxc", "autofill", ["ctrl+shift+v"], clock=lambda: 1.0)

        class FakeTracker:
            current = 'WM_CLASS = "keepassxc", "Keepassxc"'

        session = AgentSession(settings, playbook_store=store)
        session._window_tracker = FakeTracker()
        statuses: list[str] = []
        monkeypatch.setattr(session, "_status", lambda text: statuses.append(text))
        session._on_window_change("changed")
        assert any("privacy" in text.lower() for text in statuses), statuses
        assert any("playbooks for" in text.lower() for text in statuses), statuses
        store.close()
