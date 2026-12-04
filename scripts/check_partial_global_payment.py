#!/usr/bin/env python3
"""Exercise partial paid issuance and deferred DB entitlement in an isolated DB."""

import ast
import asyncio
import json
import logging
import os
import sqlite3
import sys
import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def main():
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["DB_PATH"] = str(Path(tmp) / "test.db")
        from shop_bot.data_manager import database as db
        from shop_bot.utils import time_utils

        db.initialize_db()
        db.register_user_if_not_exists(1, "test", None)
        now = time_utils.get_msk_now()
        target = time_utils.get_timestamp_ms(now + timedelta(days=60))
        for host, days in (("working", 60), ("offline", 5), ("longer", 90), ("unrelated", 3)):
            assert db.add_new_key(1, host, host, host,
                                  time_utils.get_timestamp_ms(now + timedelta(days=days)),
                                  "vless://test", 27)
        common = dict(user_id=1, months=2, price=449, action="new", key_id=0,
                      host_name="ALL", plan_id=30, service_type="xui",
                      payment_method="YooKassa", provider_payment_id="partial",
                      fulfillment_target_expiry_ms=target)
        assert db.create_pending_transaction("partial", 1, 449, common)
        metadata = db.reserve_pending_transaction("partial")
        assert metadata
        commit = db.commit_global_payment_entitlement
        assert not commit("partial", metadata, [], ["offline"])
        assert not commit("partial", metadata, ["missing"], ["missing"])
        assert not commit("partial", {**metadata, "processing_attempt_id": "0" * 32},
                          ["working"], ["working", "offline"])
        assert not commit("partial", {**metadata, "fulfillment_target_expiry_ms": target + 1},
                          ["working"], ["working", "offline"])

        async def execute(**kwargs):
            return [dict(host_name="working", connection_string="vless://test",
                         expiry_timestamp_ms=target)], None

        namespace = {name: getattr(db, name) for name in (
            "get_user", "get_user_keys", "set_pending_payment",
            "update_reserved_transaction_metadata", "commit_global_payment_entitlement",
            "apply_payment_accounting_once", "get_or_create_subscription_token",
        )}
        bot = SimpleNamespace(send_message=AsyncMock(), delete_message=AsyncMock())
        namespace.update(
            time_utils=time_utils, Decimal=Decimal, json=json,
            logger=logging.getLogger("partial-check"),
            _payment_attempt_is_current=lambda m: db.is_reserved_transaction_fulfillment_allowed("partial", m),
            _is_payment_fulfillment_retry=lambda m: True,
            _BestEffortProcessingMessage=lambda: SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock()),
            get_plan_by_id=lambda p: None,
            _build_hosts_for_payment=lambda **k: ("new", 1, [(h, h) for h in
                ("working", "offline", "longer", "missing")], None),
            _target_expiry_ms_for_xui_payment=lambda *a: target,
            _execute_payment_for_hosts=execute,
            _get_transaction_status=lambda p: "processing",
            get_setting=lambda k: "test.invalid" if k == "domain" else None,
            get_purchase_success_text=lambda **k: "success",
            _subscription_clients_hint=lambda: "hint",
            keyboards=SimpleNamespace(create_global_sub_keyboard=lambda t: None),
            notify_admin_of_purchase=AsyncMock(),
        )
        tree = ast.parse((ROOT / "src/shop_bot/bot/handlers.py").read_text())
        fn = next(n for n in tree.body if getattr(n, "name", None) == "process_successful_payment")
        fn.decorator_list = []
        module = ast.Module(body=[ast.ImportFrom(module="__future__",
            names=[ast.alias(name="annotations")], level=0), fn], type_ignores=[])
        exec(compile(ast.fix_missing_locations(module), "partial_payment_check", "exec"), namespace)
        assert asyncio.run(namespace[fn.name](bot, metadata))
        assert bot.send_message.call_count == 1
        text = bot.send_message.call_args.kwargs["text"]
        assert "Подписка активирована" in text and "автоматически" in text
        keys = {k["host_name"]: k for k in db.get_user_keys(1)}
        later = time_utils.get_timestamp_ms(now + timedelta(days=90))
        for host in ("working", "offline", "longer"):
            assert time_utils.get_timestamp_ms(
                time_utils.parse_iso_to_msk(keys[host]["expiry_date"])
            ) == later
        assert keys["offline"]["plan_id"] == 30
        assert keys["unrelated"]["plan_id"] == 27
        assert "missing" not in keys, "never invent panel clients"
        assert metadata["fulfillment_deferred_hosts"] == ["longer", "missing", "offline"]
        assert db.get_user(1)["total_spent"] == 449
        assert not db.get_user(1)["pending_payment"]
        # Replay before finalization must keep accounting and the absolute term stable.
        assert asyncio.run(namespace[fn.name](bot, metadata))
        assert db.get_user(1)["total_spent"] == 449
        assert db.finalize_reserved_transaction("partial", success=True, metadata=metadata)
        assert not commit("partial", metadata, ["working"], ["working", "offline"])
        assert not asyncio.run(namespace[fn.name](bot, metadata))

        # No successful keys: keep retrying, never record a paid completion.
        zero = {**common, "provider_payment_id": "zero"}
        assert db.create_pending_transaction("zero", 1, 449, zero)
        zero = db.reserve_pending_transaction("zero")
        namespace["_payment_attempt_is_current"] = lambda m: db.is_reserved_transaction_fulfillment_allowed("zero", m)
        namespace["_execute_payment_for_hosts"] = AsyncMock(return_value=([], None))
        assert not asyncio.run(namespace[fn.name](bot, zero))
        assert db.get_user(1)["total_spent"] == 449
        assert db.finalize_reserved_transaction("zero", success=False, metadata=zero)
        with sqlite3.connect(db.DB_FILE) as conn:
            assert conn.execute("SELECT status FROM transactions WHERE payment_id='zero'").fetchone()[0] == "pending"
    print("OK: partial activation, deferred existing/missing hosts, absolute expiry, ownership, zero-success retry and accounting idempotency")


if __name__ == "__main__":
    main()
