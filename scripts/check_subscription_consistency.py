#!/usr/bin/env python3
"""Check global VPN host coverage in users.db.

Usage:
  python3 scripts/check_subscription_consistency.py
  python3 scripts/check_subscription_consistency.py --db ./users.db
  python3 scripts/check_subscription_consistency.py --show-identities
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit


def _rows(conn: sqlite3.Connection, query: str, params: tuple = ()) -> list[dict]:
    conn.row_factory = sqlite3.Row
    return [dict(row) for row in conn.execute(query, params).fetchall()]


def _masked_host_url(value: str | None) -> str:
    """Show a panel endpoint without credentials, secret path or query."""
    try:
        parsed = urlsplit(str(value or ""))
        if not parsed.scheme or not parsed.hostname:
            return "[masked]"
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{parsed.hostname}{port}/…"
    except (TypeError, ValueError):
        return "[masked]"


def _global_plan_ids(conn: sqlite3.Connection) -> set[int]:
    ids = {
        int(row["plan_id"])
        for row in _rows(
            conn,
            "SELECT plan_id FROM plans WHERE host_name = 'ALL' AND service_type = 'xui'",
        )
        if row.get("plan_id")
    }

    for row in _rows(
        conn,
        """
        SELECT metadata
        FROM transactions
        WHERE status = 'paid'
          AND metadata IS NOT NULL
          AND metadata != ''
        """,
    ):
        try:
            metadata = json.loads(row["metadata"])
            if str(metadata.get("host_name") or "").upper() == "ALL":
                plan_id = int(metadata.get("plan_id") or 0)
                if plan_id > 0:
                    ids.add(plan_id)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
    return ids


def _active_key_rows(conn: sqlite3.Connection) -> list[dict]:
    return _rows(
        conn,
        """
        SELECT
            u.telegram_id,
            u.username,
            k.host_name,
            k.plan_id,
            k.key_email,
            k.expiry_date,
            COALESCE(k.service_type, 'xui') AS service_type
        FROM users u
        JOIN vpn_keys k ON k.user_id = u.telegram_id
        WHERE datetime(k.expiry_date) > datetime('now')
          AND COALESCE(k.service_type, 'xui') = 'xui'
        ORDER BY u.telegram_id, k.host_name
        """,
    )


def _coverage_by_product(rows: list[dict], global_plan_ids: set[int]) -> tuple[dict, dict]:
    """Eligibility comes from global/trial keys; coverage includes all active XUI keys."""
    hosts_by_user = defaultdict(set)
    trial_users = set()
    paid_users = set()
    for key in rows:
        user = (int(key["telegram_id"]), key.get("username"))
        if key.get("host_name"):
            hosts_by_user[user].add(key["host_name"])
        try:
            plan_id = int(key.get("plan_id") or 0)
        except (TypeError, ValueError):
            plan_id = 0
        if plan_id == 0:
            trial_users.add(user)
        elif plan_id in global_plan_ids or "-global-" in str(key.get("key_email") or "").lower():
            paid_users.add(user)
    # The reconciler prefers paid access when both paid and trial keys exist.
    return (
        {user: hosts_by_user[user] for user in trial_users - paid_users},
        {user: hosts_by_user[user] for user in paid_users},
    )


def _format_user(user_id: int, username: str | None, show_identities: bool) -> str:
    if show_identities:
        return f"user={user_id} @{username or '-'}"
    return f"user_hash={user_id % 100000:05d}"


def _different_expiry_users(rows, enabled_hosts, global_users):
    expiries = defaultdict(set)
    for row in rows:
        user = (row["telegram_id"], row.get("username"))
        if row["host_name"] not in enabled_hosts or user not in global_users:
            continue
        deadline = datetime.fromisoformat(row["expiry_date"])
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        expiries[user].add(int(deadline.timestamp() * 1000))
    return {user for user, deadlines in expiries.items() if len(deadlines) > 1}


def main() -> int:
    assert (
        _masked_host_url("https://user:password@example.com:8443/secret/path?token=x")
        == "https://example.com:8443/…"
    ), "panel URL masking must hide credentials, path and query"

    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="users.db", help="Path to SQLite DB")
    parser.add_argument(
        "--show-identities",
        action="store_true",
        help="Print Telegram IDs and usernames. Off by default to avoid leaking personal data in logs.",
    )
    args = parser.parse_args()

    conn = sqlite3.connect(Path(args.db).resolve().as_uri() + "?mode=ro", uri=True)
    enabled_hosts = {
        row["host_name"]
        for row in _rows(
            conn,
            "SELECT host_name FROM xui_hosts WHERE is_enabled = 1 ORDER BY host_name",
        )
    }
    global_plan_ids = _global_plan_ids(conn)

    print(f"Enabled XUI hosts: {len(enabled_hosts)}")
    for host in sorted(enabled_hosts):
        print(f"  - {host}")
    print(f"Global plan IDs: {sorted(global_plan_ids)}")

    duplicate_urls = _rows(
        conn,
        """
        SELECT host_url, COUNT(*) AS count, group_concat(host_name, ' | ') AS hosts
        FROM xui_hosts
        GROUP BY host_url
        HAVING COUNT(*) > 1
        """,
    )
    if duplicate_urls:
        print("\nDuplicate host URLs:")
        for row in duplicate_urls:
            print(f"  - {_masked_host_url(row['host_url'])}: {row['hosts']}")

    active_rows = _active_key_rows(conn)
    trial_by_user, paid_global_by_user = _coverage_by_product(active_rows, global_plan_ids)

    issues = 0

    print("\nActive trial coverage:")
    if not trial_by_user:
        print("  no active trial users")
    for (user_id, username), hosts in sorted(trial_by_user.items()):
        missing = enabled_hosts - hosts
        user_label = _format_user(user_id, username, args.show_identities)
        if missing:
            issues += 1
            print(
                f"  MISSING {user_label} "
                f"{len(hosts)}/{len(enabled_hosts)} missing={sorted(missing)}"
            )
        else:
            print(f"  OK {user_label} {len(hosts)}/{len(enabled_hosts)}")

    print("\nActive paid global coverage:")
    if not paid_global_by_user:
        print("  no active paid global users")
    for (user_id, username), hosts in sorted(paid_global_by_user.items()):
        missing = enabled_hosts - hosts
        user_label = _format_user(user_id, username, args.show_identities)
        if missing:
            issues += 1
            print(
                f"  MISSING {user_label} "
                f"{len(hosts)}/{len(enabled_hosts)} missing={sorted(missing)}"
            )
        else:
            print(f"  OK {user_label} {len(hosts)}/{len(enabled_hosts)}")

    if issues:
        print(f"\nFAIL: {issues} incomplete global access record(s).")

    drift = _different_expiry_users(
        active_rows, enabled_hosts, trial_by_user.keys() | paid_global_by_user.keys()
    )
    for user_id, username in sorted(drift):
        print(f"  EXPIRY_MISMATCH {_format_user(user_id, username, args.show_identities)}")
    if drift:
        print(f"\nFAIL: {len(drift)} global access record(s) with different expiry times.")
    if not issues and not drift:
        print("\nOK: all active global access records cover every enabled host with matching expiry.")
    return int(bool(issues or drift))


if __name__ == "__main__":
    raise SystemExit(main())
