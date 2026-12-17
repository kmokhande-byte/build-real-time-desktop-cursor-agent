"""Command-line entry point for the desktop cursor agent (text, voice, HUD)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import threading
from collections.abc import Sequence

from . import __version__
from .capture import MssScreenSource
from .config import ConfigurationError, Settings, THINKING_LEVELS
from .input_control import enable_dpi_awareness
from .session import AgentSession


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="desktop-agent",
        description=(
            "Stream the active monitor to Gemini Live with a click-through overlay, floating text/mic "
            "dock, push-to-talk voice and a double-Esc kill switch. Requires GEMINI_API_KEY (or "
            "GOOGLE_API_KEY) and an X11/Windows desktop session."
        ),
        epilog=(
            "Examples:\n"
            "  desktop-agent\n"
            "  desktop-agent --no-screen --no-hud --no-voice --no-hotkeys\n"
            "  desktop-agent --push-to-talk ctrl+alt+space --no-adaptive\n"
            "\nType a request and press Enter, or use the dock. Hold the push-to-talk key to talk "
            "(mic is muted otherwise). Double-tap Esc or press Stop to abort. Use /quit to leave."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--model", help="Live model id (default: gemini-live-1 or GEMINI_MODEL)")
    parser.add_argument(
        "--thinking-level",
        choices=THINKING_LEVELS,
        help="Live Interactions thinking level (default: low or GEMINI_THINKING_LEVEL)",
    )
    parser.add_argument(
        "--fps",
        type=float,
        help="Screen frames per second, capped at 1.0 (default: 1.0 or DESKTOP_AGENT_FPS)",
    )
    parser.add_argument(
        "--quality",
        type=int,
        help="JPEG quality 1-95 (default: 70 or DESKTOP_AGENT_JPEG_QUALITY)",
    )
    parser.add_argument(
        "--no-screen",
        action="store_true",
        help="Do not capture the screen or offer the click tool; text/voice only session",
    )
    parser.add_argument(
        "--no-hud",
        action="store_true",
        help="Disable the click-through overlay and floating text/mic dock (PyQt6)",
    )
    parser.add_argument(
        "--no-voice",
        action="store_true",
        help="Disable microphone capture and model audio playback",
    )
    parser.add_argument(
        "--no-hotkeys",
        action="store_true",
        help="Disable global push-to-talk and Esc hooks (dock Stop button still works)",
    )
    parser.add_argument(
        "--no-adaptive",
        action="store_true",
        help="Stream at a fixed --fps instead of idle 0.2 FPS with bursts after clicks/window changes",
    )
    parser.add_argument("--idle-fps", type=float, help="Idle frame rate (default: 0.2)")
    parser.add_argument("--burst-fps", type=float, help="Burst frame rate after activity (default: 4.0)")
    parser.add_argument(
        "--native-capture",
        action="store_true",
        help="Capture with the C++20 native helper (XShm on X11, DXGI on Windows)",
    )
    parser.add_argument(
        "--native-input",
        action="store_true",
        help="Inject clicks and keys with the C++20 native helper (XTest/uinput, SendInput on Windows)",
    )
    parser.add_argument(
        "--push-to-talk",
        help="pynput hotkey for push-to-talk (default: ctrl+d or DESKTOP_AGENT_PTT)",
    )
    parser.add_argument(
        "--transport",
        choices=("websocket", "webrtc"),
        help="Live transport (default: websocket; webrtc uses WebRTC data channels)",
    )
    parser.add_argument(
        "--no-approvals",
        action="store_true",
        help="Disable the sensitive-action approval gate (not recommended)",
    )
    parser.add_argument(
        "--approval-timeout",
        type=float,
        default=None,
        help="Seconds to wait for a sensitive-action approval (default: 120)",
    )
    parser.add_argument(
        "--blocklist",
        help="Comma-separated extra window-title patterns that pause video streaming",
    )
    parser.add_argument(
        "--no-playbooks",
        action="store_true",
        help="Disable the SQLite playbook cache",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        settings = Settings.from_env(
            model=args.model,
            thinking_level=args.thinking_level,
            fps=args.fps,
            jpeg_quality=args.quality,
            adaptive_gating=False if args.no_adaptive else None,
            idle_fps=args.idle_fps,
            burst_fps=args.burst_fps,
            push_to_talk=args.push_to_talk,
            transport=args.transport,
            approval_enabled=False if args.no_approvals else None,
            approval_timeout=args.approval_timeout,
            playbook_enabled=False if args.no_playbooks else None,
        )
        settings.require_api_key()
    except ConfigurationError as exc:
        print(f"desktop-agent: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    enable_dpi_awareness()
    interactive = bool(getattr(sys.stdin, "isatty", lambda: False)())

    voice_factory = None
    if not args.no_voice:
        from .audio import SoundDeviceMicrophone, SoundDeviceSpeaker, VoiceController

        def voice_factory(client: object, on_state: object) -> VoiceController:
            return VoiceController(
                client,
                SoundDeviceMicrophone(),
                SoundDeviceSpeaker(),
                chunk_ms=settings.audio_chunk_ms,
                on_state=on_state,
            )

    hotkeys_factory = None
    if not args.no_hotkeys:
        from .kill_switch import HotkeyListener

        def hotkeys_factory(kill_switch: object, on_ptt: object) -> HotkeyListener:
            return HotkeyListener(
                kill_switch,
                push_to_talk=settings.push_to_talk,
                on_ptt_press=lambda: on_ptt(True),
                on_ptt_release=lambda: on_ptt(False),
            )

    window_tracker_factory = None
    if not args.no_adaptive:
        from .window_tracker import WindowTracker

        def window_tracker_factory(on_change: object) -> WindowTracker:
            return WindowTracker(on_change=on_change)

    screen_source_factory = None if args.no_screen else MssScreenSource
    playbook_store = None
    if not args.no_playbooks:
        from .playbooks import PlaybookStore

        playbook_path = os.environ.get("DESKTOP_AGENT_PLAYBOOK_DB")
        if playbook_path:
            try:
                playbook_store = PlaybookStore(playbook_path)
            except Exception as exc:
                print(f"desktop-agent: playbook cache disabled ({exc})", file=sys.stderr)
    input_backend = None
    if args.native_capture or args.native_input:
        from .native_bridge import NativeInputBackend, NativeScreenSource

        if args.native_capture and not args.no_screen:
            screen_source_factory = NativeScreenSource
        if args.native_input:
            input_backend = NativeInputBackend()

    session = AgentSession(
        settings,
        interactive=interactive,
        screen_source_factory=screen_source_factory,
        input_backend=input_backend,
        voice_factory=voice_factory,
        hotkeys_factory=hotkeys_factory,
        window_tracker_factory=window_tracker_factory,
        playbook_store=playbook_store,
    )

    hud = None
    headless = (
        sys.platform.startswith("linux")
        and not os.environ.get("DISPLAY")
        and not os.environ.get("WAYLAND_DISPLAY")
        and not os.environ.get("QT_QPA_PLATFORM")
    )
    if not args.no_hud and headless:
        print("desktop-agent: HUD disabled (no display detected)", file=sys.stderr)
    elif not args.no_hud:
        from overlay_ui.qt_hud import HudRuntime

        try:
            hud = HudRuntime(
                on_text=session.submit_hud_text,
                on_ptt=session.set_push_to_talk,
                on_stop=session.request_stop,
            )
            hud.start()
        except Exception as exc:
            print(f"desktop-agent: HUD disabled ({type(exc).__name__}: {exc})", file=sys.stderr)
            hud = None

    if hud is None:
        try:
            return asyncio.run(session.run())
        except KeyboardInterrupt:
            return 130

    session.attach_hud(hud)
    outcome: list[int] = []

    def run_session() -> None:
        try:
            outcome.append(asyncio.run(session.run()))
        except KeyboardInterrupt:
            outcome.append(130)
        except BaseException as exc:
            print(f"desktop-agent: session stopped ({type(exc).__name__}: {exc})", file=sys.stderr)
            outcome.append(1)

    worker = threading.Thread(target=run_session, name="agent-session", daemon=True)
    worker.start()
    try:
        hud.run_loop()
    except KeyboardInterrupt:
        session.request_stop()
        hud.stop()
    worker.join(timeout=5.0)
    if worker.is_alive():
        print("desktop-agent: session did not stop within 5s", file=sys.stderr)
        return 1
    return outcome[0] if outcome else 1
