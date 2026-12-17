from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable

import pytest

from mock_live_server import MockLiveServer

MakeServer = Callable[..., Awaitable[MockLiveServer]]


@pytest.fixture
async def make_server() -> AsyncIterator[MakeServer]:
    servers: list[MockLiveServer] = []

    async def _make(**kwargs) -> MockLiveServer:
        srv = MockLiveServer(**kwargs)
        await srv.start()
        servers.append(srv)
        return srv

    yield _make
    for srv in servers:
        await srv.stop()
