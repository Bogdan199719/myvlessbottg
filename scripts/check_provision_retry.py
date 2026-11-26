#!/usr/bin/env python3
"""Exercise provisioning recovery with fake panels and an in-memory key store."""
import asyncio
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from shop_bot.data_manager import scheduler as s


async def check_recovery(failure_kind, long_pass=False):
    keys = [dict(user_id=user, host_name="existing", service_type="xui",
                 expiry_date="2099-01-01T00:00:00+03:00", plan_id=7)
            for user in (101, 102)]
    calls = []
    now = [100.0]
    failed = [False]

    async def provision(**kwargs):
        host = kwargs["host_name"]
        calls.append(host)
        if host == "a-new" and not failed[0]:
            failed[0] = True
            if failure_kind == "timeout":
                raise asyncio.TimeoutError
            if failure_kind == "exception":
                raise RuntimeError("synthetic panel outage")
            return None
        if host == "b-healthy" and long_pass:
            # A long pass must not retry its failed host for the next user.
            now[0] += 120
        return dict(email=kwargs["email"], client_uuid="synthetic",
                    expiry_timestamp_ms=4070898000000)

    def persist(**kwargs):
        keys.append(dict(user_id=kwargs["user_id"], host_name=kwargs["host_name"],
                         service_type="xui", expiry_date="2099-01-01T00:00:00+03:00",
                         plan_id=kwargs["plan_id"]))
        return True

    with (
        patch.object(s, "time", SimpleNamespace(monotonic=lambda: now[0])),
        patch.object(s, "_host_failure_backoff", {}),
        patch.object(s, "_provision_failure_backoff", {}),
        patch.multiple(s.database,
            get_all_hosts=lambda enabled: [{"host_name": h} for h in ("existing", "a-new", "b-healthy")],
            get_global_plan_ids=lambda *args: {7},
            get_all_keys=lambda: list(keys),
            get_user_keys=lambda user: [k for k in keys if k["user_id"] == user],
            get_key_by_email=lambda email: None,
            add_new_key=persist,
            get_setting=lambda name: None,
        ),
        patch.object(s.xui_api, "create_or_update_key_on_host_absolute_expiry", side_effect=provision),
    ):
        await s.auto_provision_new_hosts_for_global_users()
        assert calls.count("a-new") == 1
        assert calls.count("b-healthy") == 2
        assert s._is_host_in_failure_backoff("a-new")
        if not long_pass:
            # Concurrent failures must not extend an existing deadline.
            now[0] = 130
            s._mark_provision_failure("a-new", "concurrent failure")
            assert s._provision_failure_backoff["a-new"] == 160
            await s.auto_provision_new_hosts_for_global_users()
            assert calls.count("a-new") == 1
            now[0] = 160
        # Maintenance failure must not postpone the provisioning retry.
        s._mark_host_failure("a-new", "maintenance unavailable")
        await s.auto_provision_new_hosts_for_global_users()
        assert calls.count("a-new") == 3
        assert len(keys) == 6
        assert "a-new" not in s._provision_failure_backoff
        await s.auto_provision_new_hosts_for_global_users()
        assert len(calls) == 5, "Recovered keys must not be issued twice"
        assert len(keys) == 6


async def main():
    for failure_kind in ("empty", "timeout", "exception"):
        await check_recovery(failure_kind)
    await check_recovery("empty", long_pass=True)
    print("Automatic provisioning recovery: OK")


if __name__ == "__main__":
    logging.basicConfig(level=logging.CRITICAL)
    asyncio.run(main())
