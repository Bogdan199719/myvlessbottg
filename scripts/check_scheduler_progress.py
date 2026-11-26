"""Check independent workers and real provisioning progress with synthetic data."""

import asyncio
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from shop_bot.data_manager import scheduler as s
from shop_bot.utils.runtime_health import RuntimeHealth


async def check_independent_workers():
    monitor = RuntimeHealth()
    controller = SimpleNamespace(runtime_health=monitor)
    maintenance = asyncio.Event()
    provisioning = asyncio.Event()
    healthy = asyncio.Event()

    async def blocked_maintenance():
        maintenance.set()
        await asyncio.Event().wait()

    async def blocked_provisioning(progress=None):
        provisioning.set()
        await asyncio.Event().wait()

    async def health():
        await maintenance.wait()
        await provisioning.wait()
        healthy.set()

    with patch.multiple(
        s, _STARTUP_DELAY_SECONDS=0,
        enforce_clients_state_from_db=blocked_maintenance,
        auto_provision_new_hosts_for_global_users=blocked_provisioning,
        refresh_xui_host_health=health,
    ):
        tasks = [
            asyncio.create_task(worker(controller))
            for worker in (
                s.periodic_subscription_check,
                s.periodic_provisioning_check,
                s.periodic_host_health_check,
            )
        ]
        try:
            await asyncio.wait_for(healthy.wait(), 2)
            await asyncio.sleep(0)
            cycles = monitor.snapshot()["cycles"]
            assert cycles["subscriptions"]["active"]
            assert cycles["provisioning"]["active"]
            assert not cycles["host_health"]["active"]
            assert not cycles["host_health"]["last_cycle_error"]
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def check_provisioning_progress_and_reservations():
    now = [0.0]
    monitor = RuntimeHealth(clock=lambda: now[0])
    monitor.cycle_started("provisioning")
    callbacks = []
    expiry = "2099-01-01T00:00:00+03:00"
    key = dict(user_id=101, host_name="existing", service_type="xui",
               expiry_date=expiry, plan_id=7)

    def progress():
        monitor.progress("provisioning", "auto_provision_new_hosts_for_global_users")
        callbacks.append(now[0])

    async def provision(**kwargs):
        # A whole pass exceeds 15 minutes, each completed operation does not.
        now[0] += 600
        assert "provisioning_progress_delayed" not in monitor.snapshot()["warnings"]
        return dict(email="synthetic", client_uuid="synthetic", expiry_timestamp_ms=4070898000000)

    with (
        patch.multiple(s.database,
            get_all_hosts=lambda enabled: [{"host_name": h} for h in ("existing", "new-a", "new-b")],
            get_global_plan_ids=lambda *args: {7},
            get_all_keys=lambda: [key], get_user_keys=lambda user: [key],
            get_key_by_email=lambda email: None,
            add_new_key=lambda **kwargs: True,
        ),
        patch.object(s.xui_api, "create_or_update_key_on_host_absolute_expiry", side_effect=provision),
    ):
        s._host_failure_backoff.clear()
        await s.auto_provision_new_hosts_for_global_users(progress=progress)
        assert now[0] == 1200
        assert callbacks[-1] == 1200
        assert "provisioning_progress_delayed" not in monitor.snapshot()["warnings"]
        assert s.subscription_operations.try_acquire(101)
        s.subscription_operations.release(101)

        # A genuinely stuck operation must still trigger the warning.
        now[0] += 901
        assert "provisioning_progress_delayed" in monitor.snapshot()["warnings"]

        entered = asyncio.Event()

        async def blocked(**kwargs):
            entered.set()
            await asyncio.Event().wait()

        with patch.object(s.xui_api, "create_or_update_key_on_host_absolute_expiry", side_effect=blocked):
            task = asyncio.create_task(s.auto_provision_new_hosts_for_global_users(progress=progress))
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            result = await asyncio.gather(task, return_exceptions=True)
            assert isinstance(result[0], asyncio.CancelledError)
            assert s.subscription_operations.try_acquire(101)
            s.subscription_operations.release(101)


async def check_health_failure():
    monitor = RuntimeHealth()
    entered = asyncio.Event()

    async def failed():
        entered.set()
        raise RuntimeError("synthetic")

    with patch.multiple(s, _STARTUP_DELAY_SECONDS=0, refresh_xui_host_health=failed):
        task = asyncio.create_task(s.periodic_host_health_check(SimpleNamespace(runtime_health=monitor)))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await asyncio.sleep(0)
            assert monitor.snapshot()["cycles"]["host_health"]["last_cycle_error"]
            assert not task.done()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def check_mixed_key_coverage():
    helpers = runpy.run_path(str(ROOT / "scripts/check_subscription_consistency.py"))
    rows = [
        dict(telegram_id=101, username=None, host_name="a", plan_id=0),
        dict(telegram_id=101, username=None, host_name="b", plan_id=7),
        dict(telegram_id=102, username=None, host_name="a", plan_id=0),
        dict(telegram_id=103, username=None, host_name="a", plan_id=8),
    ]
    trial, paid = helpers["_coverage_by_product"](rows, {7})
    assert trial == {(102, None): {"a"}}
    assert paid == {(101, None): {"a", "b"}}


async def main():
    await check_independent_workers()
    await check_provisioning_progress_and_reservations()
    await check_health_failure()
    check_mixed_key_coverage()
    print("Scheduler progress and isolation: OK")


if __name__ == "__main__":
    asyncio.run(main())
