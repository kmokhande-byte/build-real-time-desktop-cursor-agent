from __future__ import annotations

import asyncio
import os
import sys

import pytest

from cursor_agent import __version__
from cursor_agent.cli import main


def test_cli_help_lists_week1_flags(capsys) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["--help"])
    assert exc_info.value.code == 0
    output = capsys.readouterr().out
    for flag in ("--model", "--thinking-level", "--fps", "--quality", "--no-screen", "/quit"):
        assert flag in output


def test_cli_version(capsys) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["--version"])
    assert exc_info.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_cli_requires_api_key(monkeypatch, capsys) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    assert main(["--no-screen"]) == 2
    assert "GEMINI_API_KEY" in capsys.readouterr().err


def test_cli_rejects_fps_above_the_live_limit(monkeypatch, capsys) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    assert main(["--no-screen", "--fps", "2"]) == 2
    error = capsys.readouterr().err
    assert "fps must be in (0.0, 1.0]" in error


async def _read_until(stream: asyncio.StreamReader, needle: str, timeout: float = 6.0) -> str:
    buffer = ""

    async def _read() -> str:
        nonlocal buffer
        while needle not in buffer:
            chunk = await stream.read(1024)
            if not chunk:
                break
            buffer += chunk.decode("utf-8", "replace")
        return buffer

    return await asyncio.wait_for(_read(), timeout=timeout)


async def test_cli_subprocess_runs_a_real_text_turn_end_to_end(make_server) -> None:
    server = await make_server()
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "GEMINI_API_KEY",
            "GOOGLE_API_KEY",
            "GEMINI_MODEL",
            "GEMINI_API_BASE",
            "GEMINI_LIVE_WS_URL",
            "GEMINI_THINKING_LEVEL",
        }
    }
    env.update(
        {
            "GEMINI_API_KEY": "test-key",
            "GEMINI_API_BASE": f"http://127.0.0.1:{server.http_port}/v1beta",
            "GEMINI_LIVE_WS_URL": server.live_ws_url,
        }
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "cursor_agent",
        "--no-screen",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None
        process.stdin.write(b"hello from the subprocess\n")
        await process.stdin.drain()
        output = await _read_until(process.stdout, "echo: hello from the subprocess")
        assert "echo: hello from the subprocess" in output

        process.stdin.write(b"/quit\n")
        await process.stdin.drain()
        exit_code = await asyncio.wait_for(process.wait(), timeout=6.0)
        stderr = (await process.stderr.read()).decode("utf-8", "replace")
        assert exit_code == 0, stderr
        assert "connected" in stderr
        assert server.create_requests[0]["tools"] == []
        interaction = next(iter(server.interactions.values()))
        assert interaction.text_inputs == ["hello from the subprocess"]
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
