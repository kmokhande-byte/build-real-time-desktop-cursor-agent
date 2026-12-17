from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

import pytest

from overlay_ui.state import ANNOTATION_SECONDS, RIPPLE_SECONDS, HudState


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_hud_state_halo_ripples_and_annotation_expiry() -> None:
    clock = FakeClock()
    state = HudState(clock=clock)
    state.set_cursor(320, 240)
    state.click(320, 240, "left")
    annotation = state.annotate(320, 240, "ring", "Save button")
    assert annotation.annotation_id == 1

    snap = state.snapshot()
    assert snap.cursor is not None and (snap.cursor.x, snap.cursor.y) == (320, 240)
    assert len(snap.ripples) == 1 and len(snap.annotations) == 1
    assert HudState.ripple_alpha(snap.ripples[0], clock.now) == pytest.approx(0.8)
    assert HudState.ripple_radius(snap.ripples[0], clock.now) == pytest.approx(10.0)

    clock.advance(RIPPLE_SECONDS / 2)
    snap = state.snapshot()
    assert len(snap.ripples) == 1
    assert HudState.ripple_radius(snap.ripples[0], clock.now) == pytest.approx(27.0)
    assert 0.0 < HudState.ripple_alpha(snap.ripples[0], clock.now) < 0.8
    assert HudState.annotation_alpha(snap.annotations[0], clock.now) == 1.0

    clock.advance(RIPPLE_SECONDS)
    snap = state.snapshot()
    assert snap.ripples == ()
    assert len(snap.annotations) == 1

    clock.advance(ANNOTATION_SECONDS)
    assert state.snapshot().annotations == ()


def test_hud_state_clear_and_seconds_id() -> None:
    state = HudState()
    state.click(1, 2)
    state.annotate(3, 4, "arrow", "here")
    state.annotate(5, 6, "ring", "")
    state.clear_annotations()
    assert state.snapshot().annotations == ()
    assert len(state.snapshot().ripples) == 1
    third = state.annotate(7, 8)
    assert third.annotation_id == 3


def test_qt_runtime_overlay_is_click_through_and_dock_emits_callbacks() -> None:
    script = textwrap.dedent(
        """
        import json, sys, time
        from PyQt6.QtCore import Qt
        from overlay_ui.qt_hud import HudRuntime

        events = []
        runtime = HudRuntime(
            on_text=lambda text: events.append(["text", text]),
            on_ptt=lambda pressed: events.append(["ptt", pressed]),
            on_stop=lambda: events.append(["stop"]),
        )
        runtime.start()
        overlay = runtime.overlay
        dock = runtime.dock
        flags = overlay.windowFlags()
        result = {
            "click_through_flag": bool(flags & Qt.WindowType.WindowTransparentForInput),
            "transparent_attr": bool(overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)),
            "always_on_top": bool(flags & Qt.WindowType.WindowStaysOnTopHint),
            "frameless": bool(flags & Qt.WindowType.FramelessWindowHint),
            "dock_click_through": bool(dock.windowFlags() & Qt.WindowType.WindowTransparentForInput),
        }
        runtime.click(100, 120, "left")
        annotation_id = runtime.annotate(200, 220, "ring", "Save")
        runtime.set_status("ready")
        runtime.set_listening(True)
        dock.text_input.setText("click save")
        dock.text_input.returnPressed.emit()
        dock.ptt_button.pressed.emit()
        dock.ptt_button.released.emit()
        dock.stop_button.click()
        deadline = time.monotonic() + 3.0
        while len(events) < 4 and time.monotonic() < deadline:
            app = runtime._app
            if app is not None:
                from PyQt6.QtCore import QCoreApplication, QEventLoop
                QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 50)
            time.sleep(0.01)
        snap = runtime.state.snapshot()
        probe = runtime.probe()
        result.update(
            {
                "annotation_id": annotation_id,
                "annotations": len(snap.annotations),
                "ripples": len(snap.ripples),
                "events": events,
                "probe": probe,
            }
        )
        runtime.stop()
        print(json.dumps(result))
        """
    )
    env = dict(os.environ)
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    assert payload["click_through_flag"] is True
    assert payload["transparent_attr"] is True
    assert payload["always_on_top"] is True
    assert payload["frameless"] is True
    assert payload["dock_click_through"] is False
    assert payload["annotation_id"] == 1
    assert payload["annotations"] == 1
    assert payload["ripples"] == 1
    assert payload["events"] == [
        ["text", "click save"],
        ["ptt", True],
        ["ptt", False],
        ["stop"],
    ]
    assert payload["probe"]["painted"] is True, payload["probe"]
    assert payload["probe"]["status_text"] == "ready"
    assert payload["probe"]["ptt_text"] == "Hold to talk (Ctrl+D)"
