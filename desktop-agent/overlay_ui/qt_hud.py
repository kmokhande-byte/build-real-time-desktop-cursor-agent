"""PyQt6 click-through cursor overlay and floating text/mic dock.

Qt owns the process main thread: create and start ``HudRuntime`` on the main thread,
run the asyncio live session on a worker thread, and block the main thread in
``run_loop()``. Every public state method is safe to call from any thread.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from .state import HudState

logger = logging.getLogger(__name__)

try:  # Qt is optional at import time so headless tests can import the package.
    from PyQt6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, pyqtSignal, QObject
    from PyQt6.QtGui import QColor, QCursor, QFont, QGuiApplication, QPainter, QPen
    from PyQt6.QtWidgets import (
        QApplication,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QPushButton,
        QVBoxLayout,
        QWidget,
    )

    _QT_IMPORT_ERROR: Exception | None = None
except Exception as exc:  # pragma: no cover - exercised only where PyQt6 is absent
    _QT_IMPORT_ERROR = exc


class HudUnavailableError(RuntimeError):
    """PyQt6 or a display server is not available; the session degrades to text only."""


HTTP_BUTTON_COLORS = {
    "left": (64, 196, 255, 255),
    "right": (255, 152, 64, 255),
    "middle": (120, 230, 140, 255),
}


if _QT_IMPORT_ERROR is None:

    class _HudBridge(QObject):
        text_submitted = pyqtSignal(str)
        ptt_changed = pyqtSignal(bool)
        stop_requested = pyqtSignal()
        status_changed = pyqtSignal(str)
        listening_changed = pyqtSignal(bool)
        speaking_changed = pyqtSignal(bool)
        quit_requested = pyqtSignal()
        probe_requested = pyqtSignal()

    class OverlayWindow(QWidget):
        """Full-virtual-desktop frameless, always-on-top, click-through drawing surface."""

        def __init__(self, state: HudState) -> None:
            super().__init__(None)
            self._state = state
            self.setWindowTitle("Desktop Cursor Agent Overlay")
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowTransparentForInput
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._fit_virtual_desktop()
            self._timer = QTimer(self)
            self._timer.setInterval(16)
            self._timer.timeout.connect(self._tick)
            self._timer.start()

        def _fit_virtual_desktop(self) -> None:
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                self.setGeometry(screen.virtualGeometry())
            else:  # pragma: no cover - only with no screens at all
                self.setGeometry(0, 0, 1280, 720)

        def _tick(self) -> None:
            pos = QCursor.pos()
            self._state.set_cursor(pos.x(), pos.y())
            self.update()

        def paintEvent(self, event: Any) -> None:  # noqa: N802 - Qt API name
            painter = QPainter(self)
            try:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                snapshot = self._state.snapshot()
                origin = self.geometry().topLeft()
                now = snapshot.now
                if snapshot.cursor is not None:
                    self._paint_halo(painter, QPointF(snapshot.cursor.x - origin.x(), snapshot.cursor.y - origin.y()))
                for ripple in snapshot.ripples:
                    self._paint_ripple(painter, ripple, origin, now)
                for annotation in snapshot.annotations:
                    self._paint_annotation(painter, annotation, origin, now)
            finally:
                painter.end()

        def _paint_halo(self, painter: QPainter, center: QPointF) -> None:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            halo_pen = QPen(QColor(64, 196, 255, 150), 2.0)
            painter.setPen(halo_pen)
            painter.drawEllipse(center, 20.0, 20.0)
            dot_pen = QPen(QColor(255, 255, 255, 220), 1.5)
            painter.setPen(dot_pen)
            painter.drawEllipse(center, 3.0, 3.0)

        def _paint_ripple(self, painter: QPainter, ripple: Any, origin: Any, now: float) -> None:
            alpha = HudState.ripple_alpha(ripple, now)
            if alpha <= 0.0:
                return
            radius = HudState.ripple_radius(ripple, now)
            r, g, b, _ = HTTP_BUTTON_COLORS.get(ripple.button, HTTP_BUTTON_COLORS["left"])
            pen = QPen(QColor(r, g, b, int(alpha * 255)), 3.0)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            center = QPointF(ripple.x - origin.x(), ripple.y - origin.y())
            painter.drawEllipse(center, radius, radius)

        def _paint_annotation(self, painter: QPainter, annotation: Any, origin: Any, now: float) -> None:
            alpha = HudState.annotation_alpha(annotation, now)
            if alpha <= 0.0:
                return
            center = QPointF(annotation.x - origin.x(), annotation.y - origin.y())
            color = QColor(255, 196, 0, int(alpha * 255))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(color, 3.0))
            if annotation.shape == "arrow":
                painter.drawLine(QPointF(center.x(), center.y() - 54.0), QPointF(center.x(), center.y() - 14.0))
                painter.drawLine(QPointF(center.x() - 10.0, center.y() - 24.0), QPointF(center.x(), center.y() - 12.0))
                painter.drawLine(QPointF(center.x() + 10.0, center.y() - 24.0), QPointF(center.x(), center.y() - 12.0))
                painter.drawEllipse(center, 22.0, 22.0)
            else:
                pulse = 1.0 + 0.08 * max(0.0, 1.0 - (now - annotation.started_at) / 0.25)
                painter.drawEllipse(center, 26.0 * pulse, 26.0 * pulse)
            if annotation.label:
                font = QFont()
                font.setPixelSize(14)
                painter.setFont(font)
                text_rect = QRectF(center.x() + 30.0, center.y() - 28.0, 260.0, 24.0)
                metrics = painter.fontMetrics()
                width = min(260.0, metrics.horizontalAdvance(annotation.label) + 12.0)
                text_rect.setWidth(width)
                painter.fillRect(text_rect, QColor(16, 18, 24, int(alpha * 210)))
                painter.setPen(QColor(255, 255, 255, int(alpha * 255)))
                painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, annotation.label)

    class DockWindow(QWidget):
        """Floating, clickable text + push-to-talk dock with a red Stop button."""

        def __init__(self, bridge: _HudBridge) -> None:
            super().__init__(None)
            self._bridge = bridge
            self.setWindowTitle("Desktop Cursor Agent")
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setStyleSheet(
                """
                QWidget#dockRoot {
                    background-color: rgba(18, 20, 28, 235);
                    border: 1px solid rgba(80, 90, 110, 255);
                    border-radius: 14px;
                }
                QLineEdit {
                    background-color: rgba(34, 38, 50, 255);
                    color: #f2f4f8;
                    border: 1px solid rgba(80, 90, 110, 255);
                    border-radius: 8px;
                    padding: 7px 10px;
                    font-size: 14px;
                }
                QPushButton#pttButton {
                    background-color: rgba(46, 110, 180, 255);
                    color: white;
                    border-radius: 8px;
                    padding: 8px 12px;
                    font-weight: 600;
                }
                QPushButton#pttButton[listening="true"] {
                    background-color: rgba(220, 120, 30, 255);
                }
                QPushButton#stopButton {
                    background-color: rgba(205, 48, 48, 255);
                    color: white;
                    border-radius: 8px;
                    padding: 8px 14px;
                    font-weight: 700;
                }
                QLabel#statusLabel {
                    color: #c7cedb;
                    font-size: 12px;
                }
                """
            )
            root = QVBoxLayout(self)
            root.setContentsMargins(14, 12, 14, 12)
            root.setSpacing(8)
            row = QHBoxLayout()
            row.setSpacing(8)
            self.text_input = QLineEdit(self)
            self.text_input.setObjectName("textInput")
            self.text_input.setPlaceholderText("Ask the agent…")
            self.text_input.returnPressed.connect(self._submit_text)
            self.ptt_button = QPushButton("Hold to talk (Ctrl+D)", self)
            self.ptt_button.setObjectName("pttButton")
            self.ptt_button.setProperty("listening", False)
            self.ptt_button.pressed.connect(lambda: self._bridge.ptt_changed.emit(True))
            self.ptt_button.released.connect(lambda: self._bridge.ptt_changed.emit(False))
            self.stop_button = QPushButton("Stop", self)
            self.stop_button.setObjectName("stopButton")
            self.stop_button.clicked.connect(self._bridge.stop_requested.emit)
            row.addWidget(self.text_input, 1)
            row.addWidget(self.ptt_button)
            row.addWidget(self.stop_button)
            root.addLayout(row)
            self.status_label = QLabel("starting…", self)
            self.status_label.setObjectName("statusLabel")
            root.addWidget(self.status_label)
            self._bridge.status_changed.connect(self.status_label.setText)
            self._bridge.listening_changed.connect(self._on_listening)
            self._place_on_screen()

        def _place_on_screen(self) -> None:
            self.setFixedWidth(480)
            self.adjustSize()
            screen = QGuiApplication.primaryScreen()
            if screen is None:  # pragma: no cover
                return
            area = screen.availableGeometry()
            x = area.x() + (area.width() - self.width()) // 2
            y = area.y() + area.height() - self.height() - 24
            self.move(x, y)

        def _submit_text(self) -> None:
            text = self.text_input.text().strip()
            if not text:
                return
            self.text_input.clear()
            self._bridge.text_submitted.emit(text)

        def _on_listening(self, listening: bool) -> None:
            self.ptt_button.setProperty("listening", listening)
            self.ptt_button.setText("Listening…" if listening else "Hold to talk (Ctrl+D)")
            self.ptt_button.style().unpolish(self.ptt_button)
            self.ptt_button.style().polish(self.ptt_button)


class HudRuntime:
    """Overlay window, dock window and QApplication bridge.

    Qt must own the process main thread: call ``start()`` on the main thread, run the
    asyncio session on a worker thread, then ``run_loop()`` on the main thread. The
    public state methods are safe to call from the session thread.
    """

    def __init__(
        self,
        *,
        on_text: Callable[[str], None] | None = None,
        on_ptt: Callable[[bool], None] | None = None,
        on_stop: Callable[[], None] | None = None,
    ) -> None:
        self._on_text = on_text
        self._on_ptt = on_ptt
        self._on_stop = on_stop
        self._state = HudState()
        self._app: Any = None
        self._bridge: Any = None
        self._overlay: Any = None
        self._dock: Any = None
        self._probe_done = threading.Event()
        self._probe_result: dict[str, Any] = {}
        self._running = False

    @property
    def state(self) -> HudState:
        return self._state

    @property
    def overlay(self) -> Any:
        return self._overlay

    @property
    def dock(self) -> Any:
        return self._dock

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        if self._running:
            return
        if _QT_IMPORT_ERROR is not None:
            raise HudUnavailableError(f"PyQt6 is unavailable ({type(_QT_IMPORT_ERROR).__name__})")
        try:
            app = QApplication.instance() or QApplication([])
            self._app = app
            app.setQuitOnLastWindowClosed(False)
            bridge = _HudBridge()
            self._bridge = bridge
            bridge.text_submitted.connect(self._emit_text)
            bridge.ptt_changed.connect(self._emit_ptt)
            bridge.stop_requested.connect(self._emit_stop)
            bridge.quit_requested.connect(app.quit)
            bridge.probe_requested.connect(self._run_probe)
            overlay = OverlayWindow(self._state)
            dock = DockWindow(bridge)
            self._overlay = overlay
            self._dock = dock
            overlay.show()
            dock.show()
            self._running = True
        except Exception as exc:  # pragma: no cover - display server failures
            raise HudUnavailableError(f"HUD could not start ({type(exc).__name__}: {exc})") from exc

    def run_loop(self) -> None:
        """Block the calling (main) thread in the Qt event loop until ``stop()``."""

        app = self._app
        if app is not None:
            app.exec()
        self._running = False

    def _emit_text(self, text: str) -> None:
        if self._on_text is not None:
            self._on_text(text)

    def _emit_ptt(self, pressed: bool) -> None:
        self.set_listening(pressed)
        if self._on_ptt is not None:
            self._on_ptt(pressed)

    def _emit_stop(self) -> None:
        if self._on_stop is not None:
            self._on_stop()

    def _run_probe(self) -> None:
        result: dict[str, Any] = {}
        try:
            if self._overlay is not None:
                self._overlay.grab()
            if self._dock is not None:
                self._dock.grab()
                result["status_text"] = self._dock.status_label.text()
                result["ptt_text"] = self._dock.ptt_button.text()
            result["painted"] = True
        except Exception as exc:  # pragma: no cover - reported to the caller
            result["painted"] = False
            result["error"] = f"{type(exc).__name__}: {exc}"
        self._probe_result = result
        self._probe_done.set()

    def probe(self, timeout: float = 3.0) -> dict[str, Any]:
        """Render both windows once (useful for headless checks)."""

        if self._bridge is None or not self._running:
            return {"painted": False, "error": "HUD is not running"}
        from PyQt6.QtCore import QThread

        if self._app is not None and QThread.currentThread() == self._app.thread():
            self._run_probe()
            return dict(self._probe_result)
        self._probe_done.clear()
        self._bridge.probe_requested.emit()
        if not self._probe_done.wait(timeout):
            return {"painted": False, "error": "timed out"}
        return dict(self._probe_result)

    def cursor_moved(self, x: float, y: float) -> None:
        self._state.set_cursor(x, y)

    def click(self, x: float, y: float, button: str = "left") -> None:
        self._state.click(x, y, button)

    def annotate(self, x: float, y: float, shape: str = "ring", label: str = "", *, ttl: float = 3.0) -> int:
        return self._state.annotate(x, y, shape, label, ttl=ttl).annotation_id

    def clear_annotations(self) -> None:
        self._state.clear_annotations()

    def set_status(self, text: str) -> None:
        if self._bridge is not None:
            self._bridge.status_changed.emit(text)

    def set_listening(self, listening: bool) -> None:
        if self._bridge is not None:
            self._bridge.listening_changed.emit(listening)

    def set_speaking(self, speaking: bool) -> None:
        if self._bridge is not None:
            self._bridge.speaking_changed.emit(speaking)

    def stop(self) -> None:
        if self._bridge is not None and self._app is not None:
            self._bridge.quit_requested.emit()
        self._running = False


__all__ = ["DockWindow", "HudRuntime", "HudUnavailableError", "OverlayWindow"]
