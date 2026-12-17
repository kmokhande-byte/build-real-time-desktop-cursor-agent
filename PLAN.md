# PLAN — Real-Time Desktop Cursor Agent

## Goal and users
A desktop operator (developer, power user, accessibility user) types a request in a terminal and a Gemini Live model sees their primary screen, then answers and clicks the screen by moving the real cursor. Week 1 proves the live loop: 1 FPS JPEG screen frames flow to a persistent Gemini Live WebSocket session, text turns and function calls flow both ways, and `move_and_click` lands on a normalized 0-1000 point. Working means a user with `GEMINI_API_KEY` and a desktop session can run `desktop-agent`, ask "click the Save button", and see the cursor click the right spot.

## Scope
In scope (Week 1):
- Repository layout for `desktop-agent/` and a Python 3.11 package under `orchestrator/`.
- Live Interactions session over WebSocket: REST create, `interaction.connect`, text turns, 1 FPS `input.video.append` JPEG frames, `function_call` / `function_result`, reconnect with replay dedupe.
- `mss` capture downscaled to fit 1280x720 and JPEG-encoded at quality 70; `pynput` normalized 0-1000 clicking on the monitor being streamed.
- Text CLI, one tool (`move_and_click`), tests, and a local protocol test server.

Out of scope until later weeks: audio/voice, PyQt overlay HUD, kill switch, approval gate, privacy blocklist, SQLite playbooks, C++/Rust natives, batched actions, WebRTC, other tools.

## Architecture
Stack: Python 3.11 `asyncio`; `websockets` for the live socket; `httpx` for the REST create call; `mss` + `Pillow` for capture/JPEG; `pynput` for cursor input; `argparse` for the CLI. One language keeps Week 1 debuggable; the native modules slot in behind the same interfaces in Week 3.

Components and interfaces:
- `config.py`: environment and CLI settings, defaults, validation.
- `protocol.py`: wire event builders, server event parser, size/field validation.
- `live_client.py`: interaction creation, WebSocket connect/reconnect, heartbeats, bounded send queue, inbound event buffer, event dedupe, connection-limit of one socket.
- `capture.py`: `ScreenSource` (real `mss`), monitor topology, `ScreenStreamer` at a capped 1 FPS, JPEG sizing.
- `input_control.py`: `InputBackend` (`pynput`), normalized coordinate mapping onto a monitor, click settling.
- `tools.py`: `move_and_click` argument validation, tool registry, per-`call_id` result cache, function-result encoding.
- `session.py` / `cli.py`: wires modules, routes events, prints text, handles stdin, disconnect, and exits.

Live protocol decisions:
- Transport and delivery guarantees: WebSocket `/v1beta/interactions/live` because the interaction needs bidirectional events and server-initiated function calls. Client input and frames are at-most-once across a drop (no public input ack exists); server output is at-least-once across reconnect and deduped to effectively-once using server `event_id`. Video frames are droppable by design; text turns are refused when the bounded outbox stays full; tool calls are idempotent by `call_id` using a result cache.
- Message schema and versioning: Live wire events use the server's `event_type` contract in `v1beta`; every normalized server event carries `schema_version = 1`, its `event_type`, `event_id` if supplied, and a local `received_at`. Unknown server event types are ignored, not fatal. Request payloads are built only by typed builders, so unknown fields are never sent.
- Authority model and conflict handling: Gemini owns conversation state and tool-call ordering; the desktop is authoritative for pixels, cursor position, and click effects. There is no shared mutable document, so no CRDT is needed. The client validates tool arguments, clamps normalized coordinates to the streamed monitor, and reports errors back as `function_result` with `is_error`.
- Scale-out and fan-out: One CLI process owns one interaction at a time on one socket; no server is hosted. Reconnect always reuses the same interaction id; a new interaction is created only at startup. Fan-out to multiple sessions is separate interactions, tested with two concurrent clients; no cross-client broadcast exists.
- Resume: on `interaction.requires_reconnection`, close, reconnect with the same interaction id, and consume replayed events; a bounded seen-id set drops duplicates. If the server requests a cursor in a later API revision, the connect builder is the single place to add it.
- Backpressure and limits: outbox max 32 events; frames are dropped when full or when under 1.0 s since the last frame per stream; inbound buffer max 256 events with a reader that never blocks the socket; max JPEG 400 KiB, text 8,000 chars, inbound message 2 MiB; one socket per client; ping every 20 s with a 20 s timeout.

