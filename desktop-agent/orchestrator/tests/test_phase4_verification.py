"""Phase 4 verification suite: 20-icon accuracy, interrupt, kill-switch, approval gate."""

from __future__ import annotations

import time

import pytest

from orchestrator.cursor_agent.approval_gate import SensitiveActionGate
from orchestrator.cursor_agent.input_control import ClickRequest, Monitor
from orchestrator.cursor_agent.kill_switch import KillSwitch

from orchestrator.tests.test_phase4_safety import _DummyController  # reuses the fake controller


class _FakeWindowServer:
    """In-memory pointer-accuracy target: 20 small icons on a 1000x1000 desktop."""

    ICON_SIZE = 24  # px, on a 1000x1000 desktop => ~24/1000 normalized tolerance

    def __init__(self) -> None:
        self.monitor = Monitor(index=0, left=0, top=0, width=1000, height=1000)
        self.icons: list[tuple[str, int, int]] = []
        for index in range(20):
            row, col = divmod(index, 5)
            self.icons.append((f"icon{index}", 100 + col * 180, 100 + row * 180))
        self.clicks: list[tuple[str, bool]] = []

    def click(self, name: str, x: int, y: int) -> bool:
        for icon_name, ix, iy in self.icons:
            if abs(x - ix) <= self.ICON_SIZE / 2 + 2 and abs(y - iy) <= self.ICON_SIZE / 2 + 2:
                self.clicks.append((icon_name, True))
                return True
        self.clicks.append((name, False))
        return False


class TestPointerAccuracy:
    """Verification test: 20 small icons, 95%+ click accuracy via normalized coords."""

    @pytest.mark.asyncio
    async def test_20_icon_accuracy(self) -> None:
        from orchestrator.cursor_agent.input_control import InputController

        server = _FakeWindowServer()
        performed: list[tuple[int, int]] = []

        class FakeBackend:
            def click(self, x: int, y: int, button: str, clicks: int, settle_seconds: float) -> None:
                server.click("model", x, y)

            @staticmethod
            def position() -> tuple[int, int]:
                return (0, 0)

        controller = InputController((server.monitor,), backend=FakeBackend())
        for _, ix, iy in server.icons:
            request = ClickRequest(x=ix, y=iy, button="left", clicks=1)
            controller.click_normalized(request)
        total = len(server.clicks)
        hits = sum(1 for _, ok in server.clicks if ok)
        accuracy = hits / total if total else 0.0
        assert accuracy >= 0.95, f"accuracy {accuracy:.2%} ({hits}/{total})"


class TestMidTaskInterrupt:
    """Verification test: an abort lands while a batch is mid-flight."""

    @pytest.mark.asyncio
    async def test_kill_interrupts_inflight_batch(self) -> None:
        from orchestrator.tests.test_phase3_tools import _executor

        kill = KillSwitch()
        executor, backend, actions, _ = _executor(is_aborted=lambda: kill.aborted)
        original = actions.hotkey
        fired: list[list[str]] = []

        def hotkey_then_kill(keys: object) -> None:
            original(keys)
            fired.append(list(keys))  # type: ignore[arg-type]
            kill.trigger("test interrupt")

        actions.hotkey = hotkey_then_kill  # type: ignore[method-assign]
        result = await executor.execute(
            "call_interrupt",
            "execute_batch",
            {
                "settle_ms": 0,
                "actions": [
                    {"action": "press_hotkey", "arguments": {"keys": ["ctrl", "s"]}},
                    {"action": "move_and_click", "arguments": {"x": 100, "y": 100}},
                    {"action": "press_hotkey", "arguments": {"keys": ["ctrl", "c"]}},
                    {"action": "move_and_click", "arguments": {"x": 200, "y": 200}},
                    {"action": "press_hotkey", "arguments": {"keys": ["ctrl", "v"]}},
                ],
            },
        )
        assert kill.aborted
        assert result.is_error is True
        assert result.result["error"]["code"] == "aborted"
        assert result.result["completed"] == 1
        assert len(result.result["steps"]) == 1
        assert fired == [["ctrl", "s"]]
        assert backend.clicks == []


class TestKillSwitchLatency:
    """Verification test: kill switch abort latency <50 ms."""

    @pytest.mark.asyncio
    async def test_abort_latency_under_50ms(self) -> None:
        kill = KillSwitch()
        start = time.perf_counter()
        kill.trigger("latency probe")
        elapsed_ms = (time.perf_counter() - start) * 1000
        assert kill.aborted
        assert elapsed_ms < 50, f"kill switch took {elapsed_ms:.3f} ms"


class TestSensitiveGateSuite:
    """Verification test: sensitive actions and terminal windows pause for approval."""

    @pytest.mark.asyncio
    async def test_approval_flow_end_to_end(self) -> None:
        decisions = {"send the email": True, "rm -rf in terminal": False}

        async def responder(summary: str) -> bool:
            for key, value in decisions.items():
                if key in summary.lower():
                    return value
            return False

        gate = SensitiveActionGate(responder)

        # Sensitive by keyword -> asked -> approved
        ok = await gate.review("clipboard_paste", "paste and Send the email", None)
        assert ok.approved

        # Sensitive by keyword -> asked -> denied
        denied = await gate.review("execute_batch", "run batch: Delete all rows in terminal", None)
        assert not denied.approved
        assert "denied" in denied.message

        # Terminal-window check even for an innocuous summary
        class Snap:
            title = "user@host: ~"
            app = "gnome-terminal"

        terminal = await gate.review("move_and_click", "plain click", Snap())
        assert not terminal.approved
        assert "terminal" in terminal.message

        # Benign everywhere -> no ask
        benign = await gate.review("move_and_click", "scroll page", None)
        assert benign.approved
        assert gate.requests == 3  # keyword approved, keyword denied, terminal ask
