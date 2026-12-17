# Desktop Cursor Agent — Phase 3: Native Hot Path and Batching

Type or speak a request; a `gemini-live-1` session sees the active monitor (adaptive JPEG stream), can move the real mouse cursor and click using normalized 0-1000 coordinates, press shortcuts, paste text, focus or launch apps, run guarded step batches, and draws a click-through overlay on top of the desktop.

This is Phases 1–3 from `../PLAN.md`: text and push-to-talk voice on one live WebSocket session, a PyQt6 click-through HUD (cursor halo, click ripples, `annotate_screen` rings), a floating text/mic dock, the double-Esc / pointer-move kill switch, adaptive frame gating, a C++20 native helper (XShm/XTest/uinput on Linux, DXGI Desktop Duplication/SendInput on Windows), a pruned AT-SPI2/UIA accessibility tree, and speculative `execute_batch` with per-step kill-switch and expected-window guards. Approvals, playbooks, and WebRTC are not part of this build.

## Requirements

- Python 3.11+
- A Gemini API key with access to `gemini-live-1` (a paid-tier key)
- A Windows or X11 Linux desktop session for screen capture, mouse input, and the overlay
- PyQt6 plus system OpenGL (`libGL`) and audio (`libportaudio`) libraries for the HUD and voice
- Optional native helper: g++ with C++20 and X11/Xext development headers on Linux (`libX11-dev`, `libxext-dev`); libXtst at runtime for XTest input (otherwise XSendEvent fallback or `/dev/uinput`), and libatspi at runtime for the AT-SPI2 tree
- Network access to `generativelanguage.googleapis.com`

Build the optional native helper (the Python orchestrator falls back to `mss`/`pynput` when it is absent):

```bash
make -C desktop-agent/native_core          # builds native_core/build/cursor-native
make -C desktop-agent/native_core test     # native JSON/key unit tests
```

`DESKTOP_AGENT_NATIVE_BIN` overrides the helper path. On Windows use `mingw32-make`/`make` with a C++20 compiler and link `d3d11`, `dxgi`, `ole32`, `uuid`.

On Linux, `pynput` requires X11; Wayland input is not supported in Week 1. On Windows the process enables DPI awareness so `mss` and `pynput` share physical pixel coordinates.

## Install and run

```bash
cd desktop-agent
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
export GEMINI_API_KEY=...        # GOOGLE_API_KEY also works
desktop-agent
```

Examples:

```bash
desktop-agent                     # full HUD + voice + adaptive capture, thinking low
desktop-agent --no-screen         # text-only; no capture and no click tool
desktop-agent --no-hud --no-voice # terminal-only text mode
desktop-agent --push-to-talk ctrl+alt+space --no-adaptive
desktop-agent --fps 0.5 --quality 65 --thinking-level minimal
desktop-agent --native-capture --native-input   # XShm/DXGI capture + XTest/uinput/SendInput input
python -m cursor_agent            # equivalent to desktop-agent
```

At the `you> ` prompt, type a request and press Enter. Use `/quit` or `/exit` (or Ctrl+D) to leave. Model replies appear on standard output; `[agent]` connection status and `[tool]` click reports are interleaved there so you can see every action.

Voice and HUD controls:

