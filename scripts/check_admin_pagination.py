#!/usr/bin/env python3
"""Deterministic checks for server-side users/keys list pagination."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = PROJECT_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from flask import Flask  # noqa: E402
from jinja2 import Environment, FileSystemLoader  # noqa: E402
from shop_bot.data_manager import database  # noqa: E402
from shop_bot.utils import time_utils  # noqa: E402
from shop_bot.webhook_server.app import (  # noqa: E402
    _admin_list_request_args,
    _paginate_admin_items,
)


APP_PATH = SRC_ROOT / "shop_bot/webhook_server/app.py"
TEMPLATE_DIR = SRC_ROOT / "shop_bot/webhook_server/templates"


def _function_source(source: str, function_name: str) -> str:
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == function_name:
                return ast.get_source_segment(source, node) or ""
    raise AssertionError(f"function {function_name} is missing")


def _check_pagination_helpers() -> None:
    page_items, pagination = _paginate_admin_items(list(range(73)), 99, 25)
    assert page_items == list(range(50, 73))
    assert pagination["page"] == 3
    assert pagination["total_pages"] == 3
    assert pagination["total_items"] == 73
    assert pagination["has_previous"] and not pagination["has_next"]

    empty_items, empty_pagination = _paginate_admin_items([], 4, 50)
    assert empty_items == []
    assert empty_pagination["page"] == 1
    assert empty_pagination["total_pages"] == 1

    flask_app = Flask(__name__)
    with flask_app.test_request_context(
        "/users?q=" + ("x" * 250) + "&status=invalid&page=-5&per_page=999"
    ):
        query, status, page, per_page = _admin_list_request_args({"all", "paid"})
    assert len(query) == 200
    assert status == "all"
    assert page == 1
    assert per_page == 50


def _check_route_invariants() -> None:
    source = APP_PATH.read_text(encoding="utf-8")
    users_source = _function_source(source, "users_page")
    keys_source = _function_source(source, "keys_page")
    bulk_users_source = _function_source(source, "bulk_users_route")
    bulk_keys_source = _function_source(source, "bulk_keys_route")

    assert "get_user_keys(" not in users_source, (
        "users_page must not issue one key query per user"
    )
    assert "get_all_keys_with_usernames()" in users_source
    assert "keys_by_user" in users_source
    assert "_paginate_admin_items(" in users_source
    assert "_paginate_admin_items(" in keys_source
    assert "filtered_users" in users_source
    assert "filtered_rows" in keys_source
    assert '"connection_string"' not in keys_source.split(
        '"search":', 1
    )[1], "key secrets must not be included in the search text"
    assert '_requested_bulk_ids("user_ids")' in bulk_users_source
    assert '{"ban", "unban", "revoke", "delete"}' in bulk_users_source
    assert '_requested_bulk_ids("key_ids", limit=250)' in bulk_keys_source
    assert "_delete_remote_user_key(key)" in bulk_keys_source
    assert "delete_keys_by_ids(revoked_ids)" in bulk_keys_source


def _check_templates() -> None:
    environment = Environment(loader=FileSystemLoader(TEMPLATE_DIR))
    for template_name in ("users.html", "keys.html"):
        environment.get_template(template_name)

    users_template = (TEMPLATE_DIR / "users.html").read_text(encoding="utf-8")
    keys_template = (TEMPLATE_DIR / "keys.html").read_text(encoding="utf-8")
    for template_source in (users_template, keys_template):
        assert 'name="q"' in template_source
        assert 'name="per_page"' in template_source
        assert "pagination.total_pages" in template_source
        assert "pagination.total_items" in template_source

    # The legacy JavaScript filters only the current DOM page. These hooks must
    # be absent so search/filter state is always evaluated by the server.
    assert 'id="usersSearch"' not in users_template
    assert "data-user-filter" not in users_template
    assert 'id="keysSearch"' not in keys_template
    assert "data-key-filter" not in keys_template
    assert "data-copy=" not in keys_template, (
        "admin key secrets must be loaded on demand, not embedded in HTML"
    )
    assert "data-secret-url=" in keys_template
    assert 'id="bulkUsersForm"' in users_template
    assert 'name="user_ids"' in users_template
    assert "data-bulk-select-all" in users_template
    assert 'id="bulkKeysForm"' in keys_template
    assert "data-bulk-values=" in keys_template
    assert "data-bulk-select-all" in keys_template

    app_source = APP_PATH.read_text(encoding="utf-8")
    assert '@flask_app.route("/keys/<int:key_id>/secret")' in app_source
    assert 'response.headers["Cache-Control"] = "no-store, private"' in app_source


def _check_expired_order_dates() -> None:
    now = datetime(2026, 11, 28, tzinfo=timezone.utc)
    created = now - timedelta(days=60)
    paid = created + timedelta(days=1)
    past = now - timedelta(days=2)
    later_paid = (paid + timedelta(days=1)).isoformat()
    target = time_utils.get_timestamp_ms(past)
    vpn = {"service_type": "xui", "fulfillment_target_expiry_ms": target}
    bad_target = {**vpn, "fulfillment_target_expiry_ms": True}
    future = {**vpn, "fulfillment_target_expiry_ms": time_utils.get_timestamp_ms(now + timedelta(days=1))}
    legacy = {"host_name": "ALL", "fulfillment_target_expiry_ms": str(target)}
    orders = [
        (1, "paid", 100, paid.isoformat(), vpn),
        (1, "paid", 100, later_paid, {**vpn, "service_type": "mtg"}),
        (1, "paid", 0, later_paid, bad_target),
        (1, "pending", 100, later_paid, bad_target),
        (2, "paid", 100, paid.isoformat(), vpn),
        (2, "paid", 100, later_paid, future),
        (3, "paid", 100, later_paid, legacy),
        (4, "paid", 100, later_paid, bad_target),
        (5, "paid", 100, later_paid, {**vpn, "fulfillment_target_expiry_ms": target // 1000}),
        (6, "paid", 100, later_paid, vpn),
    ]
    with TemporaryDirectory() as directory:
        db_path = Path(directory) / "test.db"
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE transactions(transaction_id INTEGER PRIMARY KEY,"
                " user_id INTEGER, status TEXT, amount_rub REAL, paid_date TEXT,"
                " created_date TEXT, metadata TEXT)"
            )
            conn.executemany(
                "INSERT INTO transactions VALUES(NULL,?,?,?,?,?,?)",
                [
                    (uid, status, amount, paid_at, created.isoformat(), json.dumps(meta))
                    for uid, status, amount, paid_at, meta in orders
                ],
            )
        with patch.object(database, "DB_FILE", db_path):
            assert database.get_expired_vpn_order_dates([1, 2, 3, 4, 5], now) == {
                1: past,
                3: past,
            }
            assert database.get_expired_vpn_order_dates([], now) == {}


def main() -> int:
    _check_pagination_helpers()
    _check_route_invariants()
    _check_templates()
    _check_expired_order_dates()
    print("Admin pagination checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
