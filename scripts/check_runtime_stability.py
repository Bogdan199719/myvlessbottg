#!/usr/bin/env python3
"""Regression checks for bot lifecycle and bounded subscription workers."""

from __future__ import annotations

import asyncio
import signal
import threading
import time
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher

from shop_bot.bot_controller import BotController
from shop_bot.webhook_server import subscription_api


class _ReturningDispatcher:
    async def start_polling(self, _bot, *, handle_signals, close_bot_session) -> None:
        assert handle_signals is False, "Polling must preserve application signal handlers"
        assert close_bot_session is False
        return None


class _FailingCloseBot:
    @property
    def session(self):
        return self

    async def close(self) -> None:
        raise RuntimeError("expected close failure")


async def _check_bot_state_resets_after_close_failure() -> None:
    controller = BotController()
    controller.shop_is_running = True
    controller.shop_bot = _FailingCloseBot()
    controller.shop_dp = _ReturningDispatcher()

    await controller._start_polling(
        controller.shop_bot,
        controller.shop_dp,
        "ShopBot",
    )

    assert not controller.shop_is_running
    assert controller.shop_bot is None
    assert controller.shop_dp is None
    assert controller.shop_task is None

    previous_bot = object()
    replacement_bot = object()
    controller.shop_bot = replacement_bot
    controller.shop_is_running = True
    controller._reset_bot_state("ShopBot", expected_bot=previous_bot)
    assert controller.shop_bot is replacement_bot
    assert controller.shop_is_running


async def _check_real_dispatchers_preserve_shutdown_handler() -> None:
    controller = BotController()
    received = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, received.set)
    entered = [asyncio.Event(), asyncio.Event()]
    bots = [Bot(token=f"{index + 123456}:" + "x" * 35) for index in range(2)]
    dispatchers = [Dispatcher(), Dispatcher()]
    tasks = []

    async def polling(marker, **kwargs):
        entered[marker].set()
        await asyncio.Event().wait()

    async def shop_polling(**kwargs):
        await polling(0, **kwargs)

    async def support_polling(**kwargs):
        await polling(1, **kwargs)

    controller.shop_bot, controller.support_bot = bots
    controller.shop_is_running = controller.support_is_running = True
    try:
        with (
            patch.object(dispatchers[0], "_polling", new=shop_polling),
            patch.object(dispatchers[1], "_polling", new=support_polling),
            patch.object(bots[0], "close", new_callable=AsyncMock) as api_close_shop,
            patch.object(bots[1], "close", new_callable=AsyncMock) as api_close_support,
        ):
            tasks = [
                asyncio.create_task(controller._start_polling(bot, dp, name))
                for bot, dp, name in zip(bots, dispatchers, ("ShopBot", "SupportBot"))
            ]
            await asyncio.wait_for(asyncio.gather(*(e.wait() for e in entered)), 2)
            signal.raise_signal(signal.SIGTERM)
            await asyncio.wait_for(received.wait(), 2)
            await asyncio.wait_for(
                asyncio.gather(*(dp.stop_polling() for dp in dispatchers)), 2
            )
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 2)
            api_close_shop.assert_not_called()
            api_close_support.assert_not_called()
            assert not controller.shop_is_running
            assert not controller.support_is_running
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for bot in bots:
            await bot.session.close()
        loop.remove_signal_handler(signal.SIGTERM)


def _check_subscription_worker_capacity_is_bounded() -> None:
    release_workers = threading.Event()

    def blocked_call() -> None:
        release_workers.wait(timeout=2)

    try:
        for _ in range(4):
            assert subscription_api._call_with_timeout(blocked_call, 0.01) is None

        started_at = time.monotonic()
        assert subscription_api._call_with_timeout(blocked_call, 0.01) is None
        assert time.monotonic() - started_at < 0.1
    finally:
        release_workers.set()


def main() -> int:
    asyncio.run(_check_bot_state_resets_after_close_failure())
    asyncio.run(_check_real_dispatchers_preserve_shutdown_handler())
    _check_subscription_worker_capacity_is_bounded()
    print("Runtime stability checks: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
