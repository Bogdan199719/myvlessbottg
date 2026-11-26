#!/usr/bin/env python3
"""Check automatic host selection without touching panels or runtime data."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from shop_bot.modules.host_selector import (  # noqa: E402
    AUTO_SELECTOR_TITLE,
    panel_group_key,
    replace_config_title,
    select_automatic_host,
)
from shop_bot.utils import time_utils  # noqa: E402


def _health(
    host_name: str,
    *,
    cpu: float,
    memory: float,
    online: int,
    latency: float,
    age_seconds: int = 0,
    available: bool = True,
) -> dict:
    return {
        "host_name": host_name,
        "is_available": int(available),
        "xray_running": int(available),
        "cpu_percent": cpu,
        "memory_percent": memory,
        "active_connections": online,
        "latency_ms": latency,
        "checked_at": (
            time_utils.get_msk_now() - timedelta(seconds=age_seconds)
        ).isoformat(),
    }


def main() -> int:
    configs = {
        "fast": "vless://11111111-1111-1111-1111-111111111111@fast.example:443?security=reality#Fast",
        "busy": "vless://22222222-2222-2222-2222-222222222222@busy.example:443?security=reality#Busy",
        "stale": "vless://33333333-3333-3333-3333-333333333333@stale.example:443?security=reality#Stale",
    }
    health = [
        _health("fast", cpu=20, memory=30, online=10, latency=50),
        _health("busy", cpu=95, memory=40, online=200, latency=20),
        _health(
            "stale",
            cpu=5,
            memory=10,
            online=1,
            latency=10,
            age_seconds=3600,
        ),
    ]

    selected = select_automatic_host(configs, health, "stable-token")
    assert selected is not None
    assert selected["host_name"] == "fast"
    assert selected["eligible_hosts"] == 1
    assert selected["config"].endswith(
        "#%E2%9A%A1%20%D0%90%D0%B2%D1%82%D0%BE%D0%B2%D1%8B%D0%B1%D0%BE%D1%80"
    )

    assert (
        select_automatic_host(
            {"busy": configs["busy"]}, [health[1]], "stable-token"
        )
        is None
    )
    threshold_health = [
        _health("fast", cpu=90, memory=10, online=1, latency=10)
    ]
    assert (
        select_automatic_host(
            {"fast": configs["fast"]}, threshold_health, "stable-token"
        )
        is None
    )
    assert replace_config_title("not-a-proxy-url", AUTO_SELECTOR_TITLE) is None
    assert (
        panel_group_key("HTTPS://Panel.Example:443/secret/")
        == "https://panel.example/secret"
    )
    assert panel_group_key("https://panel.example/secret") == panel_group_key(
        "HTTPS://PANEL.EXAMPLE:443/secret/"
    )
    assert panel_group_key(None, "fallback-host") == "fallback-host"

    malformed_health = [
        _health("fast", cpu=float("nan"), memory=10, online=1, latency=10)
    ]
    assert (
        select_automatic_host({"fast": configs["fast"]}, malformed_health, "token")
        is None
    )

    future_health = [
        _health("fast", cpu=10, memory=10, online=1, latency=10, age_seconds=-61)
    ]
    assert (
        select_automatic_host({"fast": configs["fast"]}, future_health, "token")
        is None
    )

    stopped_xray = [_health("fast", cpu=10, memory=10, online=1, latency=10)]
    stopped_xray[0]["xray_running"] = 0
    assert (
        select_automatic_host({"fast": configs["fast"]}, stopped_xray, "token")
        is None
    )

    equal_health = [
        _health("fast", cpu=20, memory=30, online=10, latency=50),
        _health("busy", cpu=20, memory=30, online=10, latency=50),
    ]
    first = select_automatic_host(configs, equal_health, "same-user")
    second = select_automatic_host(configs, equal_health, "same-user")
    assert first and second and first["host_name"] == second["host_name"]
    distributed = {
        select_automatic_host(configs, equal_health, f"user-{number}")["host_name"]
        for number in range(100)
    }
    assert distributed == {"fast", "busy"}

    grouped = select_automatic_host(
        configs,
        equal_health,
        "grouped-user",
        groups_by_host={"fast": "panel-a", "busy": "panel-a"},
    )
    assert grouped and grouped["eligible_hosts"] == 2
    assert grouped["eligible_groups"] == 1

    unequal_configs = {
        "quiet": "vless://44444444-4444-4444-4444-444444444444@quiet.example:443?security=reality#Quiet",
        "loaded": "vless://55555555-5555-5555-5555-555555555555@loaded.example:443?security=reality#Loaded",
    }
    unequal_health = [
        _health("quiet", cpu=5, memory=5, online=1, latency=10),
        _health("loaded", cpu=80, memory=80, online=100, latency=1000),
    ]
    selections = {"quiet": 0, "loaded": 0}
    for number in range(1000):
        result = select_automatic_host(
            unequal_configs, unequal_health, f"weighted-user-{number}"
        )
        assert result is not None
        selections[result["host_name"]] += 1
    assert selections["quiet"] > 900, (
        "eligible hosts with very different load must not be distributed equally: "
        f"{selections}"
    )

    for number in range(30):
        pinned = select_automatic_host(
            configs, equal_health, f"pinned-{number}", preferred_host="busy"
        )
        assert pinned and pinned["host_name"] == "busy"
    for name in ("busy", "stale", "missing"):
        assert select_automatic_host(
            configs, health, "restricted", preferred_host=name
        ) is None
    assert select_automatic_host(
        {"fast": configs["fast"]}, stopped_xray, "restricted", preferred_host="fast"
    ) is None
    assert select_automatic_host(
        {"fast": configs["fast"]}, future_health, "restricted", preferred_host="fast"
    ) is None
    print("OK: automatic selector is safe, stable and health-aware.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