- Hold `Ctrl+D` (or the dock's Hold-to-talk button) to talk; the mic is muted otherwise. Model audio plays at 24 kHz on the same WebSocket session, and text input interrupts in-flight speech.
- Double-tap `Esc` within 600 ms, move the mouse more than 80 px while armed, or press the dock's Stop button to abort the batch, flush playback, and end the session.
- With adaptive gating on, capture drops to 0.2 FPS while idle and bursts to 4 FPS for 1 s after a click or foreground-window change.
- Tools: `move_and_click`, `press_hotkey(keys)`, `clipboard_paste(text)`, `focus_or_launch(app_name)`, `annotate_screen`, and `execute_batch`. `execute_batch` runs 1-5 ordered steps, validating all steps first, checking the kill switch and optional `expected_window` before each step, waiting `settle_ms` (default 30 ms) between steps, and stopping on the first mismatch, abort, or error.
- If no display is available on Linux, the HUD is skipped with a message and the terminal session continues.

If the display cannot be opened, the session prints `screen capture disabled (...)` and continues text-only without the click tool. A missing or rejected API key exits with code 2 or 1 and a plain error.

## Configuration

| Setting | Environment variable | Default |
| --- | --- | --- |
| API key | `GEMINI_API_KEY` (fallback `GOOGLE_API_KEY`) | required |
| Model | `GEMINI_MODEL` / `--model` | `gemini-live-1` |
| Thinking level | `GEMINI_THINKING_LEVEL` / `--thinking-level` | `low` (`minimal`, `low`, `medium`, `high`) |
| API base | `GEMINI_API_BASE` | `https://generativelanguage.googleapis.com/v1beta` |
| WebSocket URL | `GEMINI_LIVE_WS_URL` | derived: `<ws(s)>://<api base host>/v1beta/interactions/live` |
| Frame rate | `DESKTOP_AGENT_FPS` / `--fps` | `1.0` (must be in `(0, 1]`) |
| JPEG quality | `DESKTOP_AGENT_JPEG_QUALITY` / `--quality` | `70` (1-95) |
| Downscale box | code/`Settings` | 1280x720, fit inside, never upscale |
| Adaptive gating | `DESKTOP_AGENT_ADAPTIVE` / `--no-adaptive` | on |
| Idle / burst FPS | `DESKTOP_AGENT_IDLE_FPS`, `DESKTOP_AGENT_BURST_FPS` / `--idle-fps`, `--burst-fps` | `0.2` / `4.0` |
| Burst window | `DESKTOP_AGENT_BURST_SECONDS` | `1.0` s |
| Push-to-talk key | `DESKTOP_AGENT_PTT` / `--push-to-talk` | `ctrl+d` |
| Double-Esc window | `Settings.esc_double_tap_seconds` | `0.6` s |
| Kill-switch move | `Settings.kill_move_pixels` | `80` px |
| Audio chunk | `Settings.audio_chunk_ms` | `40` ms (16 kHz PCM16 in, 24 kHz out) |

The API key is sent only as the `x-goog-api-key` header to the configured Gemini host. It is never placed in a URL or printed. Live interactions are created with `store: false`.

## Layout

```text
desktop-agent/
├── orchestrator/
│   ├── cursor_agent/
│   │   ├── config.py         # settings and validation
│   │   ├── protocol.py       # Live Interactions event builders/parser
│   │   ├── live_client.py    # REST create, WebSocket, reconnect, backpressure, dedupe
│   │   ├── capture.py        # mss source, JPEG encoder, FrameGate adaptive streamer
│   │   ├── input_control.py  # monitors, normalized coordinate mapping, pynput backend
│   │   ├── native_bridge.py  # persistent C++ helper client, NativeScreenSource, NativeInputBackend
│   │   ├── actions.py        # hotkey, clipboard, foreground snapshot, focus-or-launch backends
│   │   ├── accessibility.py  # AT-SPI2/UIA reader and pruned JSON tree with bounding boxes
│   │   ├── audio.py          # 16 kHz push-to-talk mic, 24 kHz playback, VoiceController
│   │   ├── kill_switch.py    # double-Esc, armed pointer-move abort, global hotkeys
│   │   ├── window_tracker.py # foreground-window change trigger for the frame gate
│   │   ├── tools.py          # tool registry, move/click/hotkey/paste/focus/batch, validation, cache
│   │   ├── session.py        # CLI loop, event routing, tool dispatch, shutdown
│   │   └── cli.py            # desktop-agent entry point (main-thread Qt HUD + worker session)
│   └── tests/                # unit, integration, protocol-server, audio, HUD, CLI, native, Phase 3 tests
├── native_core/              # C++20 helper: src/ (json, X11, Win32, stub), tests/, Makefile, build/
├── overlay_ui/               # Qt-independent HUD state + PyQt6 click-through overlay/dock
└── playbooks/                # reserved for Phase 4 (empty)
```

## Native helper and accessibility

- `native_core/build/cursor-native` speaks JSON lines on stdin/stdout: `ping`, `info`, `pointer`, `grab`, `move`, `click`, `hotkey`, `type`, `clipboard_set`, `clipboard_get`, `foreground`, `windows`, `focus`, `tree`, `quit`. `grab` replies with a JSON header (`binary: N`) followed by `N` raw BGRA bytes and a newline.
- Linux (`platform_x11.cpp`): XShm capture with XGetImage fallback, XTest input loaded via `dlopen("libXtst.so.6")`, `/dev/uinput` input when `CURSOR_NATIVE_INPUT=uinput` (or when XTest is missing), XSendEvent fallback, X11 `CLIPBOARD` selection serving/reading, EWMH foreground/window list/focus.
- Windows (`platform_win32.cpp`): DXGI Desktop Duplication capture, `SendInput` mouse/keyboard/unicode input, Win32 clipboard, `EnumWindows` focus, and an IUIAutomation (`ControlViewWalker`) tree.
- Accessibility on Linux (`accessibility.py`) reads the AT-SPI2 tree through `libatspi.so.0` via ctypes (no PyGObject needed) and prunes it to visible, on-monitor interactive/context nodes with pixel bounds, centers, and 0-1000 normalized centers. On Windows the tree comes from the helper's UIA `tree` command. Call `read_accessibility_tree(monitor)` to get the pruned JSON; when the accessibility bus is unavailable it returns `available: false` with an error instead of failing.

## Live protocol used

1. `POST /v1beta/interactions` with `model`, `store: false`, `system_instruction`, `generation_config.thinking_level`, and the tool declarations; no `input`. The response `id` names the live interaction.
2. WebSocket `wss://.../v1beta/interactions/live`; the first frame is `{"event_type":"interaction.connect","id":"..."}`. The server answers `interaction.connected`.
3. Text turns are `{"event_type":"input","content":[{"type":"text","text":"..."}]}`. Screen frames are `{"event_type":"input.video.append","mime_type":"image/jpeg","data":"<base64>","stream_id":"screen"}`, limited to one frame per second per stream.
4. Model text arrives as `step.start` / `step.delta` (`delta.type == "text"`) / `step.stop`. Tool calls arrive as `function_call` with `call_id`, `name`, and `arguments`; the client replies with `function_result`.
5. Voice uses the same session with `audio_config.vad_mode = "manual"`: push-to-talk sends `input.audio.append` (16 kHz PCM16, 40 ms chunks; released mic sends `audio_stream_end`), and model speech arrives as `output.audio.start` / `output.audio.append` (24 kHz PCM16) / `output.audio.stop` or `output.interrupted`. Tool results and text turns are unchanged. `annotate_screen(x, y, shape, label)` draws a temporary ring/arrow in the overlay.

Delivery and failure behavior:

- Server output is deduped by server `event_id` (bounded 4,096-entry set), so a reconnect replay is processed once.
- On a drop or `interaction.requires_reconnection`, the client reconnects with the same interaction id using exponential backoff with full jitter; no second interaction is created.
- Client inputs are at-most-once across a drop; no public input acknowledgment exists. A function call replayed by the server with the same `call_id` returns the cached result and does not click again.
- Outbox: 32 events. Frames are dropped when the outbox is full or inside the 1 FPS window. Text and tool results wait up to 2 s for space, then fail with a visible message. Inbound buffer: 256 events. Max JPEG 400 KiB, text 8,000 chars, inbound message 2 MiB. One active socket per client.
- WebSocket ping is sent every 20 s with a 20 s pong timeout.

## Tests

```bash
cd desktop-agent
.venv/bin/pytest
```

The suite uses a local test server that implements the same REST + WebSocket contract, a fake screen source, and a fake input backend. It covers:

- protocol builders/parser and create payload shape
- JPEG downscale/encode and the 1 FPS streamer
- 0-1000 mapping, multi-monitor and negative-origin monitors, click validation
- tool idempotence per `call_id`
- create retry, reconnect/resume, replay dedupe, terminal completion, fatal protocol errors
- bounded outbox, frame rate limiting, and backpressure
- two clients delivering turns in under a second and the server surviving a vanished client
- `AgentSession` end-to-end click flow, no-screen mode, and headless fallback
- a real `python -m cursor_agent` subprocess completing a text turn (with the offscreen Qt HUD when `QT_QPA_PLATFORM=offscreen`)
- 16 kHz capture / 24 kHz playback event handling, voice state transitions, and interrupt latency under 50 ms
- double-Esc, armed 80 px pointer move, idempotent trigger, and kill-switch latency under 50 ms
- `FrameGate` 0.2 FPS idle / 4 FPS burst and a frame within 120 ms of a trigger
- click-through overlay flags, cursor halo, click ripples, `annotate_screen` rings, dock text/PTT callbacks, all under offscreen Qt
- end-to-end session test covering voice, annotation, click ripples, adaptive bursts, and the Stop button
- native helper client round trips, binary grab framing, timeout/unavailable paths, screen/input backend adapters, and the built helper's CLI flags
- tool registry: `press_hotkey`, `clipboard_paste`, `focus_or_launch`, validation and error mapping
- `execute_batch`: 5-step ordering, upfront validation, kill-switch aborts before the next step, `expected_window` mismatch and provider-unavailable aborts, step-failure stop, annotate support, and per-step latency under 20 ms
- accessibility pruning: bounds clamping, hidden/zero-size/off-screen drops, depth/node caps, name truncation, normalization, and provider failure handling

Native helper unit tests: `make -C desktop-agent/native_core test`. With an offscreen Qt HUD in a headless container, run pytest with `LD_LIBRARY_PATH` pointing at the extracted `libGL`/`libportaudio` libraries as in Phase 2.

## Known Phase 3 limits

- Live Gemini, a real display server, real `mss`/`pynput`, and a visible desktop overlay require hardware and a desktop, so the automated suite uses fakes and an offscreen Qt HUD. The X11 XShm capture, XTest/uinput injection, X11 clipboard serving, and live AT-SPI2 tree were compiled/unit-tested but not exercised against a real display or accessibility bus in this sandbox.
- The Windows DXGI/SendInput/UIA backend is guarded by `#ifdef _WIN32` and was not compiled in this Linux environment.
- XTest input is loaded dynamically from `libXtst.so.6`; without it, clicks/keys fall back to XSendEvent (best effort) or `/dev/uinput` when writable.
- The native helper exposes one combined monitor on X11 (root window size, DPI-derived scale); multi-monitor enumeration is implemented for Windows.
- Approvals, privacy blocklist, SQLite playbooks, and WebRTC arrive in Phase 4.
