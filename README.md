# Desktop Cursor Agent

This repository contains Phases 1–3 of the real-time desktop cursor agent in [`desktop-agent/`](desktop-agent/) (Python Live MVP, voice and click-through HUD, and the C++20 native hot path with batching), with the architecture and later phases in [`PLAN.md`](PLAN.md).

Quick start:

```bash
cd desktop-agent
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
export GEMINI_API_KEY=...
desktop-agent
```

See [`desktop-agent/README.md`](desktop-agent/README.md) for configuration, protocol behavior, and tests.
