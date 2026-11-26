#!/usr/bin/env python3
"""Check support reply delivery with fake Telegram calls and persistence."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import CopyMessage

from shop_bot.bot import support_handlers as support


async def main():
    method = CopyMessage(chat_id=101, from_chat_id=-100123, message_id=5)
    cases = [
        (None, None),
        (
            TelegramForbiddenError(method, "Forbidden: bot was blocked by the user"),
            "Пользователь заблокировал бота поддержки",
        ),
        (
            TelegramForbiddenError(method, "Forbidden: user is deactivated"),
            "Аккаунт пользователя удалён или деактивирован",
        ),
        (
            TelegramBadRequest(method, "Bad Request: chat not found"),
            "нажать /start",
        ),
        (
            TelegramForbiddenError(method, "bot can't initiate conversation with a user"),
            "нажать /start",
        ),
        (RuntimeError("synthetic private error"), "Попробуйте позже"),
    ]
    for error, expected_notice in cases:
        message = SimpleNamespace(
            chat=SimpleNamespace(id=-100123),
            message_thread_id=7,
            from_user=SimpleNamespace(id=202, full_name="Operator"),
            message_id=5,
            content_type="text",
            text="Synthetic reply",
            caption=None,
            reply=AsyncMock(),
        )
        bot = SimpleNamespace(id=303, copy_message=AsyncMock(side_effect=error))
        with (
            patch.object(support, "SUPPORT_GROUP_ID", -100123),
            patch.object(support, "_is_support_operator", AsyncMock(return_value=True)),
            patch.object(
                support.database,
                "get_support_ticket_by_thread",
                return_value={"ticket_id": 1, "user_id": 101},
            ),
            patch.object(support.database, "log_support_message", return_value=9) as log,
            patch.object(support.database, "update_support_message_delivery") as update,
        ):
            handler = support.get_support_router().message.handlers[-1].callback
            await handler(message, bot)
            log.assert_called_once()
            assert log.call_args.kwargs["text"] == "Synthetic reply"
            bot.copy_message.assert_awaited_once_with(
                chat_id=101, from_chat_id=-100123, message_id=5
            )
            if error:
                update.assert_called_once_with(9, "failed", support._error_text(error))
                message.reply.assert_awaited_once()
                notice = message.reply.call_args.args[0]
                assert expected_notice in notice
                assert "История сохранена в БД" in notice
                assert "synthetic private error" not in notice
            else:
                update.assert_called_once_with(9, "delivered")
                message.reply.assert_not_awaited()
    print("Support delivery checks: OK")


if __name__ == "__main__":
    asyncio.run(main())
