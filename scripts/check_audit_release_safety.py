#!/usr/bin/env python3
"""Regression checks for the audited payment, settings and VPN changes."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
import runpy
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def check_money(db, clock):
    for uid in (101, 102):
        db.register_user_if_not_exists(uid, f"synthetic-{uid}", None)
    db.add_to_referral_balance(101, 100)
    _, request = db.open_referral_withdrawal(101)
    db.add_to_referral_balance(101, 50.25)
    assert db.open_referral_withdrawal(101)[1] == request
    with sqlite3.connect(db.DB_FILE) as conn:
        conn.execute("""CREATE TRIGGER fail_approval BEFORE UPDATE ON referral_withdrawals
                     BEGIN SELECT RAISE(ABORT, 'synthetic'); END""")
    assert db.resolve_referral_withdrawal(request["request_id"], True)[0] == "error"
    assert db.get_referral_balance(101) == 150.25
    with sqlite3.connect(db.DB_FILE) as conn:
        conn.execute("DROP TRIGGER fail_approval")
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(lambda _: db.resolve_referral_withdrawal(request["request_id"], True)[0], range(2)))
    assert sorted(statuses) == ["approved", "decided"]
    assert db.get_referral_balance(101) == 50.25
    assert db.get_user(101)["referral_balance_all"] == 150.25

    base = clock.get_timestamp_ms(clock.get_msk_now() + timedelta(days=10))
    month = 30 * 86_400_000
    common = dict(user_id=101, host_name="ALL", service_type="xui", months=1, price=100)
    for number, provider in ((1, "YooKassa"), (2, "Telegram Stars")):
        payment_id = f"synthetic-{number}"
        assert db.create_pending_transaction(payment_id, 101, 100, common)
        attempt = db.reserve_pending_transaction(payment_id)
        attempt.update(provider_payment_id=payment_id, payment_method=provider, fulfillment_target_expiry_ms=base + month)
        assert db.update_reserved_transaction_metadata(payment_id, attempt, 30)
        assert attempt["fulfillment_target_expiry_ms"] == base + number * month
        assert db.finalize_reserved_transaction(payment_id, success=False, metadata=attempt)
    retry = db.reserve_pending_transaction("synthetic-1")
    retry["fulfillment_target_expiry_ms"] = base + 9 * month
    assert db.update_reserved_transaction_metadata("synthetic-1", retry, 30)
    assert retry["fulfillment_target_expiry_ms"] == base + month
    assert db.finalize_reserved_transaction("synthetic-1", success=False, metadata=retry)

    props = dict(period_start="2026-01-01", period_end="2026-02-01", revenue_rub=100,
                 bogdan_share_percent=40, vlad_share_percent=60, vlad_tax_percent=9,
                 server_cost_rub=0, bogdan_profit_rub=36.4, vlad_gross_rub=54.6,
                 vlad_tax_rub=9, vlad_net_rub=54.6)
    with ThreadPoolExecutor(max_workers=2) as pool:
        periods = [period for period in pool.map(lambda _: db.create_profit_distribution(**props), range(2)) if period]
    assert len(periods) == 1
    assert db.mark_profit_distribution_paid(periods[0])
    assert not db.update_profit_distribution(periods[0], **{**props, "revenue_rub": 1})

    metadata = dict(price=100, payment_method="CryptoBot", referral_discount_applied=True,
                    cryptobot_binding_version=1, cryptobot_binding_state="creating")
    assert db.create_pending_transaction("crypto", 102, 100, metadata)
    assert db.bind_cryptobot_invoice("crypto", 12345)
    with sqlite3.connect(db.DB_FILE) as conn:
        conn.execute("UPDATE transactions SET created_date = '2025-01-01' WHERE payment_id = 'crypto'")
    assert db.get_cryptobot_expiration_candidates() == {12345: "crypto"}
    assert not db.expire_confirmed_cryptobot_invoice("crypto", 54321)
    assert db.expire_confirmed_cryptobot_invoice("crypto", 12345)
    assert not db.get_cryptobot_expiration_candidates()
    assert db.reserve_pending_transaction(
        "crypto", payment_method="CryptoBot", allowed_statuses=("pending", "expired"),
        expected_cryptobot_invoice_id="12345", expected_cryptobot_amount=100
    )


def check_hosts(db, clock):
    assert db.create_host("old", "https://old.example.test", "login", "password", 1)
    assert db.create_host("replacement", "https://replacement.example.test", "login", "password", 1)
    expiry = clock.get_timestamp_ms(clock.get_msk_now() + timedelta(days=30))
    key_id = db.add_new_key(101, "old", "uuid-1", "old", expiry, "old-config", 2)
    assert key_id
    assert db.can_change_host_endpoint("old", "https://old.example.test/", 1)
    assert not db.update_host("old", "old", "https://replacement.example.test", "login", "password", 1)
    assert not db.delete_host("old")
    assert not db.update_key_connection_string(key_id, "wrong", "older-config")
    assert db.update_key_connection_string(key_id, "new-config", "old-config")
    assert not db.update_key_connection_string(key_id, "wrong", "old-config")
    assert db.add_new_key(101, "replacement", "uuid-2", "replacement", expiry,
                          "replacement-config", 2)
    replacement = db.get_key_by_email("replacement")
    assert db.delete_host("old")
    assert db.get_key_by_email("replacement") == replacement
    check_host = runpy.run_path(str(Path(__file__).with_name("check_host_cleanup.py")))
    with sqlite3.connect(db.DB_FILE) as conn:
        assert not check_host["_collect_host_findings"](conn, "old")


async def check_slow_panel(clock):
    from shop_bot.modules import xui_api, subscription_operations as operations

    now = clock.get_msk_now()
    expiry = clock.get_timestamp_ms(now + timedelta(days=3))
    state = dict(telegram_id=101, expiry_timestamp_ms=expiry, client_identifier="uuid-1")
    client = SimpleNamespace(email="fixture", id="uuid-1", enable=True, expiry_time=0)
    inbound = SimpleNamespace(id=7, protocol="vless", client_stats=[],
                              settings=SimpleNamespace(clients=[client]))
    host = dict(host_url="https://example.test", host_username="login", host_pass="pw", host_inbound_id=7)
    entered = threading.Event()
    release = threading.Event()

    def login(**kwargs):
        entered.set()
        assert release.wait(5)
        return object(), inbound

    with patch.multiple(xui_api, get_host=lambda _: host, login_to_host=login,
                        _get_inbound_by_id_compat=lambda *args: inbound,
                        _normalize_client_traffic_state=lambda *args: True,
                        get_key_by_email=lambda email, *, host_name: {
                            "user_id": 101, "xui_client_uuid": "uuid-1",
                            "expiry_date": clock.from_timestamp_ms(expiry + 86_400_000).isoformat(),
                        }), patch.object(xui_api, "_update_client_compat") as write:
        work = asyncio.create_task(xui_api.sync_clients_state_on_host("fixture", {"fixture": state}))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert operations.try_acquire(101), "slow read blocked a foreground grant"
            operations.release(101)
        finally:
            release.set()
        result = await work
        assert result["deferred"] == 1
        write.assert_not_called()


def main():
    interfaces = {line.split(":")[0].strip() for line in Path("/proc/net/dev").read_text().splitlines()[2:]}
    assert interfaces <= {"lo"}, "network-none container required"
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["DB_PATH"] = str(Path(tmp) / "check.db")
        from shop_bot.data_manager import database as db
        from shop_bot.utils import time_utils

        db.initialize_db()
        check_money(db, time_utils)
        check_hosts(db, time_utils)
        db.update_settings({"trial_enabled": "false", "enable_referrals": "false"})
        with sqlite3.connect(db.DB_FILE) as conn:
            conn.execute("""CREATE TRIGGER fail_settings BEFORE INSERT ON bot_settings
                         WHEN new.key = 'enable_referrals' BEGIN SELECT RAISE(ABORT, 'synthetic'); END""")
        assert not db.update_settings({"trial_enabled": "true", "enable_referrals": "true"})
        assert db.get_setting("trial_enabled") == db.get_setting("enable_referrals") == "false"
        asyncio.run(check_slow_panel(time_utils))
    print("OK: overlapping payments, withdrawals, accounting, settings, host replacement and slow-panel isolation")


if __name__ == "__main__":
    main()
