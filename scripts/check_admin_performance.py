"""Measure admin pages and print fingerprints for before/after comparison."""

import argparse
from datetime import datetime, timedelta
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import statistics
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

ROUTES = (
    "/dashboard", "/dashboard?period=1&purchases=money",
    "/dashboard?period=all&purchases=promo", "/users",
    "/users?status=paid", "/users?status=paid_expired", "/users?status=trial",
    "/users?status=banned", "/users?status=paid_ever&q=fixture",
    "/users?status=payment_pending", "/users?status=support_only",
    "/users?status=free_expired", "/users?page=2",
    "/keys", "/keys?status=expired", "/keys?status=trial&q=fixture-host", "/keys?page=2",
)


def seed(db_file, start, end, today):
    people = range(start, end + 1)
    with sqlite3.connect(db_file) as conn:
        conn.executemany(
            """INSERT INTO users(telegram_id,username,registration_date,trial_used,is_banned,
                      total_spent, total_months, subscription_token)
               VALUES (?,?,?,?,?,?,?,?)""",
            ((user, f"fixture-{user}", (today - timedelta(days=user % 50)).isoformat(),
              int(user % 8 == 3), int(user % 20 == 5), (500 if user % 8 < 2 else 0),
              int(user % 8 < 2), f"fixture-token-{user}") for user in people),
        )
        keys = []
        txs = []
        for user in people:
            kind = user % 8
            if kind not in (4, 6, 7):
                created = today - timedelta(days=31 if kind in (1, 5) else 0.6)
                expiry = today + timedelta(days=0.4 if kind == 3 else 30 if kind == 0 else
                                            -1 if kind in (1, 5) else 14)
                plan_id = int(kind in (0, 1, 5))
                for host in range(9):
                    keys.append((user, f"fixture-host-{host}", f"fixture-uuid-{user}-{host}",
                                 f"fixture-global-{user}-{host}", expiry.isoformat(), created.isoformat(),
                                 f"vless://fixture-{user}-{host}@example.invalid", plan_id, "xui"))
            if kind in (0, 1, 2, 4):
                amount = 0 if kind == 2 else 500
                method = "Promo" if kind == 2 else "YooKassa"
                status = "pending" if kind == 4 else "paid"
                placed = (today - timedelta(days=user % 32)).isoformat()
                for attempt in range(3):
                    txs.append((f"fixture-tx-{user}-{attempt}", user, status,
                                amount, method, placed, placed if status == "paid" else None))
        conn.executemany(
            """INSERT INTO vpn_keys(user_id,host_name,xui_client_uuid,key_email,expiry_date,
               created_date,connection_string,plan_id,service_type) VALUES (?,?,?,?,?,?,?,?,?)""",
            keys,
        )
        conn.executemany(
            """INSERT INTO transactions(payment_id,user_id,status,amount_rub,payment_method,
               metadata,created_date,paid_date) VALUES (?,?,?,?,?,'{}',?,?)""",
            txs,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profiles", type=int, nargs="+", default=[473, 1000, 2000, 5000])
    parser.add_argument("--samples", type=int, default=3)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory(prefix="stopurban-admin-test-") as directory:
        os.environ["DB_PATH"] = str(Path(directory) / "fixture.db")
        os.environ["FLASK_SECRET_KEY"] = "fixture-secret-" + "0" * 40
        from shop_bot.data_manager import database as db
        from shop_bot.utils import time_utils
        from shop_bot.webhook_server.app import create_webhook_app
        from werkzeug.security import generate_password_hash

        db.initialize_db()
        db.update_setting("panel_login", "fixture")
        db.update_setting("panel_password", generate_password_hash("fixture"))
        for index in range(9):
            db.create_host(f"fixture-host-{index}", f"https://panel-{index % 3}.example.invalid", "x", "x", index)
        now = time_utils.MSK_TZ.localize(datetime(2026, 12, 1, 12, 0))
        controller = SimpleNamespace(get_status=lambda: {"is_running": False, "is_support_running": False})
        app = create_webhook_app(controller)
        client = app.test_client()
        with client.session_transaction() as session:
            session["_csrf_token"] = "fixture-csrf"
        assert client.post("/login", data={
            "csrf_token": "fixture-csrf", "username": "fixture", "password": "fixture",
        }).status_code == 302
        with client.session_transaction() as session:
            session["_csrf_token"] = "fixture-csrf"
        previous = 0
        with patch.object(time_utils, "get_msk_now", return_value=now), patch("os.urandom", lambda count: b"a" * count):
            for size in args.profiles:
                seed(db.DB_FILE, previous + 1, size, now)
                times = {}
                signatures = {}
                for route in ROUTES:
                    repetitions = args.samples + 1 if route in ("/dashboard", "/users", "/keys") else 1
                    measurements = []
                    for _ in range(repetitions):
                        start = time.perf_counter()
                        response = client.get(route)
                        measurements.append((time.perf_counter() - start) * 1000)
                        assert response.status_code == 200, (route, response.status_code)
                    if repetitions > 1:
                        times[route] = round(statistics.median(measurements[1:]), 2)
                    signatures[route] = hashlib.sha256(response.data).hexdigest()
                print(json.dumps({"profiles": size, "median_ms": times, "responses": signatures}), flush=True)
                previous = size


if __name__ == "__main__":
    main()
