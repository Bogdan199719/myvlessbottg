#!/usr/bin/env python3
"""Check privacy headers and subscription compatibility using synthetic data only."""

from __future__ import annotations

import base64
from contextlib import ExitStack
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from flask import Flask

from shop_bot.utils import time_utils
from shop_bot.webhook_server import subscription_api as api


def main() -> int:
    now = time_utils.get_msk_now()
    expiry = now + timedelta(days=30)
    configs = [
        "vless://00000000-0000-4000-8000-000000000001@a.example.invalid:443?security=tls#A",
        "vless://00000000-0000-4000-8000-000000000002@b.example.invalid:443?security=tls#B",
    ]
    keys = [
        {
            "key_id": index,
            "host_name": host,
            "service_type": "xui",
            "plan_id": 0,
            "key_email": f"test-{index}",
            "expiry_date": expiry.isoformat(),
            "connection_string": config,
        }
        for index, (host, config) in enumerate(zip(("A", "B"), configs), start=1)
    ]
    original_keys = deepcopy(keys)
    settings = {"domain": "https://subscription.example.invalid"}
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(api.subscription_bp)
    expected_body = base64.b64encode("\n".join(configs).encode("utf-8"))

    with ExitStack() as stack:
        # Any accidental database access fails instead of touching runtime data.
        stack.enter_context(
            patch("sqlite3.connect", side_effect=AssertionError("Unexpected DB access"))
        )
        user_lookup = stack.enter_context(
            patch.object(api, "get_user_by_token", return_value={"telegram_id": 101})
        )
        stack.enter_context(patch.object(api, "get_setting", side_effect=settings.get))
        stack.enter_context(patch.object(api, "get_user_paid_keys", return_value=keys))
        stack.enter_context(patch.object(api, "get_user_trial_keys", return_value=[]))
        stack.enter_context(
            patch.object(
                api,
                "get_all_hosts",
                # An enabled location can still be waiting for its key.
                return_value=[{"host_name": "A"}, {"host_name": "B"}, {"host_name": "C"}],
            )
        )
        for name in ("_call_with_timeout", "_run_on_event_loop"):
            stack.enter_context(
                patch.object(api, name, side_effect=AssertionError("Unexpected panel access"))
            )
        client = app.test_client()
        for agent in ("Happ/1.0", "INCY/1.0/ios", "v2rayNG/1.0", "unknown-client"):
            response = client.get("/sub/test-token", headers={"User-Agent": agent})
            assert response.status_code == 200, agent
            assert response.headers["Hide-Settings"] == "1", agent
            assert response.headers["Hide-Url"] == "1", agent
            assert response.data == expected_body, "Missing location changed available subscription configs"
            assert response.mimetype == "text/plain"
            assert response.headers["Subscription-Userinfo"] == f"expire={int(expiry.timestamp())}"
            assert response.headers["Cache-Control"] == "no-store, private"

        for route, scheme in (("happ", "happ://add/"), ("incy", "incy://import/")):
            response = client.get(f"/{route}/test-token")
            assert response.status_code == 302
            assert response.headers["Location"] == (
                f"{scheme}https://subscription.example.invalid/sub/test-token"
            )

        user_lookup.return_value = {"telegram_id": 101, "is_banned": True}
        assert client.get("/sub/test-token").status_code == 403
        user_lookup.return_value = None
        with patch.object(api, "_record_invalid_token_request", return_value=False):
            assert client.get("/sub/test-token").status_code == 404

    assert keys == original_keys, "Subscription read mutated credentials or expiry"
    print("OK: privacy headers, unchanged payload/links/expiry and access checks (mock clients).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