Data model: `ServerEvent`, `InteractionInfo`, `Monitor`, `CapturedFrame`, `MoveAndClickArgs`, `ToolResult`. No database in Week 1.

Secrets and hosting: `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) comes from the environment or Vault; it is sent only in the `x-goog-api-key` header to the Gemini host and never logged. Runs locally on the user's desktop; no server deployment.

Risks and assumptions:
- The dev container has no display and no Gemini key, so real device clicks and live Gemini are verified by the user on a desktop; tests cover the real code paths with a local protocol server and a fake input backend.
- Live Interactions is new; `event_id` replay behavior is assumed from the protocol types. Dedupe makes a full replay safe, and a missing id falls back to per-event handling.
- `pynput` needs X11 on Linux; Wayland input is out of scope for Week 1.
- `mss` reports physical pixels. On Windows the process is made DPI-aware before capture so stored monitor bounds and `pynput` coordinates share one pixel space; no second scaling is applied.

## Phase 1: Python Live MVP
Goal: a working text-driven screen agent loop over one Gemini Live WebSocket session.
- [x] Create the repository layout and installable `desktop-agent` package.
- [x] Build versioned protocol events and the Live Interactions client with bounded queues, heartbeats, and reconnect/resume dedupe.
- [x] Stream 1 FPS JPEG frames from `mss` and execute normalized 0-1000 clicks through `pynput`.
- [x] Provide the text CLI with tool dispatch, status output, and clean shutdown.
- [x] Prove protocol, reconnect replay, two-client delivery, vanished-client survival, backpressure, capture, and click mapping with automated tests.

Acceptance: tests pass; with a key and display, `desktop-agent` streams frames, answers a text request, and clicks the requested screen point.

## Phase 2: Voice and Click-Through HUD
Goal: push-to-talk voice and a visible agent layer without changing the live protocol.
- [x] Add 16 kHz PCM microphone capture and 24 kHz audio playback on the same WebSocket session.
- [x] Add the click-through PyQt6 overlay with cursor halo, click ripples, and `annotate_screen` rings.
- [x] Add the floating text/mic dock, push-to-talk key, and double-Esc kill switch.
- [x] Add adaptive frame gating (idle 0.2 FPS, burst after click or window change) and verify interrupt and kill-switch latency.

Acceptance: the model hears push-to-talk speech, its annotation appears while the user's clicks still reach the app, and Esc-Esc aborts in under 50 ms.

## Phase 3: Native Hot Path and Batching
Goal: move capture, UI grounding, and input into the native core.
- [x] Build the C++20 or Rust helper for DXGI Desktop Duplication or PipeWire/XShm and SendInput/uinput.
- [x] Read the UIA/AT-SPI2 accessibility tree into pruned JSON with bounding boxes.
- [x] Add speculative `execute_batch` with per-step kill-switch and expected-window abort guards.
- [x] Add hotkey, clipboard paste, and focus-or-launch tools behind the same registry.

Acceptance: a five-step batch either completes or aborts on a window change, with local input latency under 20 ms.

## Phase 4: Safety, Memory, and WebRTC
Goal: production-safe operation with approvals, privacy, and lower-latency transport.
- [x] Add the sensitive-action approval gate and terminal-window checks before consequential tools.
- [x] Add the window-title privacy blocklist that pauses video streaming.
- [x] Add the SQLite playbook cache keyed by foreground process.
- [x] Upgrade the live transport to WebRTC and run the 20-icon accuracy, interrupt, kill-switch, and approval verification suite.

Acceptance: sensitive actions wait for explicit approval, blocked titles stop video, and the full verification suite meets its latency and accuracy targets.
