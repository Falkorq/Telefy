"""Pause gate serialization between the owner action and a live send."""

from __future__ import annotations

import asyncio

import pytest

from spotify_bot.db import Database
from spotify_bot.pause import PauseGate, PublishPaused


@pytest.mark.asyncio
async def test_pause_waits_for_an_inflight_send(db: Database) -> None:
    gate = PauseGate(db)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def send() -> None:
        async with gate.sending():
            entered.set()
            await release.wait()

    send_task = asyncio.create_task(send())
    await entered.wait()
    pause_task = asyncio.create_task(gate.set_paused(True))
    await asyncio.sleep(0)
    assert not pause_task.done()

    release.set()
    await send_task
    await pause_task
    assert await gate.is_paused() is True


@pytest.mark.asyncio
async def test_paused_gate_refuses_the_next_send(db: Database) -> None:
    gate = PauseGate(db)
    await gate.set_paused(True)

    with pytest.raises(PublishPaused):
        async with gate.sending():
            raise AssertionError("must not enter a paused send")
