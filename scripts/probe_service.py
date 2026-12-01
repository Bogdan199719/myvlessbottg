#!/usr/bin/env python3
"""Read StopUrban health from a separate machine without credentials."""

import argparse
import json
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen


def evaluate(payload, require_backup):
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return "service degraded"
    runtime = payload.get("runtime")
    if not isinstance(runtime, dict):
        return "runtime diagnostics unavailable"
    if runtime.get("failed"):
        return "runtime component failed"
    if require_backup and runtime.get("backup_status") != "ok":
        return "backup freshness check failed"
    if not isinstance(runtime.get("warnings"), list):
        return "runtime diagnostics unavailable"
    # The internal monitor keeps Telegram alert throttling. External
    # monitors can require consecutive failures before paging the operator.
    if any(warning.endswith(("_cycle_error", "_progress_delayed", "_start_failed", "_api_delayed"))
           for warning in runtime["warnings"] if isinstance(warning, str)):
        return "runtime component needs attention"
    recovery = runtime.get("payment_recovery") or {}
    if isinstance(recovery, dict) and any(
        recovery.get(key) for key in ("stale_confirmed_yookassa", "stale_manual_review", "unavailable")
    ):
        return "payment delivery needs attention"
    return None


def fetch(endpoint):
    with urlopen(endpoint, timeout=5) as response:
        return json.loads(response.read(65536))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="Public HTTPS healthz URL without credentials")
    parser.add_argument("--require-backup", action="store_true")
    args = parser.parse_args()
    url = urlsplit(args.url)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.path != "/healthz" or url.query or url.fragment):
        parser.error("Use an HTTPS /healthz URL without credentials, query or fragment")
    try:
        issue = evaluate(fetch(args.url), args.require_backup)
    except (OSError, URLError, ValueError):
        issue = "health endpoint unreachable or invalid"
    print(issue or "StopUrban healthy")
    return int(issue is not None)


if __name__ == "__main__":
    raise SystemExit(main())
