"""Check poll rotation, bounded SDK I/O and safe offline retry with fixture orders."""

import asyncio
import os
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


async def check_queue(db, scheduler):
    db.register_user_if_not_exists(1, "fixture", None)
    db.update_setting("yookassa_shop_id", "fixture-shop")
    db.update_setting("yookassa_secret_key", "fixture-secret")
    metadata = dict(payment_method="YooKassa", price=100, user_id=1)
    for index in range(21):
        assert db.create_pending_transaction(f"fixture-{index:02}", 1, 100, metadata)
    with sqlite3.connect(db.DB_FILE) as conn:
        conn.execute("UPDATE transactions SET created_date='2026-01-01'")

    def provider(payment_id):
        return SimpleNamespace(
            id=payment_id,
            status="succeeded" if payment_id == "fixture-20" else "pending",
            amount=SimpleNamespace(value="100.00", currency="RUB"), metadata=metadata,
        )

    def status(payment_id):
        with sqlite3.connect(db.DB_FILE) as conn:
            return conn.execute(
                "SELECT status FROM transactions WHERE payment_id=?", (payment_id,)
            ).fetchone()[0]

    fulfilled = AsyncMock(side_effect=[False, True])
    with patch.object(scheduler.handlers, "process_successful_payment", fulfilled):
        with patch.object(scheduler.Payment, "find_one", side_effect=provider) as find:
            await scheduler.process_pending_yookassa_payments(None)
            assert find.call_count == 20
            assert fulfilled.await_count == 0
            await scheduler.process_pending_yookassa_payments(None)
            assert find.call_count == 21
            assert fulfilled.await_count == 1
            assert status("fixture-20") == "pending"
        assert db.get_pending_yookassa_transactions(21)[-1]["confirmation_verified"]
        with sqlite3.connect(db.DB_FILE) as conn:
            receipt = db.get_pending_yookassa_transactions(21)[-1]["metadata_dict"]
            receipt["fulfillment_yookassa_confirmed_at"] = (
                scheduler.time_utils.get_msk_now() - timedelta(hours=1)
            ).isoformat()
            conn.execute("UPDATE transactions SET metadata=? WHERE payment_id='fixture-20'", (json.dumps(receipt),))
        diagnostics = db.get_payment_recovery_diagnostics()
        assert diagnostics["stale_confirmed_yookassa"] == 1
        assert diagnostics["oldest_confirmed_yookassa_seconds"] >= 3600

        # Start a new rotation as after a restart. The other orders can be
        # unreachable, but the verified receipt still supports a local retry.
        scheduler._yookassa_poll_after = None
        with patch.object(scheduler.Payment, "find_one", side_effect=TimeoutError) as find:
            for _ in range(2):
                try:
                    await scheduler.process_pending_yookassa_payments(None)
                except RuntimeError as error:
                    assert str(error) == "YooKassa status requests failed during this cycle"
            assert all(call.args != ("fixture-20",) for call in find.call_args_list)
        assert fulfilled.await_count == 2
        assert status("fixture-20") == "paid"
        assert db.reserve_pending_transaction("fixture-20", require_paid_confirmation=True) is None


def main():
    with tempfile.TemporaryDirectory(prefix="stopurban-yookassa-poll-") as tmp:
        os.environ["DB_PATH"] = str(Path(tmp) / "fixture.db")
        from requests import Session
        from yookassa import Configuration
        from shop_bot.data_manager import database as db, scheduler
        from shop_bot.modules.yookassa_api import Payment

        db.initialize_db()
        Configuration.configure("fixture-shop", "fixture-key")
        response = dict(
            id="fixture-receipt", status="succeeded",
            amount={"value": "100.00", "currency": "RUB"},
        )
        with patch.object(Session, "request") as request:
            request.return_value.status_code = 200
            request.return_value.json.return_value = response
            assert Payment.find_one("fixture-receipt").id == "fixture-receipt"
            assert request.call_args.kwargs["timeout"] == (3.05, 8)
        asyncio.run(check_queue(db, scheduler))
    print("YooKassa bounded requests, poll rotation, durable receipt and retry: OK")


if __name__ == "__main__":
    main()
