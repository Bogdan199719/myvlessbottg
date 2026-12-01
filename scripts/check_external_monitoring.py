"""Prove the external check distinguishes recovery and outage reports."""

import copy

from probe_service import evaluate


def main():
    nominal = {"status": "ok", "runtime": {
        "failed": [], "warnings": [], "backup_status": "ok", "payment_recovery": {},
    }}
    assert evaluate(nominal, True) is None
    for status in ("unknown", "backup_missing", "backup_stale", "backup_receipt_invalid"):
        backup = copy.deepcopy(nominal)
        backup["runtime"]["backup_status"] = status
        assert evaluate(backup, True) == "backup freshness check failed"
        assert evaluate(backup, False) is None
    backup["status"] = "degraded"
    assert evaluate(backup, True) == "service degraded"
    worker = copy.deepcopy(nominal)
    worker["runtime"]["warnings"].append("payments_cycle_error")
    assert evaluate(worker, True) == "runtime component needs attention"
    payment = copy.deepcopy(nominal)
    payment["runtime"]["payment_recovery"]["stale_confirmed_yookassa"] = 1
    assert evaluate(payment, True) == "payment delivery needs attention"
    assert evaluate(None, True) == "service degraded"
    print("External health, stale backup, payment outage and worker checks: OK")


if __name__ == "__main__":
    main()
