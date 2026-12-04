#!/usr/bin/env python3
"""Exercise expiry reminders with a synthetic DB and a fake Telegram bot."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


async def check_notifications(database, scheduler, time_utils):
    from shop_bot.bot import handlers, support_handlers
    from shop_bot.utils.subscription_rules import configured_trial_days, is_trial_xui_key
    from shop_bot.webhook_server.app import _key_is_trial_for_user

    now = time_utils.get_msk_now().replace(microsecond=0)
    database.register_user_if_not_exists(101, "synthetic-notifications", None)
    for value in (None, "invalid", "nan", "inf", "0", "-1"):
        assert configured_trial_days(value) == 1.0
    assert configured_trial_days("3") == 3.0
    legacy_trial = {
        "plan_id": 0,
        "created_date": now.isoformat(),
        "expiry_date": (now + timedelta(hours=30)).isoformat(),
    }
    assert is_trial_xui_key(legacy_trial)
    assert not is_trial_xui_key(
        {**legacy_trial, "expiry_date": (now + timedelta(hours=30, seconds=1)).isoformat()}
    )
    assert is_trial_xui_key(
        {**legacy_trial, "expiry_date": (now + timedelta(days=3)).isoformat()}, 3
    )
    assert is_trial_xui_key({"plan_id": 0})

    def keys_for(kind, expiry, count=3):
        return [
            {
                "user_id": 101,
                "key_id": index + 1,
                "plan_id": 0 if kind in {"trial", "free", "proxy"} else 27,
                "service_type": "mtg" if kind == "proxy" else "xui",
                "host_name": f"synthetic-{index}",
                "key_email": f"synthetic-global-{index}",
                "created_date": (
                    expiry - timedelta(days=1 if kind == "trial" else 30)
                ).isoformat(),
                "expiry_date": expiry.isoformat(),
            }
            for index in range(count)
        ]

    def reset():
        with sqlite3.connect(database.DB_FILE) as conn:
            conn.execute("DELETE FROM sent_notifications")

    async def run(keys, bot, *, disabled_hosts=(), fresh_keys=None):
        with (
            patch.object(scheduler.database, "get_all_keys", return_value=keys),
            patch.object(database, "get_user_keys", return_value=keys if fresh_keys is None else fresh_keys),
            patch.object(scheduler.database, "get_global_plan_ids", return_value={27}),
            patch.object(
                database,
                "get_all_hosts",
                return_value=[
                    {"host_name": name}
                    for name in {key["host_name"] for key in keys} - set(disabled_hosts)
                ],
            ),
        ):
            await scheduler.check_expiring_subscriptions(bot)

    with (
        patch.object(time_utils, "get_msk_now", return_value=now),
        patch.object(database, "get_setting", return_value="1"),
    ):
        # Exercise the real dispatcher and persisted deduplication for every
        # product, including free access retaining plan_id=0 and MTG plan_id=0.
        schedules = {
            "paid": {24, 1, 0, -72},
            "trial": {1, 0, -24},
            "free": {24, 1, 0, -72},
            "proxy": {24, 1, 0},
        }
        for kind, expected in schedules.items():
            for hours in (24, 1, 0, -24, -72, -168):
                reset()
                expiry = now + timedelta(hours=hours, minutes=-30)
                keys = keys_for(kind, expiry, count=1 if kind == "proxy" else 3)
                bot = SimpleNamespace(send_message=AsyncMock())
                await run(keys, bot)
                assert bot.send_message.await_count == int(hours in expected), (
                    kind, hours, "incorrect reminder chain or per-host duplicates"
                )
                await run(keys, bot)
                assert bot.send_message.await_count == int(hours in expected), (
                    kind, hours, "duplicate on next scheduler pass"
                )
                if kind != "proxy":
                    assert is_trial_xui_key(keys[0]) == (kind == "trial")
                    assert _key_is_trial_for_user(
                        keys[0], trial_duration_days=1
                    ) == (kind == "trial")
                else:
                    assert not is_trial_xui_key(keys[0])

        # A new absolute expiry starts its own cycle, even within the same
        # reminder window. The previous cycle must not suppress it.
        reset()
        bot = SimpleNamespace(send_message=AsyncMock())
        await run(keys_for("paid", now + timedelta(minutes=30)), bot)
        assert "30 мин." in bot.send_message.await_args.kwargs["text"]
        assert "МСК" in bot.send_message.await_args.kwargs["text"]
        later = now + timedelta(days=30)
        with patch.object(time_utils, "get_msk_now", return_value=later):
            await run(keys_for("paid", later + timedelta(minutes=30)), bot)
        assert bot.send_message.await_count == 2

        reset()
        bot = SimpleNamespace(send_message=AsyncMock())
        renewed_keys = keys_for("paid", now + timedelta(days=30))
        stale = keys_for("paid", now - timedelta(minutes=15))
        await run([stale[0], *renewed_keys[1:]], bot)
        await run(stale, bot, fresh_keys=renewed_keys)
        bot.send_message.assert_not_awaited()

        # A late cycle still sends the relevant pre-expiry message.
        await run(keys_for("paid", now + timedelta(hours=22)), bot)
        bot.send_message.assert_awaited_once()
        assert "22 часа" in bot.send_message.await_args.kwargs["text"]

        # Telegram/network failure is retried; it must not create a sent row.
        reset()
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("offline")))
        keys = keys_for("free", now + timedelta(minutes=30))
        await run(keys, bot)
        with sqlite3.connect(database.DB_FILE) as conn:
            assert conn.execute("SELECT COUNT(*) FROM sent_notifications").fetchone()[0] == 0
        bot.send_message.side_effect = None
        await run(keys, bot)
        assert bot.send_message.await_count == 2

        # Paid VPN suppresses old trial reminders, while proxy is independent.
        reset()
        bot = SimpleNamespace(send_message=AsyncMock())
        expiry = now + timedelta(minutes=30)
        await run(
            keys_for("paid", expiry)
            + keys_for("trial", expiry)
            + keys_for("proxy", expiry, count=1),
            bot,
        )
        assert bot.send_message.await_count == 2

        # A successful old per-host trial reminder suppresses the new grouped
        # flow during migration, including when the trial has several hosts.
        reset()
        bot = SimpleNamespace(send_message=AsyncMock())
        expiry = now + timedelta(minutes=30)
        database.mark_notification_sent(
            101, 1, scheduler._notification_type_for_expiry_cycle("expiry", expiry), 1
        )
        await run(keys_for("trial", expiry), bot)
        bot.send_message.assert_not_awaited()

        # Renewal updates the enabled servers and leaves historical keys on
        # disabled servers untouched.
        reset()
        bot = SimpleNamespace(send_message=AsyncMock())
        renewed = now + timedelta(days=30)
        disabled_key = {
            **keys_for("paid", expiry, count=1)[0],
            "key_id": 4,
            "host_name": "retired-server",
        }
        renewed_keys = keys_for("paid", renewed)
        keys = [disabled_key, *renewed_keys]
        await run(keys, bot, disabled_hosts={"retired-server"})
        bot.send_message.assert_not_awaited()
        await run([disabled_key], bot, disabled_hosts={"retired-server"})
        bot.send_message.assert_not_awaited()
        with patch.object(
            time_utils, "get_msk_now", return_value=renewed - timedelta(minutes=30)
        ):
            await run(keys, bot, disabled_hosts={"retired-server"})
        bot.send_message.assert_awaited_once()
        assert (
            renewed.strftime("%d.%m.%Y в %H:%M")
            in bot.send_message.await_args.kwargs["text"]
        )

        with (
            patch.object(
                database,
                "get_all_hosts",
                return_value=[{"host_name": key["host_name"]} for key in renewed_keys],
            ),
            patch.object(database, "get_user_keys", return_value=keys),
            patch.object(database, "get_global_plan_ids", return_value={27}),
            patch.object(handlers, "get_active_paid_keys", return_value=keys),
            patch.object(handlers, "get_global_plan_ids", return_value={27}),
        ):
            assert handlers.get_active_global_paid_keys(101) == renewed_keys
            summary = await support_handlers.get_user_summary(
                101, "synthetic-notifications"
            )
            assert "retired-server" not in summary
            assert f"до {renewed:%d.%m.%Y}; серверов: 3" in summary

    # All onboarding stages must agree with the trial setting in both copy
    # and buttons. This checks actual Telegram message payloads.
    for enabled in (False, True):
        with patch.object(scheduler, "_bool_setting", return_value=enabled):
            for hours in scheduler.ONBOARDING_IDLE_NOTIFY_HOURS:
                bot = SimpleNamespace(send_message=AsyncMock())
                assert await scheduler.send_idle_onboarding_notification(bot, 101, hours)
                payload = bot.send_message.await_args.kwargs
                callbacks = [
                    button.callback_data
                    for row in payload["reply_markup"].inline_keyboard
                    for button in row
                ]
                assert ("get_trial" in callbacks) == enabled
                assert "buy_subscription" in callbacks
                if not enabled:
                    text = payload["text"].lower()
                    assert all(word not in text for word in ("пробн", "бесплат", "без оплаты"))

    with patch.object(time_utils, "get_msk_now", return_value=now):
        registration = (now - timedelta(hours=3, minutes=5)).isoformat()
        with sqlite3.connect(database.DB_FILE) as conn:
            conn.executemany(
                "INSERT INTO users(telegram_id, registration_date, agreed_to_terms) VALUES (?, ?, 1)",
                [(user_id, registration) for user_id in range(1000, 1103)],
            )
            conn.execute(
                "INSERT INTO p2p_requests(request_id, user_id, submitted, created_at) VALUES (?, ?, 1, ?)",
                ("synthetic", 1000, now.isoformat()),
            )
            conn.execute("UPDATE users SET is_banned=1 WHERE telegram_id=1001")
        bot = SimpleNamespace(send_message=AsyncMock())
        await scheduler.check_idle_onboarding_users(bot)
        await scheduler.check_idle_onboarding_users(bot)
        assert bot.send_message.await_count == 101
        recipients = {call.kwargs["chat_id"] for call in bot.send_message.await_args_list}
        assert recipients == set(range(1002, 1103))


async def check_global_expiry_repair(database, scheduler, time_utils):
    now = time_utils.get_msk_now().replace(microsecond=0)
    target = time_utils.get_timestamp_ms(now + timedelta(days=30))
    for host, days in (("ready", 30), ("older", 1), ("expired", -1), ("disabled", 50)):
        assert database.add_new_key(
            101, host, f"id-{host}", f"synthetic-global-{host}",
            time_utils.get_timestamp_ms(now + timedelta(days=days)), "vless://synthetic", 27,
        )
    assert database.add_new_key(
        101, "proxy", "mtg-id", "synthetic-proxy", target - 3_600_000,
        "tg://proxy", 0, service_type="mtg",
    )

    async def provision(**values):
        assert values["host_name"] == "new"
        assert values["target_expiry_ms"] == target
        assert values["preserve_longer_expiry"] is False
        return {
            "email": values["email"], "client_uuid": "new-uuid",
            "expiry_timestamp_ms": target, "connection_string": "vless://synthetic",
        }

    with (
        patch.object(database, "get_all_hosts", return_value=[
            {"host_name": name} for name in ("ready", "older", "expired", "new")
        ]),
        patch.object(database, "get_global_plan_ids", return_value={27}),
        patch.object(scheduler.xui_api, "create_or_update_key_on_host_absolute_expiry", side_effect=provision) as create,
    ):
        await scheduler.auto_provision_new_hosts_for_global_users()
        await scheduler.auto_provision_new_hosts_for_global_users()
        create.assert_awaited_once()
    keys = {key["host_name"]: key for key in database.get_user_keys(101)}
    for host in ("ready", "older", "expired", "new"):
        assert time_utils.get_timestamp_ms(time_utils.parse_iso_to_msk(keys[host]["expiry_date"])) == target
    assert keys["expired"]["xui_client_uuid"] == "id-expired"
    assert time_utils.get_timestamp_ms(time_utils.parse_iso_to_msk(keys["disabled"]["expiry_date"])) > target
    assert time_utils.get_timestamp_ms(time_utils.parse_iso_to_msk(keys["proxy"]["expiry_date"])) == target - 3_600_000


def main():
    with tempfile.TemporaryDirectory(prefix="subscription-notifications-") as folder:
        os.environ["DB_PATH"] = str(Path(folder) / "synthetic.db")
        from shop_bot.data_manager import database, scheduler
        from shop_bot.utils import time_utils

        database.initialize_db()
        asyncio.run(check_notifications(database, scheduler, time_utils))
        asyncio.run(check_global_expiry_repair(database, scheduler, time_utils))
    print("Subscription notification checks: OK")


if __name__ == "__main__":
    main()
