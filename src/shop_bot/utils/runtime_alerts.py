"""Rate-limited operational alerts; no financial or panel operations."""
import asyncio
import logging
import time
import json
from pathlib import Path
from datetime import datetime, timezone

from shop_bot.utils.admin_ids import parse_admin_telegram_ids

logger = logging.getLogger(__name__)


async def runtime_watchdog(controller):
    from shop_bot.data_manager.database import get_setting, get_payment_recovery_diagnostics

    monitor = controller.runtime_health
    first_seen = {}
    last_sent = {}
    while True:
        try:
            receipt = Path(__file__).resolve().parents[3] / '.backup_status.json'
            backup_warning = None
            try:
                data = await asyncio.to_thread(receipt.read_text)
                stamp = datetime.fromisoformat(json.loads(data)['completed_at_utc'])
                age = (datetime.now(timezone.utc) - stamp).total_seconds()
                if age > 25 * 3600:
                    backup_warning = 'backup_stale'
                elif age < -300:
                    backup_warning = 'backup_receipt_invalid'
            except FileNotFoundError:
                backup_warning = 'backup_missing'
            except (OSError, ValueError, TypeError, KeyError):
                backup_warning = 'backup_receipt_invalid'
            if hasattr(monitor, 'backup_status'):
                monitor.backup_status(backup_warning or 'ok')
            recovery = await asyncio.to_thread(get_payment_recovery_diagnostics)
            if hasattr(monitor, 'payment_recovery_status'):
                monitor.payment_recovery_status(recovery)
            recovery_warnings = set()
            if recovery.get('stale_manual_review') or recovery.get('invalid_processing_state'):
                recovery_warnings.add('payment_manual_review_required')
            if recovery.get('unavailable'):
                recovery_warnings.add('payment_recovery_status_unavailable')
            if recovery.get('stale_confirmed_yookassa'):
                recovery_warnings.add('yookassa_delivery_delayed')
            snapshot = monitor.snapshot()
            if snapshot['closing']:
                return
            now = time.monotonic()
            failures = set(snapshot['failed'])
            # Short external outages and the normal startup window are advisory.
            candidates = failures | recovery_warnings | ({backup_warning} if backup_warning else set()) | {
                code for code in snapshot['warnings']
                if code.endswith(('_cycle_error', '_progress_delayed', '_start_failed'))
            }
            first_seen = {code: stamp for code, stamp in first_seen.items() if code in candidates}
            for code in candidates:
                first_seen.setdefault(code, now)
            serious = sorted(code for code in candidates
                             if (code in failures or now - first_seen[code] >= 900)
                             and now - last_sent.get(code, -1800) >= 1800)
            if serious:
                for code in serious:
                    last_sent[code] = now
                logger.critical('Runtime fault detected: %s', ', '.join(serious))
                bot = controller.get_bot_instance() or getattr(controller, 'support_bot', None)
                if bot:
                    admins = parse_admin_telegram_ids(await asyncio.to_thread(get_setting, 'admin_telegram_id'))
                    text = ('⚠️ Требуется проверка VPN-бота: ' + ', '.join(serious)
                            + '. Автоматический перезапуск и повторная выдача не выполнялись.')
                    for admin_id in admins:
                        try:
                            await asyncio.wait_for(bot.send_message(admin_id, text), timeout=10)
                        except Exception as error:
                            logger.warning('Runtime alert delivery failed: %s', type(error).__name__)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.error('Runtime watchdog check failed: %s', type(error).__name__)
        await asyncio.sleep(15)
