import os
import logging
import math
import asyncio
import concurrent.futures
import json
import hashlib
import hmac
import base64
import sqlite3
import tempfile
import zipfile
import shutil
import threading
import csv
import io
import re
import time as _time
from collections import defaultdict
from hmac import compare_digest
from html import escape
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from shop_bot.utils import time_utils, update_manager
from shop_bot.utils.login_attempts import login_is_limited, record_login_failure
from shop_bot.utils.subscription_rules import configured_trial_days, is_trial_xui_key
from shop_bot.utils.admin_ids import normalize_admin_telegram_ids
from shop_bot.utils.ip_allowlist import get_client_ip, is_ip_allowlisted
from shop_bot.version import APP_VERSION
from functools import wraps
from math import ceil
from pathlib import Path
from urllib.parse import urlparse
from flask import (
    Flask,
    request,
    render_template,
    redirect,
    url_for,
    flash,
    session,
    current_app,
    g,
    send_file,
    after_this_request,
    jsonify,
    Response,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

from yookassa import Configuration
from shop_bot.modules.yookassa_api import Payment, get_verified_payment_details

from shop_bot.modules import host_selector, mtg_api, xui_api
from shop_bot.modules.panel_jobs import run_panel_jobs
from shop_bot.modules import subscription_operations
from shop_bot.bot import handlers
from shop_bot.webhook_server.subscription_api import subscription_bp
from shop_bot.webhook_server.restore_manager import (
    schedule_process_restart,
    stage_pending_restore,
    validate_sqlite_database,
)
from shop_bot.data_manager.database import (
    get_all_settings,
    update_setting,
    update_settings,
    get_all_hosts,
    get_all_xui_host_health,
    get_enforced_xui_ip_limit_user_ids,
    get_xui_ip_limit_user_events,
    enforce_xui_ip_limit_user_now,
    release_xui_ip_limit_users,
    get_plans_for_host,
    create_host,
    delete_host,
    create_plan,
    delete_plan,
    get_user_count,
    get_total_keys_count,
    get_total_spent_sum,
    get_paginated_transactions,
    get_all_users,
    get_expired_vpn_order_dates,
    get_user_keys,
    ban_user,
    unban_user,
    delete_user_everywhere,
    get_setting,
    DB_FILE,
    get_next_key_number,
    get_key_by_id,
    set_xui_keys_expiry,
    update_key_info,
    get_plan_by_id,
    reserve_pending_transaction,
    get_cryptobot_binding_state,
    update_reserved_transaction_metadata,
    finalize_reserved_transaction,
    get_all_keys_with_usernames,
    get_all_key_status_rows,
    update_key_connection_string,
    can_change_host_endpoint,
    get_host,
    update_host,
    toggle_host_status,
    add_new_key,
    get_user,
    update_user_stats,
    get_missing_keys,
    get_key_by_email,
    update_key_plan_id,
    create_mtg_host,
    get_mtg_host,
    get_all_mtg_hosts,
    update_mtg_host,
    toggle_mtg_host_status,
    delete_mtg_host,
    get_all_payment_rules,
    set_payment_rule,
    delete_payment_rules_for_context,
    delete_keys_by_ids,
    ALL_PAYMENT_METHODS,
    get_global_plan_ids,
    is_global_xui_key,
    create_promo_code,
    get_all_promo_codes,
    update_promo_code,
    set_promo_code_active,
    delete_promo_code,
    get_paid_revenue_between,
    create_profit_distribution,
    get_profit_distributions,
    get_last_active_profit_distribution,
    get_first_paid_transaction_date,
    has_profit_distribution_overlap,
    update_profit_distribution,
    void_profit_distribution,
    mark_profit_distribution_paid,
)

_bot_controller = None
APP_ROOT = Path(__file__).resolve().parents[3]
ENV_FILE = APP_ROOT / ".env"
MAX_BACKUP_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_BACKUP_UNPACKED_BYTES = 100 * 1024 * 1024
MAX_BACKUP_FILES = 3
ALLOWED_BACKUP_FILES = {"users.db", "metadata.json", ".env"}
ADMIN_LIST_DEFAULT_PER_PAGE = 50
ADMIN_LIST_ALLOWED_PER_PAGE = {25, 50, 100}
XUI_CONFIG_SYNC_HOST_TIMEOUT_SECONDS = 120
XUI_FIX_HOST_TIMEOUT_SECONDS = 60
XUI_MAINTENANCE_PANEL_CONCURRENCY = 3


def _admin_list_request_args(allowed_statuses: set[str]) -> tuple[str, str, int, int]:
    query = (request.args.get("q") or "").strip()[:200]
    status = (request.args.get("status") or "all").strip().lower()
    if status not in allowed_statuses:
        status = "all"
    page = max(1, request.args.get("page", 1, type=int) or 1)
    per_page = request.args.get(
        "per_page", ADMIN_LIST_DEFAULT_PER_PAGE, type=int
    )
    if per_page not in ADMIN_LIST_ALLOWED_PER_PAGE:
        per_page = ADMIN_LIST_DEFAULT_PER_PAGE
    return query, status, page, per_page


def _paginate_admin_items(items: list, page: int, per_page: int) -> tuple[list, dict]:
    total_items = len(items)
    total_pages = max(1, ceil(total_items / per_page))
    current_page = min(max(1, page), total_pages)
    start = (current_page - 1) * per_page
    page_items = items[start : start + per_page]
    first_page_link = max(1, current_page - 2)
    last_page_link = min(total_pages, first_page_link + 4)
    first_page_link = max(1, last_page_link - 4)
    return page_items, {
        "page": current_page,
        "per_page": per_page,
        "total_items": total_items,
        "total_pages": total_pages,
        "pages": list(range(first_page_link, last_page_link + 1)),
        "has_previous": current_page > 1,
        "has_next": current_page < total_pages,
        "previous_page": current_page - 1,
        "next_page": current_page + 1,
    }


def _build_subscription_link(domain: str | None, token: str | None) -> str | None:
    domain_value = (domain or "").strip()
    token_value = (token or "").strip()
    if not domain_value or not token_value:
        return None
    if not domain_value.startswith(("http://", "https://")):
        domain_value = f"https://{domain_value}"
    return f"{domain_value.rstrip('/')}/sub/{token_value}"


def _key_plan_id(key: dict) -> int:
    try:
        return int(key.get("plan_id") or 0)
    except (TypeError, ValueError):
        return 0


def _is_xui_key(key: dict) -> bool:
    return key.get("service_type", "xui") != "mtg"


def _configured_trial_duration_days() -> float:
    return configured_trial_days(get_setting("trial_duration_days"))


def _user_has_paid_subscription(user: dict) -> bool:
    try:
        total_spent = float(user.get("total_spent") or 0)
    except (TypeError, ValueError):
        total_spent = 0
    return total_spent > 0 or _user_int_field(user, "paid_transaction_count") > 0


def _user_int_field(user: dict, key: str) -> int:
    try:
        return int(user.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _key_is_trial_for_user(
    key: dict,
    user: dict | None = None,
    trial_duration_days: float | None = None,
) -> bool:
    if not _is_xui_key(key) or _key_plan_id(key) > 0:
        return False
    configured_days = (
        trial_duration_days
        if trial_duration_days is not None
        else _configured_trial_duration_days()
    )
    return is_trial_xui_key(key, configured_days)


def _key_is_trial_for_owner(
    key: dict, trial_duration_days: float | None = None
) -> bool:
    return _key_is_trial_for_user(key, key, trial_duration_days)


def _build_user_metrics(users: list[dict]) -> dict:
    metrics = {
        "total_users": len(users),
        "paid_users": 0,
        "paid_expired_users": 0,
        "free_users": 0,
        "trial_users": 0,
        "trial_expired_users": 0,
        "payment_pending_users": 0,
        "free_expired_users": 0,
        "support_only_users": 0,
        "no_subscription_users": 0,
        "banned_users": 0,
    }
    for user in users:
        summary = user.get("subscription_summary") or {}
        status = summary.get("status")
        if status == "paid":
            metrics["paid_users"] += 1
        elif status == "paid_expired":
            metrics["paid_expired_users"] += 1
        elif status == "free":
            metrics["free_users"] += 1
        elif status == "trial":
            metrics["trial_users"] += 1
        elif status == "trial_expired":
            metrics["trial_expired_users"] += 1
        elif status == "payment_pending":
            metrics["payment_pending_users"] += 1
        elif status == "free_expired":
            metrics["free_expired_users"] += 1
        elif status == "support_only":
            metrics["support_only_users"] += 1
        elif status == "banned":
            metrics["banned_users"] += 1
        else:
            metrics["no_subscription_users"] += 1
    return metrics


def _summarize_user_subscription(
    user: dict, keys: list[dict], now: datetime | None = None, *,
    trial_duration_days: float | None = None,
) -> dict:
    now = now or time_utils.get_msk_now()
    if trial_duration_days is None:
        trial_duration_days = _configured_trial_duration_days()
    paid_active = 0
    trial_active = 0
    active_total = 0
    paid_keys_total = 0
    latest_paid_expiry = None
    earliest_active_expiry = None

    for key in keys:
        if not _is_xui_key(key):
            continue

        expiry = time_utils.parse_iso_to_msk(key.get("expiry_date"))
        is_trial_key = _key_is_trial_for_user(key, user, trial_duration_days)
        if not is_trial_key:
            paid_keys_total += 1
            if expiry and (latest_paid_expiry is None or expiry > latest_paid_expiry):
                latest_paid_expiry = expiry

        if not expiry or expiry <= now:
            continue

        active_total += 1
        if earliest_active_expiry is None or expiry < earliest_active_expiry:
            earliest_active_expiry = expiry

        if is_trial_key:
            trial_active += 1
        else:
            paid_active += 1

    has_paid_purchase = _user_has_paid_subscription(user)
    has_pending_payment = _user_int_field(user, "pending_transaction_count") > 0
    has_free_access_history = _user_int_field(user, "free_transaction_count") > 0
    has_support_history = (
        _user_int_field(user, "support_ticket_count") > 0
        or _user_int_field(user, "support_message_count") > 0
    )

    if user.get("is_banned"):
        status = "banned"
        label = "Забанен"
        css_class = "status-banned"
    elif paid_active > 0 and has_paid_purchase:
        status = "paid"
        label = "Платная подписка"
        css_class = "status-active"
    elif paid_active > 0:
        status = "free"
        label = "Бесплатный доступ"
        css_class = "status-info"
    elif trial_active > 0:
        status = "trial"
        label = "Пробная подписка"
        css_class = "status-trial"
    elif has_paid_purchase:
        status = "paid_expired"
        label = "Платная истекла"
        css_class = "status-warning"
    elif user.get("trial_used"):
        status = "trial_expired"
        label = "Пробник истек"
        css_class = "status-warning"
    elif has_pending_payment:
        status = "payment_pending"
        label = "Счёт не оплачен"
        css_class = "status-pending"
    elif has_free_access_history or paid_keys_total > 0:
        status = "free_expired"
        label = "Бесплатный доступ истёк"
        css_class = "status-info"
    elif has_support_history:
        status = "support_only"
        label = "Обращался без подписки"
        css_class = "status-info"
    else:
        status = "no_subscription"
        label = "Без подписки"
        css_class = "status-stopped"

    return {
        "status": status,
        "label": label,
        "css_class": css_class,
        "active_total": active_total,
        "earliest_active_expiry": earliest_active_expiry,
        "paid_active": paid_active,
        "trial_active": trial_active,
        "paid_keys_total": paid_keys_total,
        "latest_paid_expiry": latest_paid_expiry,
        "pending_transaction_count": _user_int_field(
            user, "pending_transaction_count"
        ),
        "free_transaction_count": _user_int_field(user, "free_transaction_count"),
        "support_ticket_count": _user_int_field(user, "support_ticket_count"),
        "support_message_count": _user_int_field(user, "support_message_count"),
        "is_active": active_total > 0,
    }


def _format_remaining_time(seconds_left: float) -> str:
    total_minutes = max(1, int(ceil(seconds_left / 60)))
    hours, minutes = divmod(total_minutes, 60)
    if hours <= 0:
        return f"{minutes} мин."

    days, hours = divmod(hours, 24)
    parts = []
    if days:
        parts.append(f"{days} дн.")
    if hours:
        parts.append(f"{hours} ч.")
    if minutes and not days:
        parts.append(f"{minutes} мин.")
    return " ".join(parts)


def _build_key_expiry_status(
    expiry: datetime | None, *, is_trial: bool, now: datetime
) -> dict:

    if not expiry:
        return {
            "filter": "active",
            "css_class": "status-active",
            "label": "Бессрочно",
            "expires_at": "∞",
        }

    expires_at = expiry.strftime("%d.%m.%Y %H:%M")
    seconds_left = (expiry - now).total_seconds()

    if seconds_left <= 0:
        return {
            "filter": "expired",
            "css_class": "status-banned",
            "label": "Триал истек" if is_trial else "Просрочено",
            "expires_at": expires_at,
        }

    remaining = _format_remaining_time(seconds_left)
    if seconds_left < 24 * 3600:
        return {
            "filter": "expiring",
            "css_class": "status-warning",
            "label": (
                f"Триал: {remaining}" if is_trial else f"Осталось {remaining}"
            ),
            "expires_at": expires_at,
        }

    if seconds_left < 3 * 24 * 3600:
        return {
            "filter": "expiring",
            "css_class": "status-warning",
            "label": (
                f"Триал: {remaining}" if is_trial else f"Осталось {remaining}"
            ),
            "expires_at": expires_at,
        }

    return {
        "filter": "active",
        "css_class": "status-active",
        "label": f"Осталось {remaining}",
        "expires_at": expires_at,
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def _get_schema_version(db_path: Path) -> int:
    try:
        with sqlite3.connect(db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("PRAGMA user_version")
            row = cursor.fetchone()
            return int(row[0]) if row else 0
    except Exception as e:
        logger.error(f"Failed to read schema version from {db_path}: {e}")
        return 0


def _validate_restore_db(db_path: Path) -> None:
    """Validate uploaded SQLite DB before it can replace the live database."""
    try:
        validate_sqlite_database(db_path)
    except sqlite3.DatabaseError as e:
        raise ValueError("Файл users.db в архиве не является корректной SQLite БД.") from e


def _create_backup_zip(include_env: bool = False) -> tuple[Path, Path]:
    """
    Returns (zip_path, temp_dir) so caller can clean up temp_dir afterwards.
    """
    temp_dir = Path(tempfile.mkdtemp(prefix="backup_"))
    try:
        db_copy = temp_dir / "users.db"
        with sqlite3.connect(DB_FILE) as src_conn, sqlite3.connect(db_copy) as dst_conn:
            src_conn.backup(dst_conn)

        checksum = _sha256_file(db_copy)
        metadata = {
            "timestamp_utc": time_utils.get_msk_now().isoformat(),
            "schema_version": _get_schema_version(db_copy),
            "checksum": checksum,
            "include_env": include_env,
        }
        metadata_path = temp_dir / "metadata.json"
        metadata_path.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        if include_env and ENV_FILE.exists():
            shutil.copy(ENV_FILE, temp_dir / ".env")

        zip_path = (
            temp_dir
            / f"backup-{time_utils.get_msk_now().strftime('%Y%m%d-%H%M%S')}.zip"
        )
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zipf:
            for file_path in temp_dir.iterdir():
                if file_path == zip_path:
                    continue
                zipf.write(file_path, arcname=file_path.name)

        return zip_path, temp_dir
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def _safe_extract_zip(zip_ref: zipfile.ZipFile, extract_dir: Path) -> None:
    extract_root = extract_dir.resolve()
    members = zip_ref.infolist()
    if len(members) > MAX_BACKUP_FILES:
        raise ValueError("В архиве слишком много файлов.")

    total_unpacked = 0
    for member in members:
        member_name = member.filename
        if member.is_dir():
            raise ValueError("Архив не должен содержать директории.")
        if member_name not in ALLOWED_BACKUP_FILES:
            raise ValueError("Архив содержит недопустимый файл.")
        total_unpacked += int(member.file_size or 0)
        if total_unpacked > MAX_BACKUP_UNPACKED_BYTES:
            raise ValueError("Архив слишком большой после распаковки.")
        if Path(member_name).is_absolute():
            raise ValueError("Недопустимый путь в архиве.")
        member_path = (extract_dir / member_name).resolve()
        if os.path.commonpath([str(extract_root), str(member_path)]) != str(
            extract_root
        ):
            raise ValueError("Недопустимый путь в архиве.")
    zip_ref.extractall(extract_dir)


def _restore_from_backup(zip_file, apply_env: bool = False) -> dict:
    temp_dir = Path(tempfile.mkdtemp(prefix="restore_"))
    try:
        upload_path = temp_dir / "upload.zip"
        zip_file.save(upload_path)

        extract_dir = temp_dir / "extracted"
        with zipfile.ZipFile(upload_path, "r") as zip_ref:
            _safe_extract_zip(zip_ref, extract_dir)

        db_src = extract_dir / "users.db"
        metadata_path = extract_dir / "metadata.json"

        if not db_src.exists():
            raise ValueError("В архиве нет файла users.db")

        _validate_restore_db(db_src)

        if metadata_path.exists():
            meta = json.loads(metadata_path.read_text(encoding="utf-8"))
            expected_checksum = meta.get("checksum")
            if expected_checksum:
                actual_checksum = _sha256_file(db_src)
                if actual_checksum != expected_checksum:
                    raise ValueError(
                        "Контрольная сумма БД не совпадает, архив повреждён."
                    )

        env_src = extract_dir / ".env" if apply_env else None
        if apply_env and (env_src is None or not env_src.exists()):
            raise ValueError("В архиве нет файла .env, но его импорт был запрошен.")

        pending_dir = stage_pending_restore(APP_ROOT, db_src, env_src)
        return {"restart_required": True, "pending_dir": str(pending_dir)}

    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _ensure_processed_webhooks_table():
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS processed_webhooks (
                    provider TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    created_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (provider, external_id)
                )
                """)
            conn.commit()
    except sqlite3.Error as e:
        logger.error(f"Failed to ensure processed_webhooks table: {e}")


def _is_webhook_processed(provider: str, external_id: str) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM processed_webhooks WHERE provider = ? AND external_id = ?",
                (provider, external_id),
            )
            return cursor.fetchone() is not None
    except sqlite3.Error as e:
        logger.error(
            f"Failed to check webhook processed for {provider}:{external_id}: {e}"
        )
        return False


def _set_webhook_processed(provider: str, external_id: str) -> None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR IGNORE INTO processed_webhooks (provider, external_id) VALUES (?, ?)",
                (provider, external_id),
            )
            conn.commit()
    except sqlite3.Error as e:
        logger.error(
            f"Failed to set webhook processed for {provider}:{external_id}: {e}"
        )


def _get_transaction_status(payment_id: str) -> str | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT status FROM transactions WHERE payment_id = ?",
                (payment_id,),
            )
            row = cursor.fetchone()
            return str(row[0]) if row else None
    except sqlite3.Error as e:
        logger.error(f"Failed to get transaction status for {payment_id}: {e}")
        return None


def _sanitize_csv_cell(value) -> str:
    text = str(value or "")
    if text.lstrip(" \t\r\n")[:1] in {"=", "+", "-", "@"}:
        return f"'{text}"
    return text


def _reserve_pending_transaction_for_cryptobot(
    payment_id: str,
    invoice_id: str,
    paid_amount,
) -> dict | None:
    return reserve_pending_transaction(
        payment_id,
        payment_method="CryptoBot",
        allowed_statuses=("pending", "expired"),
        expected_cryptobot_invoice_id=invoice_id,
        expected_cryptobot_amount=paid_amount,
    )


def _is_valid_cryptobot_signature() -> bool:
    signature = (request.headers.get("crypto-pay-api-signature") or "").strip()
    if not signature:
        return False

    cryptobot_token = get_setting("cryptobot_token")
    if not cryptobot_token:
        logger.error(
            "CryptoBot Webhook: cryptobot_token is not configured, cannot verify signature."
        )
        return False

    body = request.get_data(cache=True)
    signing_secret = hashlib.sha256(str(cryptobot_token).encode("utf-8")).digest()
    calculated_signature = hmac.new(signing_secret, body, hashlib.sha256).hexdigest()
    return compare_digest(calculated_signature, signature)


ALL_SETTINGS_KEYS = [
    "panel_login",
    "panel_password",
    "admin_ip_allowlist",
    "show_about_menu_item",
    "about_text",
    "terms_url",
    "privacy_url",
    "support_user",
    "support_text",
    "channel_url",
    "telegram_bot_token",
    "telegram_bot_username",
    "admin_telegram_id",
    "yookassa_shop_id",
    "yookassa_secret_key",
    "sbp_enabled",
    "receipt_email",
    "cryptobot_token",
    "cryptobot_webhook_secret",
    "domain",
    "referral_percentage",
    "referral_discount",
    "force_subscription",
    "trial_enabled",
    "trial_duration_days",
    "enable_referrals",
    "minimum_withdrawal",
    "support_group_id",
    "support_bot_token",
    "p2p_enabled",
    "p2p_card_number",
    "stars_enabled",
    "stars_rub_per_star",
    "enable_admin_payment_notifications",
    "enable_admin_trial_notifications",
    "subscription_name",
    "subscription_update_interval_hours",
    "subscription_announce",
    "auto_selector_enabled",
    "auto_selector_max_cpu_percent",
    "auto_selector_max_memory_percent",
    "auto_selector_health_max_age_seconds",
    "ip_limit_enabled",
    "ip_limit_max_ips",
    "ip_limit_warning_grace_hours",
    "ip_limit_activity_window_minutes",
    "subscription_live_sync",
    "subscription_live_stats",
    "subscription_allow_fallback_host_fetch",
    "subscription_auto_provision",
    "happ_routing_enabled",
    "happ_routing_rules",
    "panel_sync_enabled",
    "xtls_sync_enabled",
    "enable_promo_codes",
    "profit_vlad_tax_percent",
    "profit_server_cost_rub",
]

SECRET_SETTINGS_KEYS = {
    "telegram_bot_token",
    "support_bot_token",
    "yookassa_secret_key",
    "cryptobot_token",
    "cryptobot_webhook_secret",
}


def _validate_panel_url(raw_url: str) -> tuple[bool, str]:
    try:
        parsed = urlparse((raw_url or "").strip())
    except ValueError:
        return False, "некорректный URL"

    if parsed.scheme not in {"http", "https"}:
        return False, "URL должен начинаться с http:// или https://"
    if not parsed.hostname:
        return False, "в URL должен быть указан host"
    if parsed.username or parsed.password:
        return False, "логин и пароль нельзя передавать внутри URL"
    if parsed.fragment:
        return False, "URL не должен содержать fragment"
    return True, ""


def _is_usable_flask_secret(value: str | None) -> bool:
    normalized = (value or "").strip()
    if len(normalized) < 32:
        return False
    return normalized.lower() not in {
        "change_me_to_a_long_random_secret",
        "generate_a_long_random_secret_here",
        "changeme",
        "change_me",
    }


def create_webhook_app(bot_controller_instance):
    global _bot_controller
    _bot_controller = bot_controller_instance

    _ensure_processed_webhooks_table()

    # Ensure template and static folder relative to this file's location
    base_dir = os.path.dirname(os.path.abspath(__file__))

    flask_app = Flask(
        __name__,
        template_folder=os.path.join(base_dir, "templates"),
        static_folder=os.path.join(base_dir, "static"),
    )
    flask_app.wsgi_app = ProxyFix(flask_app.wsgi_app, x_proto=1, x_host=1)
    flask_app.config["MAX_CONTENT_LENGTH"] = MAX_BACKUP_UPLOAD_BYTES

    flask_app.register_blueprint(subscription_bp)

    env_secret_key = os.getenv("FLASK_SECRET_KEY")
    db_secret_key = get_setting("flask_secret_key")
    if _is_usable_flask_secret(env_secret_key):
        secret_key = env_secret_key.strip()
    elif _is_usable_flask_secret(db_secret_key):
        secret_key = db_secret_key.strip()
        if env_secret_key:
            logger.warning("Ignoring weak FLASK_SECRET_KEY from environment.")
    else:
        secret_key = os.urandom(32).hex()
        update_setting("flask_secret_key", secret_key)
        logger.warning("Generated a new Flask secret key because no strong key was configured.")
    flask_app.config["SECRET_KEY"] = secret_key

    # Security Hardening
    flask_app.config["SESSION_COOKIE_SECURE"] = True
    flask_app.config["SESSION_COOKIE_HTTPONLY"] = True
    flask_app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    flask_app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=8)

    # Login brute-force protection
    _login_attempts = defaultdict(list)
    _login_attempts_lock = threading.Lock()
    _LOGIN_MAX_ATTEMPTS = 5
    _LOGIN_WINDOW_SECONDS = 300

    @flask_app.route("/favicon.ico")
    def favicon():
        return ("", 204)

    @flask_app.route("/healthz", methods=["GET"])
    def healthz():
        db_ok = False
        try:
            database_uri = Path(DB_FILE).resolve().as_uri() + "?mode=ro"
            with sqlite3.connect(database_uri, uri=True, timeout=0.25) as conn:
                for table, column in (
                    ("users", "telegram_id"), ("vpn_keys", "key_id"),
                    ("transactions", "payment_id"), ("bot_settings", "key"),
                ):
                    conn.execute(f"SELECT {column} FROM {table} LIMIT 0")
            db_ok = True
        except sqlite3.Error:
            logger.error("Health check failed: application database is unavailable")

        loop = current_app.config.get("EVENT_LOOP")
        loop_ok = bool(loop and loop.is_running())
        monitor = getattr(_bot_controller, "runtime_health", None)
        diagnostics = monitor.snapshot() if monitor else {
            "failed": [], "warnings": ["monitoring_unavailable"],
        }
        status_code = 200 if db_ok and loop_ok and not diagnostics["failed"] else 503
        payload = {
            "status": "ok" if status_code == 200 else "degraded",
            "database": "ok" if db_ok else "unavailable",
            "runtime": diagnostics,
        }
        return Response(
            json.dumps(payload, ensure_ascii=False),
            status=status_code,
            mimetype="application/json",
        )

    # CSRF Protection
    @flask_app.before_request
    def csrf_protect():
        if request.method == "POST":
            # Skip CSRF for webhooks
            if request.path in ["/yookassa-webhook", "/cryptobot-webhook"]:
                return
            if request.path.startswith("/cryptobot-webhook/"):
                return

            target_token = request.form.get("csrf_token") or request.headers.get(
                "X-CSRFToken"
            )
            token = session.get("_csrf_token")
            if not token or token != target_token:
                return "CSRF Token missing or invalid!", 403

    def generate_csrf_token():
        if "_csrf_token" not in session:
            session["_csrf_token"] = os.urandom(24).hex()
        return session["_csrf_token"]

    def csp_nonce():
        if not hasattr(g, "_csp_nonce"):
            g._csp_nonce = base64.b64encode(os.urandom(16)).decode("ascii")
        return g._csp_nonce

    flask_app.jinja_env.globals["csrf_token"] = generate_csrf_token
    flask_app.jinja_env.globals["csp_nonce"] = csp_nonce

    @flask_app.after_request
    def add_secure_flag_to_session_cookie(response):
        nonce = csp_nonce()
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Permissions-Policy",
            "geolocation=(), microphone=(), camera=()",
        )
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            f"script-src 'self' 'nonce-{nonce}' https://cdn.jsdelivr.net; "
            "script-src-attr 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "font-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'",
        )

        if request.endpoint != "static" and (
            session.get("logged_in") or request.path == "/login"
        ):
            response.headers.setdefault("Cache-Control", "no-store, private")
            response.headers.setdefault("Pragma", "no-cache")

        forwarded_proto = request.headers.get("X-Forwarded-Proto", "")
        is_https = request.is_secure or forwarded_proto.lower() == "https"
        if not is_https:
            return response

        session_cookie_name = flask_app.config.get("SESSION_COOKIE_NAME", "session")
        set_cookie_headers = response.headers.getlist("Set-Cookie")
        if not set_cookie_headers:
            return response

        response.headers.pop("Set-Cookie", None)
        cookie_prefix = f"{session_cookie_name}="
        for header_value in set_cookie_headers:
            if header_value.startswith(cookie_prefix) and "Secure" not in header_value:
                header_value = f"{header_value}; Secure"
            response.headers.add("Set-Cookie", header_value)
        return response

    task_status_lock = threading.Lock()
    task_statuses = {
        "sync_configs": {"status": "idle", "message": "Не запускалась"},
        "fix_parameters": {"status": "idle", "message": "Не запускалась"},
        "maintenance": {"status": "idle", "message": "Не запускалась"},
    }
    maintenance_task_lock = threading.Lock()
    maintenance_task_active = False

    def _try_start_maintenance_task() -> bool:
        nonlocal maintenance_task_active
        with maintenance_task_lock:
            if maintenance_task_active:
                return False
            maintenance_task_active = True
            return True

    def _finish_maintenance_task() -> None:
        nonlocal maintenance_task_active
        with maintenance_task_lock:
            maintenance_task_active = False

    def _task_status_snapshot() -> dict:
        with task_status_lock:
            return json.loads(json.dumps(task_statuses, ensure_ascii=False))

    def _set_task_status(
        task_name: str, status: str, message: str, details: dict | None = None
    ) -> None:
        payload = {
            "status": status,
            "message": message,
            "updated_at": time_utils.get_msk_now().isoformat(),
        }
        if details:
            payload["details"] = details
        with task_status_lock:
            task_statuses[task_name] = payload

    @flask_app.context_processor
    def inject_current_year():
        return {"current_year": time_utils.get_msk_now().year}

    def _admin_session_fingerprint() -> str:
        credentials = json.dumps(
            [get_setting("panel_login"), get_setting("panel_password")],
            ensure_ascii=False,
        ).encode("utf-8")
        return hmac.new(
            str(current_app.secret_key).encode("utf-8"), credentials, hashlib.sha256
        ).hexdigest()

    def login_required(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            fingerprint = session.get("admin_credential_fingerprint")
            authenticated = (
                session.get("logged_in", False)
                and isinstance(fingerprint, str)
                and compare_digest(fingerprint, _admin_session_fingerprint())
            )
            if not authenticated:
                session.pop("logged_in", None)
                session.pop("admin_credential_fingerprint", None)
                session.pop("_csrf_token", None)
                next_path = request.full_path if request.query_string else request.path
                return redirect(url_for("login_page", next=next_path))
            return f(*args, **kwargs)

        return decorated_function

    _bulk_xui_action_lock = threading.Lock()

    def single_bulk_xui_action(redirect_endpoint: str):
        """Reject overlapping bulk panel mutations from retries or other tabs."""

        def decorator(f):
            @wraps(f)
            def decorated_function(*args, **kwargs):
                if not _bulk_xui_action_lock.acquire(blocking=False):
                    flash(
                        "Другая массовая операция уже выполняется. "
                        "Дождитесь её завершения.",
                        "warning",
                    )
                    return redirect(url_for(redirect_endpoint))
                try:
                    return f(*args, **kwargs)
                finally:
                    _bulk_xui_action_lock.release()

            return decorated_function

        return decorator

    def single_manual_issue_per_user(f):
        """Reject overlapping admin subscription operations for one user."""

        @wraps(f)
        def decorated_function(user_id, *args, **kwargs):
            normalized_user_id = int(user_id)
            if not subscription_operations.try_acquire(normalized_user_id):
                flash(
                    "Для этого пользователя уже выполняется выдача или синхронизация. "
                    "Дождитесь её завершения и повторите действие.",
                    "warning",
                )
                return redirect(url_for("users_page"))
            try:
                return f(user_id, *args, **kwargs)
            finally:
                subscription_operations.release(normalized_user_id)

        return decorated_function

    def _verify_and_upgrade_panel_password(
        plain_password: str, stored_password: str | None
    ) -> bool:
        if not stored_password:
            return False

        # werkzeug hashes usually start with something like: pbkdf2:sha256:...
        is_hashed = stored_password.startswith("pbkdf2:") or stored_password.startswith(
            "scrypt:"
        )
        if is_hashed:
            return check_password_hash(stored_password, plain_password)

        # Legacy plaintext password support (auto-upgrade on successful login)
        if plain_password == stored_password:
            try:
                update_setting("panel_password", generate_password_hash(plain_password))
            except Exception:
                logger.exception(
                    "Failed to upgrade legacy panel_password to hashed format"
                )
            return True

        return False

    @flask_app.route("/login", methods=["GET", "POST"])
    def login_page():
        settings = get_all_settings()
        if request.method == "POST":
            # Brute-force protection
            client_ip = get_client_ip(request)
            client_is_allowlisted = is_ip_allowlisted(
                client_ip, settings.get("admin_ip_allowlist")
            )
            now = _time.monotonic()
            if not client_is_allowlisted:
                with _login_attempts_lock:
                    login_limited = login_is_limited(
                        _login_attempts, client_ip, now,
                        _LOGIN_WINDOW_SECONDS, _LOGIN_MAX_ATTEMPTS,
                    )
                if login_limited:
                    flash(
                        "Слишком много попыток входа. Попробуйте через 5 минут.",
                        "danger",
                    )
                    return render_template("login.html"), 429

            username_ok = request.form.get("username") == settings.get("panel_login")
            password_ok = _verify_and_upgrade_panel_password(
                request.form.get("password", ""),
                settings.get("panel_password"),
            )
            if username_ok and password_ok:
                with _login_attempts_lock:
                    _login_attempts.pop(client_ip, None)
                session["logged_in"] = True
                session["admin_credential_fingerprint"] = _admin_session_fingerprint()
                session.permanent = True
                session.pop("_csrf_token", None)  # Rotate CSRF token on login
                next_url = (request.args.get("next") or "").strip()
                if next_url.startswith("/") and not next_url.startswith("//"):
                    return redirect(next_url)
                return redirect(url_for("dashboard_page"))
            else:
                if not client_is_allowlisted:
                    with _login_attempts_lock:
                        record_login_failure(
                            _login_attempts, client_ip, now,
                            _LOGIN_WINDOW_SECONDS, _LOGIN_MAX_ATTEMPTS,
                        )
                flash("Неверный логин или пароль", "danger")
        return render_template("login.html")

    @flask_app.route("/logout", methods=["POST"])
    @login_required
    def logout_page():
        session.pop("logged_in", None)
        session.pop("admin_credential_fingerprint", None)
        session.pop("_csrf_token", None)
        flash("Вы успешно вышли.", "success")
        return redirect(url_for("login_page"))

    def get_common_template_data():
        bot_status = _bot_controller.get_status()
        settings = get_all_settings()
        required_for_shop_start = [
            "telegram_bot_token",
            "admin_telegram_id",
        ]
        required_for_support_start = [
            "support_bot_token",
            "support_group_id",
        ]
        all_settings_ok = all(settings.get(key) for key in required_for_shop_start)
        support_settings_ok = all(
            settings.get(key) for key in required_for_support_start
        )
        return {
            "bot_status": bot_status,
            "all_settings_ok": all_settings_ok,
            "support_settings_ok": support_settings_ok,
        }

    def _parse_user_id_from_key_email(email: str | None) -> int | None:
        if not email:
            return None
        m = re.search(r"user(\d+)-", str(email), re.IGNORECASE)
        if not m:
            return None
        try:
            return int(m.group(1))
        except Exception:
            return None

    def _build_problem_users() -> list[dict]:
        reasons_by_user: dict[int, set[str]] = {}
        now = time_utils.get_msk_now()

        # Problem: missing keys found by sync mechanisms.
        for missing in get_missing_keys():
            email = missing.get("key_email")
            host_name = missing.get("host_name")
            first_seen_raw = missing.get("first_seen")
            uid = _parse_user_id_from_key_email(email)
            if uid is None:
                continue

            # Ignore legacy/dirty entries without host mapping.
            if not host_name:
                continue

            # Ignore stale records older than 48h to reduce false positives.
            first_seen_dt = time_utils.parse_iso_to_msk(first_seen_raw)
            if first_seen_dt and first_seen_dt < now - timedelta(hours=48):
                continue

            # Ignore records that no longer exist in DB or already expired.
            key = get_key_by_email(email)
            if not key:
                continue
            expiry = time_utils.parse_iso_to_msk(key.get("expiry_date"))
            if expiry and expiry <= now:
                continue

            reasons_by_user.setdefault(uid, set()).add("Ключ отсутствует на панели")

        result = []
        for uid, reasons in reasons_by_user.items():
            user = get_user(uid)
            result.append(
                {
                    "user_id": uid,
                    "username": (user or {}).get("username") or "N/A",
                    "reasons": sorted(reasons),
                    "issues_count": len(reasons),
                }
            )

        result.sort(key=lambda x: (-x["issues_count"], x["user_id"]))
        return result

    def _csv_response(
        rows: list[dict], filename: str, fieldnames: list[str]
    ) -> Response:
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: _sanitize_csv_cell(row.get(k, "")) for k in fieldnames})

        data = output.getvalue()
        output.close()
        return Response(
            data,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    def _date_range(days: int | None, start_day: str | None = None) -> list[str]:
        today = time_utils.get_msk_now().date()
        if days is None:
            try:
                start = datetime.fromisoformat(start_day).date() if start_day else today
            except (TypeError, ValueError):
                start = today
            if start > today:
                start = today
            span = (today - start).days + 1
            return [
                (start + timedelta(days=offset)).isoformat()
                for offset in range(span)
            ]
        return [
            (today - timedelta(days=offset)).isoformat()
            for offset in range(days - 1, -1, -1)
        ]

    def _safe_metadata(raw: str | None) -> dict:
        if not raw:
            return {}
        try:
            payload = json.loads(raw)
            return payload if isinstance(payload, dict) else {}
        except (TypeError, json.JSONDecodeError):
            return {}

    def _format_payment_method(method: str | None) -> str:
        normalized = str(method or "").strip().lower()
        labels = {
            "yookassa": "ЮKassa / СБП",
            "yoo_kassa": "ЮKassa / СБП",
            "telegram_stars": "Telegram Stars",
            "stars": "Telegram Stars",
            "cryptobot": "CryptoBot",
            "crypto_bot": "CryptoBot",
        }
        return labels.get(normalized, str(method or "Не указан"))

    def _format_transaction_status(status: str | None) -> str:
        normalized = str(status or "unknown").strip().lower()
        labels = {
            "paid": "Оплачен",
            "pending": "Ожидает оплаты",
            "processing": "Обрабатывается",
            "canceled": "Отменён",
            "failed": "Ошибка",
            "expired": "Истёк без оплаты",
        }
        return labels.get(normalized, str(status or "Неизвестно"))

    def _format_chart_day(day: str) -> str:
        try:
            return datetime.fromisoformat(day).strftime("%d.%m")
        except ValueError:
            return day

    def _format_transaction_dt(value: str | None) -> str:
        if not value:
            return "—"
        parsed = time_utils.parse_iso_to_msk(str(value))
        if parsed:
            return parsed.strftime("%d.%m.%Y %H:%M:%S")
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).strftime(
                "%d.%m.%Y %H:%M:%S"
            )
        except (TypeError, ValueError):
            return str(value)

    def _dashboard_period_options(selected_period: str) -> list[dict]:
        return [
            {
                "period": period,
                "label": label,
                "is_active": selected_period == period,
            }
            for period, label in (
                ("1", "1 день"),
                ("7", "7 дней"),
                ("30", "30 дней"),
                ("all", "Всё время"),
            )
        ]

    def _format_period_label(period: str) -> str:
        labels = {
            "1": "за 1 день",
            "7": "за 7 дней",
            "30": "за 30 дней",
            "all": "за всё время",
        }
        return labels.get(period, "за 30 дней")

    def _parse_money_value(value, default: float = 0.0) -> float:
        try:
            normalized = str(value if value is not None else "").replace(",", ".")
            return max(0.0, float(normalized))
        except (TypeError, ValueError):
            return default

    def _parse_percent_value(value, default: float = 0.0) -> float:
        try:
            normalized = str(value if value is not None else "").replace(",", ".")
            return min(100.0, max(0.0, float(normalized)))
        except (TypeError, ValueError):
            return default

    def _profit_settings(settings: dict | None = None) -> dict:
        settings = settings or get_all_settings()
        bogdan_share = _parse_percent_value(
            settings.get("profit_bogdan_share_percent"), 40.0
        )
        vlad_share = _parse_percent_value(
            settings.get("profit_vlad_share_percent"), 60.0
        )
        # The partner agreement is deliberately kept explicit here: all receipts
        # first belong to Vlad, he pays 9% tax from the full revenue, and the
        # remaining pool is divided 40% / 60%.  Never silently distribute an
        # over- or under-allocated pool because of a damaged setting value.
        if abs((bogdan_share + vlad_share) - 100.0) > 0.000001:
            logger.error(
                "Invalid partner shares in settings: Bogdan=%s, Vlad=%s. "
                "Using contractual 40/60 shares.",
                bogdan_share,
                vlad_share,
            )
            bogdan_share, vlad_share = 40.0, 60.0

        return {
            "bogdan_share_percent": bogdan_share,
            "vlad_share_percent": vlad_share,
            "vlad_tax_percent": _parse_percent_value(
                settings.get("profit_vlad_tax_percent"), 9.0
            ),
            "server_cost_rub": _parse_money_value(
                settings.get("profit_server_cost_rub"), 0.0
            ),
        }

    def _calculate_partner_profit(revenue_rub: float, settings: dict) -> dict:
        money = Decimal("0.01")
        revenue = max(Decimal("0"), Decimal(str(revenue_rub or 0))).quantize(
            money, rounding=ROUND_HALF_UP
        )
        bogdan_share = Decimal(str(settings["bogdan_share_percent"]))
        vlad_share = Decimal(str(settings["vlad_share_percent"]))
        tax_percent = Decimal(str(settings["vlad_tax_percent"]))
        server_cost = max(
            Decimal("0"), Decimal(str(settings["server_cost_rub"]))
        ).quantize(money, rounding=ROUND_HALF_UP)

        # Contractual order: revenue -> Vlad's tax -> server costs -> 40/60.
        total_tax = (revenue * tax_percent / Decimal("100")).quantize(
            money, rounding=ROUND_HALF_UP
        )
        revenue_after_tax = revenue - total_tax
        profit_pool = revenue_after_tax - server_cost
        bogdan_profit = (profit_pool * bogdan_share / Decimal("100")).quantize(
            money, rounding=ROUND_HALF_UP
        )
        # Keep the recorded partner amounts exactly equal to the pool to kopeck.
        vlad_net = profit_pool - bogdan_profit

        return {
            "revenue_rub": float(revenue),
            "revenue_after_tax_rub": float(revenue_after_tax),
            "profit_pool_rub": float(profit_pool),
            "bogdan_share_percent": float(bogdan_share),
            "vlad_share_percent": float(vlad_share),
            "vlad_tax_percent": float(tax_percent),
            "server_cost_rub": float(server_cost),
            "server_share_rub": float(server_cost),
            "bogdan_gross_rub": float(bogdan_profit),
            "bogdan_profit_rub": float(bogdan_profit),
            "vlad_gross_rub": float(vlad_net),
            "vlad_tax_rub": float(total_tax),
            "vlad_net_rub": float(vlad_net),
            "total_net_rub": float(bogdan_profit + vlad_net),
        }

    def _month_bounds(now: datetime, offset: int = 0) -> tuple[datetime, datetime]:
        month_index = now.month - 1 + offset
        year = now.year + month_index // 12
        month = month_index % 12 + 1
        start = now.replace(
            year=year, month=month, day=1, hour=0, minute=0, second=0, microsecond=0
        )
        next_index = month_index + 1
        next_year = now.year + next_index // 12
        next_month = next_index % 12 + 1
        end = now.replace(
            year=next_year,
            month=next_month,
            day=1,
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
        return start, end

    def _format_profit_dt(value: str | None) -> str:
        if not value:
            return "старт проекта"
        try:
            normalized = str(value).replace("Z", "+00:00")
            return datetime.fromisoformat(normalized).strftime("%d.%m.%Y %H:%M")
        except (TypeError, ValueError):
            return str(value)

    def _profit_iso(dt: datetime) -> str:
        return dt.replace(tzinfo=None).isoformat(sep=" ", timespec="seconds")

    def _normalize_profit_dt(value: str | None) -> str | None:
        if not value:
            return None
        try:
            return _profit_iso(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
        except (TypeError, ValueError):
            return str(value)

    def _parse_profit_dt_input(value: str | None) -> str | None:
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            return _profit_iso(datetime.fromisoformat(raw.replace("T", " ")))
        except ValueError:
            return None

    def _profit_input_value(value: str | None) -> str:
        if not value:
            return ""
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).strftime(
                "%Y-%m-%dT%H:%M"
            )
        except ValueError:
            return ""

    def _profit_display_amount(value: float | int | None) -> str:
        amount = round(float(value or 0))
        return f"{amount:,}".replace(",", " ")

    def _selected_period_bounds(
        selected_period: str, selected_period_days: int | None, now: datetime
    ) -> tuple[str | None, str]:
        if selected_period == "all" or selected_period_days is None:
            return get_first_paid_transaction_date(), _profit_iso(now)

        start = (now - timedelta(days=selected_period_days - 1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return _profit_iso(start), _profit_iso(now)

    def _build_profit_context(
        selected_period_revenue: float,
        selected_period: str,
        selected_period_days: int | None,
    ) -> dict:
        settings = _profit_settings()
        now = time_utils.get_msk_now()
        current_month_start, current_month_end = _month_bounds(now, 0)
        previous_month_start, previous_month_end = _month_bounds(now, -1)
        last_distribution = get_last_active_profit_distribution()
        project_start = _normalize_profit_dt(get_first_paid_transaction_date())
        last_distribution_end = _normalize_profit_dt(
            last_distribution.get("period_end") if last_distribution else None
        )
        unsettled_start = last_distribution_end if last_distribution else project_start
        selected_start, selected_end = _selected_period_bounds(
            selected_period, selected_period_days, now
        )
        now_iso = _profit_iso(now)

        slices = {
            "selected": _calculate_partner_profit(selected_period_revenue, settings),
            "all_time": _calculate_partner_profit(
                get_paid_revenue_between(None, now_iso), settings
            ),
            "current_month": _calculate_partner_profit(
                get_paid_revenue_between(
                    _profit_iso(current_month_start), _profit_iso(current_month_end)
                ),
                settings,
            ),
            "previous_month": _calculate_partner_profit(
                get_paid_revenue_between(
                    _profit_iso(previous_month_start), _profit_iso(previous_month_end)
                ),
                settings,
            ),
            "unsettled": _calculate_partner_profit(
                get_paid_revenue_between(unsettled_start, now_iso), settings
            ),
        }
        distribution_periods = [
            {
                "value": "unsettled",
                "label": "К распределению",
                "start": unsettled_start,
                "end": now_iso,
                "note": f"{_format_profit_dt(unsettled_start)} → {_format_profit_dt(now_iso)}",
                "calculation": slices["unsettled"],
            },
            {
                "value": "current_month",
                "label": "Текущий месяц",
                "start": _profit_iso(current_month_start),
                "end": now_iso,
                "note": f"{_format_profit_dt(_profit_iso(current_month_start))} → {_format_profit_dt(now_iso)}",
                "calculation": slices["current_month"],
            },
            {
                "value": "previous_month",
                "label": "Прошлый месяц",
                "start": _profit_iso(previous_month_start),
                "end": _profit_iso(previous_month_end),
                "note": f"{_format_profit_dt(_profit_iso(previous_month_start))} → {_format_profit_dt(_profit_iso(previous_month_end))}",
                "calculation": slices["previous_month"],
            },
            {
                "value": "selected",
                "label": "Выбранный сверху период",
                "start": selected_start,
                "end": selected_end,
                "note": f"{_format_profit_dt(selected_start)} → {_format_profit_dt(selected_end)}",
                "calculation": slices["selected"],
            },
            {
                "value": "all_time",
                "label": "Всё время",
                "start": project_start,
                "end": now_iso,
                "note": f"{_format_profit_dt(project_start)} → {_format_profit_dt(now_iso)}",
                "calculation": slices["all_time"],
            },
            {
                "value": "custom",
                "label": "Вручную с/по",
                "start": None,
                "end": None,
                "note": "укажи даты ниже",
                "calculation": None,
            },
        ]
        for item in distribution_periods:
            calculation = item.get("calculation") or {}
            item["revenue_display"] = _profit_display_amount(calculation.get("revenue_rub"))
            item["tax_display"] = _profit_display_amount(calculation.get("vlad_tax_rub"))
            item["server_cost_display"] = _profit_display_amount(
                calculation.get("server_cost_rub")
            )
            item["bogdan_display"] = _profit_display_amount(
                calculation.get("bogdan_profit_rub")
            )
            item["vlad_display"] = _profit_display_amount(calculation.get("vlad_net_rub"))
        history = get_profit_distributions(limit=8, include_void=True)
        for row in history:
            journal_revenue = get_paid_revenue_between(
                row.get("period_start"), row.get("period_end")
            )
            reconciliation_delta = round(
                float(row.get("revenue_rub") or 0) - journal_revenue, 2
            )
            row["period_start_label"] = _format_profit_dt(row.get("period_start"))
            row["period_end_label"] = _format_profit_dt(row.get("period_end"))
            row["journal_revenue_rub"] = journal_revenue
            row["reconciliation_delta_rub"] = reconciliation_delta
            row["is_reconciled"] = abs(reconciliation_delta) < 0.01
            row["status_label"] = {
                "active": "рассчитано",
                "paid": "выплачено",
                "void": "отменено",
            }.get(str(row.get("status") or ""), str(row.get("status") or ""))

        return {
            "settings": settings,
            "slices": slices,
            "last_distribution": last_distribution,
            "project_start": project_start,
            "project_start_label": _format_profit_dt(project_start),
            "unsettled_start": unsettled_start,
            "unsettled_start_label": _format_profit_dt(unsettled_start),
            "now_iso": now_iso,
            "now_label": _format_profit_dt(now_iso),
            "now_input": _profit_input_value(now_iso),
            "current_month_start_input": _profit_input_value(
                _profit_iso(current_month_start)
            ),
            "distribution_periods": distribution_periods,
            "history": history,
        }

    def _build_dashboard_analytics(
        days: int | None = 30, purchase_kind: str = "all"
    ) -> dict:
        period_key = "all" if days is None else str(days)
        start_day = None
        if days is None:
            try:
                with sqlite3.connect(DB_FILE) as conn:
                    cursor = conn.cursor()
                    cursor.execute(
                        """
                        SELECT MIN(day)
                        FROM (
                            SELECT substr(registration_date, 1, 10) AS day
                            FROM users
                            WHERE registration_date IS NOT NULL
                            UNION ALL
                            SELECT substr(COALESCE(paid_date, created_date), 1, 10) AS day
                            FROM transactions
                            WHERE COALESCE(paid_date, created_date) IS NOT NULL
                            UNION ALL
                            SELECT substr(created_date, 1, 10) AS day
                            FROM vpn_keys
                            WHERE created_date IS NOT NULL
                        )
                        WHERE day IS NOT NULL AND day != ''
                        """
                    )
                    start_day = cursor.fetchone()[0]
            except sqlite3.Error as e:
                logger.error("Failed to detect all-time dashboard start day: %s", e)
        dates = _date_range(days, start_day=start_day)
        date_set = set(dates)
        analytics = {
            "dates": dates,
            "labels": [_format_chart_day(day) for day in dates],
            "period": period_key,
            "purchase_kind": purchase_kind,
            "period_days": days,
            "period_label": _format_period_label(period_key),
            "series": {
                "users": {day: 0 for day in dates},
                "revenue": {day: 0.0 for day in dates},
                "orders": {day: 0 for day in dates},
                "keys": {day: 0 for day in dates},
            },
            "summary": {
                "today_users": 0,
                "today_revenue": 0.0,
                "today_orders": 0,
                "period_users": 0,
                "period_revenue": 0.0,
                "period_orders": 0,
                "all_time_revenue": 0.0,
                "all_time_orders": 0,
                "all_time_free_promos": 0,
                "period_free_promos": 0,
                "active_paid_keys": 0,
                "expired_paid_keys": 0,
                "active_total_keys": 0,
                "expired_total_keys": 0,
                "active_trial_keys": 0,
                "expired_trial_keys": 0,
                "total_paid_keys": 0,
                "total_trial_keys": 0,
                "total_users": 0,
                "trial_users": 0,
                "trial_used_users": 0,
                "expired_trial_users": 0,
                "paying_users": 0,
                "paid_transaction_users": 0,
                "completed_transactions": 0,
                "matching_completed_transactions": 0,
                "existing_paid_transaction_users": 0,
                "archived_paid_transaction_users": 0,
                "current_user_conversion_percent": 0.0,
                "period_paid_transaction_users": 0,
                "paid_subscription_users": 0,
                "active_subscriptions": 0,
                "active_paid_subscriptions": 0,
                "active_free_subscriptions": 0,
                "active_access_subscriptions": 0,
                "expired_paid_subscriptions": 0,
                "expired_subscriptions": 0,
                "active_trial_subscriptions": 0,
                "active_paid_users": 0,
                "active_paid_users_with_payment": 0,
                "active_paid_users_without_payment": 0,
                "active_trial_users": 0,
                "expired_paid_users": 0,
                "conversion_percent": 0.0,
                "avg_order": 0.0,
            },
            "payment_methods": [],
            "plan_revenue": [],
            "top_days": [],
            "paid_transactions": [],
            "transaction_statuses": [],
        }

        today_key = time_utils.get_msk_now().date().isoformat()
        now = time_utils.get_msk_now()
        analytics["checked_at"] = time_utils.format_msk(now)

        try:
            with sqlite3.connect(DB_FILE) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()

                cursor.execute("SELECT COUNT(*) FROM users")
                total_users = int(cursor.fetchone()[0] or 0)
                analytics["summary"]["total_users"] = total_users

                users_for_status = get_all_users()
                cursor.execute(
                    """
                    SELECT substr(registration_date, 1, 10) AS day, COUNT(*) AS count
                    FROM users
                    WHERE registration_date IS NOT NULL
                    GROUP BY day
                    """
                )
                for row in cursor.fetchall():
                    day = row["day"]
                    if day in date_set:
                        analytics["series"]["users"][day] = int(row["count"] or 0)

                cursor.execute(
                    """
                    SELECT telegram_id, username, total_spent, total_months, trial_used
                    FROM users
                    """
                )
                user_states = {
                    int(row["telegram_id"]): {
                        "user": dict(row),
                        "has_xui_key": False,
                        "has_active_xui_key": False,
                        "has_paid_key": False,
                        "has_active_paid_key": False,
                        "has_trial_key": False,
                        "has_active_trial_key": False,
                    }
                    for row in cursor.fetchall()
                }

                cursor.execute(
                    """
                    SELECT key_id, user_id, expiry_date, created_date, plan_id, service_type
                    FROM vpn_keys
                    WHERE COALESCE(service_type, 'xui') != 'mtg'
                    """
                )
                trial_duration_days = _configured_trial_duration_days()
                paying_users: set[int] = set()
                paid_transaction_users: set[int] = set()
                trial_users: set[int] = set()
                trial_used_users: set[int] = set()
                paid_subscription_users: set[int] = set()
                active_paid_users: set[int] = set()
                active_trial_users: set[int] = set()
                expired_paid_users: set[int] = set()
                expired_trial_users: set[int] = set()
                keys_by_user: dict[int, list[dict]] = defaultdict(list)
                for row in cursor.fetchall():
                    key_row = dict(row)
                    user_id = int(key_row["user_id"])
                    keys_by_user[user_id].append(key_row)
                    state = user_states.setdefault(
                        user_id,
                        {
                            "user": {
                                "telegram_id": user_id,
                                "total_spent": 0,
                                "total_months": 0,
                                "trial_used": 0,
                            },
                            "has_xui_key": False,
                            "has_active_xui_key": False,
                            "has_paid_key": False,
                            "has_active_paid_key": False,
                            "has_trial_key": False,
                            "has_active_trial_key": False,
                        },
                    )
                    state["has_xui_key"] = True
                    expiry_dt = time_utils.parse_iso_to_msk(key_row["expiry_date"])
                    is_active = bool(expiry_dt and expiry_dt > now)
                    is_trial_key = _key_is_trial_for_user(
                        key_row, state["user"], trial_duration_days
                    )
                    if is_active:
                        state["has_active_xui_key"] = True
                    if not is_trial_key:
                        paid_subscription_users.add(user_id)
                        state["has_paid_key"] = True
                        analytics["summary"]["total_paid_keys"] += 1
                        if is_active:
                            analytics["summary"]["active_paid_keys"] += 1
                            state["has_active_paid_key"] = True
                            active_paid_users.add(user_id)
                        else:
                            analytics["summary"]["expired_paid_keys"] += 1
                            expired_paid_users.add(user_id)
                    else:
                        state["has_trial_key"] = True
                        analytics["summary"]["total_trial_keys"] += 1
                        if is_active:
                            analytics["summary"]["active_trial_keys"] += 1
                            state["has_active_trial_key"] = True
                            active_trial_users.add(user_id)
                            trial_users.add(user_id)
                        else:
                            analytics["summary"]["expired_trial_keys"] += 1
                            expired_trial_users.add(user_id)

                user_status_counts = _build_user_metrics(
                    [
                        {
                            **user,
                            "subscription_summary": _summarize_user_subscription(
                                user, keys_by_user.get(int(user["telegram_id"]), []), now,
                                trial_duration_days=trial_duration_days,
                            ),
                        }
                        for user in users_for_status
                    ]
                )

                for state in user_states.values():
                    user = state["user"]
                    user_id = int(user["telegram_id"])
                    if _user_has_paid_subscription(user):
                        paying_users.add(user_id)
                    if user.get("trial_used"):
                        trial_used_users.add(user_id)
                        trial_users.add(user_id)
                        if not state["has_active_trial_key"]:
                            expired_trial_users.add(user_id)

                analytics["summary"]["active_total_keys"] = (
                    analytics["summary"]["active_paid_keys"]
                    + analytics["summary"]["active_trial_keys"]
                )
                analytics["summary"]["expired_total_keys"] = (
                    analytics["summary"]["expired_paid_keys"]
                    + analytics["summary"]["expired_trial_keys"]
                )
                analytics["summary"].update(
                    {
                        "paid_subscription_users": len(paid_subscription_users),
                        "active_paid_users": len(active_paid_users),
                        "active_trial_users": len(active_trial_users),
                        "expired_paid_users": len(expired_paid_users),
                        "expired_trial_users": len(expired_trial_users),
                    }
                )

                cursor.execute(
                    """
                    SELECT substr(created_date, 1, 10) AS day, COUNT(*) AS count
                    FROM vpn_keys
                    WHERE created_date IS NOT NULL
                      AND COALESCE(service_type, 'xui') != 'mtg'
                    GROUP BY day
                    """
                )
                for row in cursor.fetchall():
                    day = row["day"]
                    if day in date_set:
                        analytics["series"]["keys"][day] = int(row["count"] or 0)

                cursor.execute(
                    "SELECT plan_id, plan_name FROM plans"
                )
                plan_names = {
                    str(row["plan_id"]): row["plan_name"] for row in cursor.fetchall()
                }

                cursor.execute(
                    """
                    SELECT payment_id, user_id, username, status, amount_rub,
                           payment_method, metadata, created_date, paid_date
                    FROM transactions
                    ORDER BY COALESCE(paid_date, created_date) DESC
                    """
                )
                method_totals: dict[str, dict] = {}
                plan_totals: dict[str, dict] = {}
                status_counts: dict[str, int] = {}
                period_paid_transaction_users: set[int] = set()
                top_days: dict[str, dict] = {
                    day: {
                        "day": _format_chart_day(day),
                        "revenue": 0.0,
                        "orders": 0,
                        "users": 0,
                    }
                    for day in dates
                }
                paid_transactions: list[dict] = []

                for row in cursor:
                    status = str(row["status"] or "unknown")
                    status_counts[status] = status_counts.get(status, 0) + 1
                    transaction_date = row["paid_date"] or row["created_date"]
                    day = str(transaction_date or "")[:10]
                    metadata = _safe_metadata(row["metadata"])
                    method = _format_payment_method(
                        row["payment_method"] or metadata.get("payment_method")
                    )
                    amount = float(row["amount_rub"] or 0)

                    if status != "paid":
                        continue

                    analytics["summary"]["completed_transactions"] += 1

                    is_free_promo = method == "Promo" and amount <= 0
                    is_monetary_payment = amount > 0 and not is_free_promo
                    matches_purchase_kind = (
                        purchase_kind == "all"
                        or (purchase_kind == "money" and is_monetary_payment)
                        or (purchase_kind == "promo" and is_free_promo)
                    )
                    if matches_purchase_kind:
                        analytics["summary"]["matching_completed_transactions"] += 1

                    if is_free_promo:
                        analytics["summary"]["all_time_free_promos"] += 1
                        if day in date_set:
                            analytics["summary"]["period_free_promos"] += 1

                    if is_monetary_payment:
                        paid_transaction_users.add(int(row["user_id"]))
                        analytics["summary"]["all_time_revenue"] += amount
                        analytics["summary"]["all_time_orders"] += 1

                        if day in date_set:
                            period_paid_transaction_users.add(int(row["user_id"]))
                            analytics["series"]["revenue"][day] += amount
                            analytics["series"]["orders"][day] += 1
                            top_days[day]["revenue"] += amount
                            top_days[day]["orders"] += 1
                            top_days[day]["users"] += 1

                            method_bucket = method_totals.setdefault(
                                method,
                                {"method": method, "revenue": 0.0, "orders": 0},
                            )
                            method_bucket["revenue"] += amount
                            method_bucket["orders"] += 1

                    plan_id = str(metadata.get("plan_id") or "")
                    if method == "Promo" and metadata.get("promo_code"):
                        duration_days = metadata.get("duration_days")
                        plan_name = (
                            f"Промокод {metadata.get('promo_code')} ({duration_days} дн.)"
                            if duration_days
                            else f"Промокод {metadata.get('promo_code')}"
                        )
                    else:
                        plan_name = (
                            metadata.get("plan_name")
                            or plan_names.get(plan_id)
                            or (f"Тариф #{plan_id}" if plan_id else "Не указан")
                        )
                    if day in date_set and is_monetary_payment:
                        plan_bucket = plan_totals.setdefault(
                            plan_name, {"plan": plan_name, "revenue": 0.0, "orders": 0}
                        )
                        plan_bucket["revenue"] += amount
                        plan_bucket["orders"] += 1

                    if matches_purchase_kind and len(paid_transactions) < 200:
                        paid_transactions.append(
                            {
                                "payment_id": row["payment_id"],
                                "user_id": row["user_id"],
                                "username": row["username"] or "N/A",
                                "amount": amount,
                                "method": method,
                                "plan": plan_name,
                                "date": transaction_date,
                                "date_label": _format_transaction_dt(transaction_date),
                                "is_free_promo": is_free_promo,
                            }
                        )

                period_revenue = sum(analytics["series"]["revenue"].values())
                period_orders = sum(analytics["series"]["orders"].values())
                period_users = sum(analytics["series"]["users"].values())
                paying_users.update(paid_transaction_users)
                existing_user_ids = {
                    int(user["telegram_id"]) for user in users_for_status
                }
                existing_payers = paid_transaction_users & existing_user_ids
                analytics["summary"].update(
                    {
                        "today_users": analytics["series"]["users"].get(today_key, 0),
                        "today_revenue": analytics["series"]["revenue"].get(
                            today_key, 0.0
                        ),
                        "today_orders": analytics["series"]["orders"].get(today_key, 0),
                        "period_users": period_users,
                        "period_revenue": period_revenue,
                        "period_orders": period_orders,
                        "paying_users": len(paid_transaction_users),
                        "paid_transaction_users": len(paid_transaction_users),
                        "existing_paid_transaction_users": len(existing_payers),
                        "archived_paid_transaction_users": len(
                            paid_transaction_users - existing_user_ids
                        ),
                        "current_user_conversion_percent": (
                            round(len(existing_payers) / total_users * 100, 1)
                            if total_users
                            else 0.0
                        ),
                        "period_paid_transaction_users": len(
                            period_paid_transaction_users
                        ),
                        "active_subscriptions": user_status_counts["paid_users"],
                        "active_paid_subscriptions": user_status_counts["paid_users"],
                        "active_free_subscriptions": user_status_counts["free_users"],
                        "active_access_subscriptions": (
                            user_status_counts["paid_users"]
                            + user_status_counts["free_users"]
                            + user_status_counts["trial_users"]
                        ),
                        "expired_paid_subscriptions": user_status_counts[
                            "paid_expired_users"
                        ],
                        "expired_subscriptions": user_status_counts[
                            "paid_expired_users"
                        ],
                        "active_trial_subscriptions": len(active_trial_users),
                        "active_paid_users_with_payment": len(
                            active_paid_users & paid_transaction_users
                        ),
                        "active_paid_users_without_payment": len(
                            active_paid_users - paid_transaction_users
                        ),
                        "expired_paid_users": user_status_counts["paid_expired_users"],
                        "trial_users": user_status_counts["trial_users"],
                        "trial_used_users": len(trial_used_users),
                        "expired_trial_users": user_status_counts[
                            "trial_expired_users"
                        ],
                        "conversion_percent": (
                            round(len(paid_transaction_users) / total_users * 100, 1)
                            if total_users
                            else 0.0
                        ),
                        "avg_order": (
                            round(period_revenue / period_orders, 2)
                            if period_orders
                            else 0.0
                        ),
                    }
                )

                analytics["payment_methods"] = sorted(
                    method_totals.values(),
                    key=lambda item: item["revenue"],
                    reverse=True,
                )
                analytics["plan_revenue"] = sorted(
                    plan_totals.values(),
                    key=lambda item: item["revenue"],
                    reverse=True,
                )[:6]
                analytics["top_days"] = sorted(
                    (item for item in top_days.values() if item["orders"] > 0),
                    key=lambda item: item["revenue"],
                    reverse=True,
                )[:5]
                analytics["paid_transactions"] = paid_transactions
                analytics["transaction_statuses"] = [
                    {
                        "status": status,
                        "status_label": _format_transaction_status(status),
                        "count": count,
                    }
                    for status, count in sorted(status_counts.items())
                ]
        except sqlite3.Error as e:
            logger.error("Failed to build dashboard analytics: %s", e, exc_info=True)

        return analytics

    def _run_async(coro, timeout: int = 45):
        """Run an async coroutine from a Flask sync route via the shared event loop.

        Replaces bare asyncio.run() calls which create new event loops per request
        and can hang Waitress worker threads indefinitely if XUI panel is unreachable.
        """
        loop = current_app.config.get("EVENT_LOOP")
        if not loop or not loop.is_running():
            raise RuntimeError("Основной event loop недоступен или не запущен.")
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise TimeoutError(
                f"Операция с XUI-панелью превысила лимит ожидания ({timeout}с). Проверьте доступность сервера."
            ) from exc

    def _notify_subscription_change(user_id: int, text: str) -> None:
        bot = _bot_controller.get_bot_instance()
        loop = current_app.config.get("EVENT_LOOP")
        if not bot or not loop or not loop.is_running():
            logger.warning("Skipped admin subscription notification because Telegram is unavailable.")
            return

        async def send():
            try:
                await bot.send_message(user_id, text, parse_mode="HTML")
            except Exception as error:
                logger.warning("Admin subscription notification failed (%s).", type(error).__name__)

        asyncio.run_coroutine_threadsafe(send(), loop)

    async def _sync_ip_limit_value(events: list[dict], limit_count: int) -> dict:
        """Apply one native IP-limit value to the selected XUI keys."""
        safe_limit_count = max(0, int(limit_count))
        desired_by_host: dict[str, dict[str, dict]] = {}
        for event in events:
            host_name = str(event.get("host_name") or "")
            key_email = str(event.get("key_email") or "")
            if not host_name or not key_email:
                continue
            desired_by_host.setdefault(host_name, {})[key_email] = {
                "ip_limit": safe_limit_count
            }

        results = await asyncio.gather(
            *(
                xui_api.sync_clients_state_on_host(host_name, desired_by_email)
                for host_name, desired_by_email in desired_by_host.items()
            )
        )
        return {
            "targeted": len(events),
            "checked": sum(int(item.get("checked", 0)) for item in results),
            "updated": sum(int(item.get("updated", 0)) for item in results),
            "not_found": sum(int(item.get("not_found", 0)) for item in results),
            "errors": sum(int(item.get("errors", 0)) for item in results),
        }

    def _ip_limit_targets_for_users(user_ids: list[int]) -> list[dict]:
        """Expand a global user decision to every XUI key in their subscription."""
        targets: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for user_id in sorted(set(int(value) for value in user_ids)):
            for key in get_user_keys(user_id):
                if str(key.get("service_type") or "xui") != "xui":
                    continue
                host_name = str(key.get("host_name") or "")
                key_email = str(key.get("key_email") or "")
                identity = (host_name, key_email)
                if not host_name or not key_email or identity in seen:
                    continue
                seen.add(identity)
                targets.append(
                    {
                        "user_id": user_id,
                        "host_name": host_name,
                        "key_email": key_email,
                    }
                )
        return targets

    def _run_auto_provision_for_global_users(context_host_name: str) -> bool:
        """Run global users auto-provisioning from admin host actions."""
        try:
            from shop_bot.data_manager.scheduler import (
                auto_provision_new_hosts_for_global_users,
            )

            loop = current_app.config.get("EVENT_LOOP")
            if loop and loop.is_running():

                async def _provision_wrapper():
                    try:
                        await auto_provision_new_hosts_for_global_users()
                        logger.info(
                            f"Auto-provisioning completed for host '{context_host_name}'"
                        )
                    except Exception as e:
                        logger.error(
                            f"Failed to auto-provision for host '{context_host_name}': {e}",
                            exc_info=True,
                        )

                asyncio.run_coroutine_threadsafe(_provision_wrapper(), loop)
                logger.info(
                    f"Auto-provisioning scheduled for host '{context_host_name}'"
                )
                return True

            logger.warning(
                f"Event loop не доступен для автопровижинга хоста '{context_host_name}'. Пропускаем."
            )
            return False
        except Exception as e:
            logger.error(
                f"Failed to auto-provision for host '{context_host_name}': {e}",
                exc_info=True,
            )
            return False

    def _load_settings_page_context() -> dict:
        current_settings = get_all_settings()
        hosts = get_all_hosts()
        health_by_host = {
            row["host_name"]: row for row in get_all_xui_host_health()
        }
        health_max_age = 900
        try:
            health_max_age = max(
                60,
                min(
                    int(
                        current_settings.get(
                            "auto_selector_health_max_age_seconds", "900"
                        )
                    ),
                    3600,
                ),
            )
        except (TypeError, ValueError):
            pass
        now = time_utils.get_msk_now()
        for host in hosts:
            host["plans"] = get_plans_for_host(host["host_name"], service_type="xui")
            health = health_by_host.get(host["host_name"])
            host["health"] = health
            host["health_state"] = "unknown"
            if health:
                checked_at = time_utils.parse_iso_to_msk(health.get("checked_at"))
                host["health_checked_label"] = (
                    checked_at.strftime("%d.%m %H:%M") if checked_at else "неизвестно"
                )
                is_fresh = bool(
                    checked_at
                    and -60
                    <= (now - checked_at).total_seconds()
                    <= health_max_age
                )
                if not is_fresh:
                    host["health_state"] = "stale"
                elif health.get("is_available") and health.get("xray_running"):
                    host["health_state"] = "healthy"
                else:
                    host["health_state"] = "unhealthy"
            if host.get("api_token"):
                host["api_token_configured"] = True
                host["api_token"] = ""

        mtg_hosts = get_all_mtg_hosts()
        for host in mtg_hosts:
            host["plans"] = get_plans_for_host(host["host_name"], service_type="mtg")

        safe_settings = dict(current_settings)
        for secret_key in SECRET_SETTINGS_KEYS:
            if safe_settings.get(secret_key):
                safe_settings[f"{secret_key}_configured"] = True
                safe_settings[secret_key] = ""

        ip_limit_events = get_xui_ip_limit_user_events(100)
        ip_limit_active_events = [
            event
            for event in ip_limit_events
            if event.get("state") in {"warning", "enforced"}
        ]
        ip_limit_history_events = [
            event
            for event in ip_limit_events
            if event.get("state") not in {"warning", "enforced"}
        ]

        return {
            "settings": safe_settings,
            "hosts": hosts,
            "ip_limit_events": ip_limit_events,
            "ip_limit_active_events": ip_limit_active_events,
            "ip_limit_history_events": ip_limit_history_events,
            "ip_limit_enforced_count": len(
                get_enforced_xui_ip_limit_user_ids()
            ),
            "global_plans": get_plans_for_host("ALL", service_type="xui"),
            "mtg_hosts": mtg_hosts,
            "payment_rules": get_all_payment_rules(),
            "all_payment_methods": ALL_PAYMENT_METHODS,
            "promo_codes": get_all_promo_codes(),
        }

    def _delete_remote_user_key(key: dict) -> bool:
        service_type = key.get("service_type", "xui")
        host_name = key.get("host_name")
        asset_name = key.get("key_email")
        if not host_name or not asset_name:
            return False

        if service_type == "mtg":
            from shop_bot.modules import mtg_api as _mtg_api

            node_id_raw = key.get("xui_client_uuid")
            try:
                node_id = int(node_id_raw)
            except (TypeError, ValueError):
                logger.error(
                    f"Cannot delete MTG proxy '{asset_name}' on host '{host_name}': invalid node id {node_id_raw!r}"
                )
                return False
            return bool(
                _run_async(
                    _mtg_api.delete_proxy_for_user(host_name, asset_name, node_id)
                )
            )

        return bool(_run_async(xui_api.delete_client_on_host(host_name, asset_name)))

    async def _sync_keys_job() -> dict:
        all_keys = get_all_keys_with_usernames()
        keys_by_host = {}
        for key in all_keys:
            host_name = key.get("host_name")
            if not host_name or key.get("service_type", "xui") != "xui":
                continue
            keys_by_host.setdefault(host_name, []).append(key)

        host_groups: dict[str, list[dict]] = defaultdict(list)
        for host in get_all_hosts(only_enabled=True):
            host_name = host.get("host_name")
            if not host_name or host_name not in keys_by_host:
                continue
            group_key = host_selector.panel_group_key(host.get("host_url"), host_name)
            host_groups[group_key].append(host)

        semaphore = asyncio.Semaphore(XUI_MAINTENANCE_PANEL_CONCURRENCY)

        async def _sync_panel(group_hosts: list[dict]) -> dict[str, int]:
            counts = {"updated": 0, "unchanged": 0, "unmatched": 0, "write_errors": 0, "errors": 0}
            async with semaphore:
                # Logical hosts on one physical panel share its API and are kept
                # sequential to avoid login/session and inbound update races.
                for host in group_hosts:
                    host_name = host["host_name"]
                    try:
                        mapping = await asyncio.wait_for(
                            xui_api.get_connection_strings_for_host(host_name),
                            timeout=XUI_CONFIG_SYNC_HOST_TIMEOUT_SECONDS,
                        )
                    except Exception as k_e:
                        counts["errors"] += 1
                        logger.warning(
                            f"Failed to sync host '{host_name}': {k_e!r}",
                            exc_info=True,
                        )
                        continue

                    for key in keys_by_host[host_name]:
                        config = mapping.get(key.get("key_email"))
                        current_config = key.get("connection_string")
                        if not config:
                            counts["unmatched"] += 1
                        elif config == current_config:
                            counts["unchanged"] += 1
                        elif await asyncio.to_thread(
                            update_key_connection_string, key["key_id"], config, current_config
                        ):
                            counts["updated"] += 1
                        else:
                            counts["write_errors"] += 1
            return counts

        panel_results = await asyncio.gather(
            *(_sync_panel(group) for group in host_groups.values())
        )
        total_hosts = sum(len(group) for group in host_groups.values())

        return {
            "hosts_checked": total_hosts,
            **{
                key: sum(result[key] for result in panel_results)
                for key in ("updated", "unchanged", "unmatched", "write_errors", "errors")
            },
        }

    async def _fix_clients_job() -> dict:
        host_groups: dict[str, list[dict]] = defaultdict(list)
        for host in get_all_hosts(only_enabled=True):
            host_name = host.get("host_name")
            if not host_name:
                continue
            group_key = host_selector.panel_group_key(host.get("host_url"), host_name)
            host_groups[group_key].append(host)

        semaphore = asyncio.Semaphore(XUI_MAINTENANCE_PANEL_CONCURRENCY)

        async def _fix_panel(group_hosts: list[dict]) -> dict[str, int]:
            panel_fixed = 0
            panel_errors = 0
            async with semaphore:
                for host in group_hosts:
                    host_name = host["host_name"]
                    try:
                        fixed = await asyncio.wait_for(
                            xui_api.fix_all_client_parameters_on_host(host_name),
                            timeout=XUI_FIX_HOST_TIMEOUT_SECONDS,
                        )
                        panel_fixed += int(fixed)
                    except Exception as k_e:
                        panel_errors += 1
                        logger.warning(
                            f"Failed to fix clients on host '{host_name}': {k_e!r}",
                            exc_info=True,
                        )
            return {"fixed": panel_fixed, "errors": panel_errors}

        panel_results = await asyncio.gather(
            *(_fix_panel(group) for group in host_groups.values())
        )
        total_fixed = sum(result["fixed"] for result in panel_results)
        total_errors = sum(result["errors"] for result in panel_results)
        total_hosts = sum(len(group) for group in host_groups.values())

        return {
            "fixed": total_fixed,
            "hosts_checked": total_hosts,
            "errors": total_errors,
        }

    @flask_app.route("/")
    @login_required
    def index():
        return redirect(url_for("dashboard_page"))

    @flask_app.route("/dashboard")
    @login_required
    def dashboard_page():
        requested_period = (request.args.get("period") or "30").strip().lower()
        selected_period = (
            requested_period if requested_period in {"1", "7", "30", "all"} else "30"
        )
        period_days = None if selected_period == "all" else int(selected_period)
        problem_users = _build_problem_users()
        stats = {
            "user_count": get_user_count(),
            "total_keys": get_total_keys_count(),
            "total_spent": get_total_spent_sum(),
            "host_count": len(get_all_hosts()),
            "problem_users_count": len(problem_users),
        }

        page = request.args.get("page", 1, type=int)
        per_page = 8

        transactions, total_transactions = get_paginated_transactions(
            page=page, per_page=per_page
        )
        total_pages = ceil(total_transactions / per_page)

        purchase_kind = (request.args.get("purchases") or "all").strip().lower()
        if purchase_kind not in {"all", "money", "promo"}:
            purchase_kind = "all"
        analytics = _build_dashboard_analytics(
            days=period_days, purchase_kind=purchase_kind
        )
        profit = _build_profit_context(
            analytics["summary"]["period_revenue"], selected_period, period_days
        )
        common_data = get_common_template_data()

        return render_template(
            "dashboard.html",
            stats=stats,
            problem_users=problem_users[:10],
            analytics=analytics,
            profit=profit,
            transactions=transactions,
            current_page=page,
            total_pages=total_pages,
            period_options=_dashboard_period_options(selected_period),
            **common_data,
        )

    @flask_app.route("/dashboard/profit-settings", methods=["POST"])
    @login_required
    def update_profit_settings_route():
        tax_percent = _parse_percent_value(request.form.get("vlad_tax_percent"), 9.0)
        server_cost = _parse_money_value(request.form.get("server_cost_rub"), 0.0)
        if update_settings({
            "profit_vlad_tax_percent": str(tax_percent),
            "profit_server_cost_rub": str(server_cost),
        }):
            flash("Настройки дележа прибыли сохранены.", "success")
        else:
            flash("Не удалось сохранить настройки распределения прибыли.", "danger")
        return redirect(request.referrer or url_for("dashboard_page"))

    def _save_profit_period(period_start, period_end, settings, note, distribution_id=None):
        try:
            with sqlite3.connect(DB_FILE) as conn:
                conn.execute("BEGIN IMMEDIATE")
                if has_profit_distribution_overlap(
                    period_start, period_end, distribution_id, connection=conn
                ):
                    return "overlap"
                revenue = get_paid_revenue_between(period_start, period_end, connection=conn)
                calculated = _calculate_partner_profit(revenue, settings)
                values = {
                    "period_start": period_start,
                    "period_end": period_end,
                    "note": note,
                    "connection": conn,
                    **{
                        key: calculated[key]
                        for key in (
                            "revenue_rub", "bogdan_share_percent", "vlad_share_percent",
                            "vlad_tax_percent", "server_cost_rub", "bogdan_profit_rub",
                            "vlad_gross_rub", "vlad_tax_rub", "vlad_net_rub",
                        )
                    },
                }
                saved = (
                    create_profit_distribution(**values)
                    if distribution_id is None
                    else update_profit_distribution(distribution_id, **values)
                )
                return "saved" if saved else "not_saved"
        except sqlite3.Error:
            logger.exception("Could not save partner distribution")
            return "error"

    @flask_app.route("/dashboard/profit-distributions/create", methods=["POST"])
    @login_required
    def create_profit_distribution_route():
        settings = _profit_settings()
        now = time_utils.get_msk_now()
        now_iso = _profit_iso(now)
        current_month_start, _ = _month_bounds(now, 0)
        previous_month_start, previous_month_end = _month_bounds(now, -1)
        last_distribution = get_last_active_profit_distribution()
        project_start = _normalize_profit_dt(get_first_paid_transaction_date())
        last_distribution_end = _normalize_profit_dt(
            last_distribution.get("period_end") if last_distribution else None
        )
        selected_period = (request.form.get("selected_period") or "30").strip().lower()
        selected_days = (
            None
            if selected_period == "all"
            else int(selected_period)
            if selected_period in {"1", "7", "30"}
            else 30
        )
        selected_start, selected_end = _selected_period_bounds(
            selected_period, selected_days, now
        )
        period_scope = (request.form.get("distribution_period") or "unsettled").strip()
        period_options = {
            "unsettled": (
                last_distribution_end if last_distribution else project_start,
                now_iso,
            ),
            "current_month": (_profit_iso(current_month_start), now_iso),
            "previous_month": (
                _profit_iso(previous_month_start),
                _profit_iso(previous_month_end),
            ),
            "selected": (selected_start, selected_end),
            "all_time": (project_start, now_iso),
        }

        if period_scope == "custom":
            period_start = _parse_profit_dt_input(request.form.get("custom_period_start"))
            period_end = _parse_profit_dt_input(request.form.get("custom_period_end"))
            if not period_end:
                period_end = now_iso
        else:
            period_start, period_end = period_options.get(
                period_scope, period_options["unsettled"]
            )

        if not period_end:
            period_end = now_iso

        if period_start and datetime.fromisoformat(period_start) >= datetime.fromisoformat(
            period_end
        ):
            flash("Дата начала периода должна быть раньше даты окончания.", "warning")
            return redirect(request.referrer or url_for("dashboard_page"))

        settings["server_cost_rub"] = _parse_money_value(
            request.form.get("server_cost_rub"), settings["server_cost_rub"]
        )
        outcome = _save_profit_period(
            period_start, period_end, settings,
            (request.form.get("note") or "").strip() or None,
        )
        if outcome == "saved":
            flash("Распределение прибыли зафиксировано в истории.", "success")
        elif outcome == "overlap":
            flash("Этот период пересекается с уже зафиксированной выплатой.", "warning")
        else:
            flash("Не удалось зафиксировать распределение прибыли.", "danger")
        return redirect(request.referrer or url_for("dashboard_page"))

    @flask_app.route(
        "/dashboard/profit-distributions/<int:distribution_id>/update",
        methods=["POST"],
    )
    @login_required
    def update_profit_distribution_route(distribution_id: int):
        settings = {
            "bogdan_share_percent": _parse_percent_value(
                request.form.get("bogdan_share_percent"), 40.0
            ),
            "vlad_share_percent": _parse_percent_value(
                request.form.get("vlad_share_percent"), 60.0
            ),
            "vlad_tax_percent": _parse_percent_value(
                request.form.get("vlad_tax_percent"), 9.0
            ),
            "server_cost_rub": _parse_money_value(
                request.form.get("server_cost_rub"), 0.0
            ),
        }
        period_start = (request.form.get("period_start") or "").strip() or None
        period_end = (
            (request.form.get("period_end") or "").strip()
            or time_utils.get_msk_now().isoformat()
        )
        try:
            parsed_period_start = (
                datetime.fromisoformat(period_start) if period_start else None
            )
            parsed_period_end = datetime.fromisoformat(period_end)
        except ValueError:
            flash("Неверный формат даты периода.", "warning")
            return redirect(request.referrer or url_for("dashboard_page"))

        if parsed_period_start and parsed_period_start >= parsed_period_end:
            flash("Дата начала периода должна быть раньше даты окончания.", "warning")
            return redirect(request.referrer or url_for("dashboard_page"))

        outcome = _save_profit_period(
            period_start, period_end, settings,
            (request.form.get("note") or "").strip() or None, distribution_id,
        )
        if outcome == "saved":
            flash("Запись распределения обновлена.", "success")
        elif outcome == "overlap":
            flash("После правки период пересекается с другой фиксацией.", "warning")
        elif outcome == "not_saved":
            flash("Редактировать можно только активную запись распределения.", "warning")
        else:
            flash("Не удалось обновить распределение прибыли.", "danger")
        return redirect(request.referrer or url_for("dashboard_page"))

    @flask_app.route(
        "/dashboard/profit-distributions/<int:distribution_id>/paid",
        methods=["POST"],
    )
    @login_required
    def mark_profit_distribution_paid_route(distribution_id: int):
        ok = mark_profit_distribution_paid(distribution_id)
        flash(
            "Фиксация отмечена как выплаченная."
            if ok
            else "Можно отметить выплаченной только активную фиксацию.",
            "success" if ok else "warning",
        )
        return redirect(request.referrer or url_for("dashboard_page"))

    @flask_app.route(
        "/dashboard/profit-distributions/<int:distribution_id>/void",
        methods=["POST"],
    )
    @login_required
    def void_profit_distribution_route(distribution_id: int):
        ok = void_profit_distribution(distribution_id)
        flash(
            "Невыплаченная фиксация отменена. Следующий расчёт снова учтёт этот период."
            if ok
            else "Отменить можно только невыплаченную фиксацию.",
            "success" if ok else "warning",
        )
        return redirect(request.referrer or url_for("dashboard_page"))

    @flask_app.route("/users")
    @login_required
    def users_page():
        users = get_all_users()
        keys_by_user: dict[int, list[dict]] = defaultdict(list)
        for key in get_all_key_status_rows():
            keys_by_user[int(key["user_id"])].append(key)

        now = time_utils.get_msk_now()
        trial_days = _configured_trial_duration_days()
        for user in users:
            user["user_keys"] = keys_by_user.get(int(user["telegram_id"]), [])
            user["subscription_summary"] = _summarize_user_subscription(
                user, user["user_keys"], now, trial_duration_days=trial_days
            )
        user_metrics = _build_user_metrics(users)

        allowed_statuses = {
            "all",
            "paid",
            "paid_expired",
            "free",
            "trial",
            "trial_expired",
            "payment_pending",
            "free_expired",
            "support_only",
            "no_subscription",
            "banned",
            "trial_used",
            "paid_ever",
        }
        query, selected_status, requested_page, per_page = (
            _admin_list_request_args(allowed_statuses)
        )
        normalized_query = query.casefold()
        paid_user_ids: set[int] = set()
        if selected_status == "paid_ever":
            try:
                with sqlite3.connect(DB_FILE) as conn:
                    paid_user_ids = {
                        int(row[0])
                        for row in conn.execute(
                            """
                            SELECT DISTINCT user_id
                            FROM transactions
                            WHERE status = 'paid' AND COALESCE(amount_rub, 0) > 0
                            """
                        )
                    }
            except sqlite3.Error as e:
                logger.error("Failed to load paying users: %s", e, exc_info=True)

        filtered_users = []
        for user in users:
            summary = user["subscription_summary"]
            if selected_status == "trial_used" and not user.get("trial_used"):
                continue
            if (
                selected_status == "paid_ever"
                and int(user["telegram_id"]) not in paid_user_ids
            ):
                continue
            if (
                selected_status not in {"all", "trial_used", "paid_ever"}
                and summary["status"] != selected_status
            ):
                continue
            searchable = " ".join(
                str(value or "")
                for value in (
                    user.get("telegram_id"),
                    user.get("username"),
                    user.get("receipt_email"),
                    summary.get("label"),
                )
            ).casefold()
            if normalized_query and normalized_query not in searchable:
                continue
            filtered_users.append(user)

        paged_users, pagination = _paginate_admin_items(
            filtered_users, requested_page, per_page
        )
        order_expiry_dates = get_expired_vpn_order_dates(
            [
                int(user["telegram_id"])
                for user in paged_users
                if user["subscription_summary"]["status"] == "paid_expired"
                and user["subscription_summary"]["latest_paid_expiry"] is None
            ],
            now,
        )

        # Prepare plans for manual issuance
        all_hosts = get_all_hosts()
        # Structure: {'global': [plans], 'hosts': {hostname: [plans]}}
        issuance_data = {
            "global_plans": get_plans_for_host("ALL", service_type="xui"),
            "host_plans": {},
        }
        for host in all_hosts:
            plans = get_plans_for_host(host["host_name"], service_type="xui")
            if plans:
                issuance_data["host_plans"][host["host_name"]] = plans

        common_data = get_common_template_data()
        return render_template(
            "users.html",
            users=paged_users,
            order_expiry_dates=order_expiry_dates,
            user_metrics=user_metrics,
            list_query=query,
            selected_status=selected_status,
            pagination=pagination,
            issuance_data=issuance_data,
            **common_data,
        )

    @flask_app.route("/export/users.csv")
    @login_required
    def export_users_csv():
        rows = []
        now = time_utils.get_msk_now()
        keys_by_user: dict[int, list[dict]] = defaultdict(list)
        for key in get_all_key_status_rows():
            keys_by_user[int(key["user_id"])].append(key)
        trial_days = _configured_trial_duration_days()
        for user in get_all_users():
            keys = keys_by_user.get(int(user["telegram_id"]), [])
            summary = _summarize_user_subscription(
                user, keys, now, trial_duration_days=trial_days
            )
            rows.append(
                {
                    "telegram_id": user.get("telegram_id"),
                    "username": user.get("username") or "",
                    "receipt_email": user.get("receipt_email") or "",
                    "is_banned": int(bool(user.get("is_banned"))),
                    "trial_used": int(bool(user.get("trial_used"))),
                    "subscription_status": summary["status"],
                    "registration_date": user.get("registration_date") or "",
                    "total_spent": user.get("total_spent") or 0,
                    "total_months": user.get("total_months") or 0,
                    "keys_total": len(keys),
                    "keys_active": summary["active_total"],
                    "paid_keys_active": summary["paid_active"],
                    "paid_keys_total": summary["paid_keys_total"],
                    "latest_paid_expiry": (
                        time_utils.format_msk(summary["latest_paid_expiry"])
                        if summary["latest_paid_expiry"]
                        else ""
                    ),
                    "trial_keys_active": summary["trial_active"],
                    "pending_transactions": summary["pending_transaction_count"],
                    "free_transactions": summary["free_transaction_count"],
                    "support_tickets": summary["support_ticket_count"],
                    "support_messages": summary["support_message_count"],
                }
            )

        return _csv_response(
            rows,
            filename=f"users-{time_utils.get_msk_now().strftime('%Y%m%d-%H%M%S')}.csv",
            fieldnames=[
                "telegram_id",
                "username",
                "receipt_email",
                "is_banned",
                "trial_used",
                "subscription_status",
                "registration_date",
                "total_spent",
                "total_months",
                "keys_total",
                "keys_active",
                "paid_keys_active",
                "paid_keys_total",
                "latest_paid_expiry",
                "trial_keys_active",
                "pending_transactions",
                "free_transactions",
                "support_tickets",
                "support_messages",
            ],
        )

    @flask_app.route("/export/keys.csv")
    @login_required
    def export_keys_csv():
        rows = []
        all_keys = get_all_keys_with_usernames()
        for key in all_keys:
            rows.append(
                {
                    "key_id": key.get("key_id"),
                    "user_id": key.get("user_id"),
                    "username": key.get("username") or "",
                    "host_name": key.get("host_name") or "",
                    "key_email": key.get("key_email") or "",
                    "plan_id": key.get("plan_id"),
                    "days_left": key.get("days_left"),
                    "expiry_date": key.get("expiry_date") or "",
                    "created_date": key.get("created_date") or "",
                }
            )

        return _csv_response(
            rows,
            filename=f"keys-{time_utils.get_msk_now().strftime('%Y%m%d-%H%M%S')}.csv",
            fieldnames=[
                "key_id",
                "user_id",
                "username",
                "host_name",
                "key_email",
                "plan_id",
                "days_left",
                "expiry_date",
                "created_date",
            ],
        )

    @flask_app.route("/export/transactions.csv")
    @login_required
    def export_transactions_csv():
        rows = []
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("""
                SELECT transaction_id, payment_id, user_id, username, status, amount_rub,
                       amount_currency, currency_name, payment_method, metadata, created_date, paid_date
                FROM transactions
                ORDER BY COALESCE(paid_date, created_date) DESC
                """)
            for row in cursor.fetchall():
                rows.append(dict(row))

        return _csv_response(
            rows,
            filename=f"transactions-{time_utils.get_msk_now().strftime('%Y%m%d-%H%M%S')}.csv",
            fieldnames=[
                "transaction_id",
                "payment_id",
                "user_id",
                "username",
                "status",
                "amount_rub",
                "amount_currency",
                "currency_name",
                "payment_method",
                "metadata",
                "created_date",
                "paid_date",
            ],
        )

    @flask_app.route("/users/diagnostics/<int:user_id>")
    @login_required
    def user_diagnostics_page(user_id: int):
        user = get_user(user_id)
        if not user:
            flash(f"Пользователь {user_id} не найден.", "danger")
            return redirect(url_for("users_page"))

        keys = get_user_keys(user_id)
        now = time_utils.get_msk_now()
        rows = []
        issues_total = 0

        for key in keys:
            host_name = key.get("host_name")
            key_email = key.get("key_email")
            db_expiry = time_utils.parse_iso_to_msk(key.get("expiry_date"))
            db_active = bool(db_expiry and db_expiry > now)
            issue_list: list[str] = []

            panel_found = False
            panel_enabled = None
            panel_expiry = None
            panel_total = None
            panel_up = None
            panel_down = None

            host_data = get_host(host_name) if host_name else None
            if not host_data:
                issue_list.append("Хост отсутствует или удален из настроек")
            else:
                try:
                    api, inbound = xui_api.login_to_host(
                        host_url=host_data["host_url"],
                        username=host_data["host_username"],
                        password=host_data["host_pass"],
                        inbound_id=host_data["host_inbound_id"],
                        api_token=host_data.get("api_token"),
                    )
                    if not api or not inbound:
                        issue_list.append("Не удалось подключиться к панели XUI")
                    else:
                        inbound_fresh = api.inbound.get_by_id(inbound.id)
                        clients = (
                            (inbound_fresh.settings.clients or [])
                            if inbound_fresh
                            else []
                        )
                        client = next(
                            (
                                c
                                for c in clients
                                if getattr(c, "email", None) == key_email
                            ),
                            None,
                        )
                        if not client:
                            issue_list.append("Клиент отсутствует на панели XUI")
                        else:
                            panel_found = True
                            panel_enabled = bool(getattr(client, "enable", True))
                            panel_total = getattr(client, "total", None)
                            panel_up = getattr(client, "up", None)
                            panel_down = getattr(client, "down", None)
                            expiry_ms = int(getattr(client, "expiry_time", 0) or 0)
                            panel_expiry = (
                                time_utils.from_timestamp_ms(expiry_ms)
                                if expiry_ms > 0
                                else None
                            )

                            if db_active and not panel_enabled:
                                issue_list.append(
                                    "В БД ключ активен, но на панели выключен"
                                )
                            if (not db_active) and panel_enabled:
                                issue_list.append(
                                    "В БД ключ просрочен, но на панели включен"
                                )

                            if db_expiry and panel_expiry:
                                diff_seconds = abs(
                                    (db_expiry - panel_expiry).total_seconds()
                                )
                                if diff_seconds > 90:
                                    issue_list.append(
                                        f"Расхождение срока БД/панель: {int(diff_seconds // 60)} мин."
                                    )
                except Exception as e:
                    logger.error(
                        f"Diagnostics failed for user={user_id}, key={key_email}: {e}",
                        exc_info=True,
                    )
                    issue_list.append(f"Ошибка диагностики: {e}")

            if issue_list:
                issues_total += 1

            rows.append(
                {
                    "key_id": key.get("key_id"),
                    "host_name": host_name,
                    "key_email": key_email,
                    "plan_id": key.get("plan_id"),
                    "db_expiry": db_expiry,
                    "db_active": db_active,
                    "panel_found": panel_found,
                    "panel_enabled": panel_enabled,
                    "panel_expiry": panel_expiry,
                    "panel_total": panel_total,
                    "panel_up": panel_up,
                    "panel_down": panel_down,
                    "issues": issue_list,
                }
            )

        common_data = get_common_template_data()
        return render_template(
            "user_diagnostics.html",
            diagnostic_user=user,
            diagnostic_rows=rows,
            issues_total=issues_total,
            checked_total=len(rows),
            **common_data,
        )

    @flask_app.route("/keys")
    @login_required
    def keys_page():
        all_keys = get_all_keys_with_usernames()
        subscription_domain = get_setting("domain")
        now = time_utils.get_msk_now()
        enabled_xui_hosts = {
            host.get("host_name")
            for host in get_all_hosts(only_enabled=True)
            if host.get("host_name")
        }

        try:
            global_plan_ids = get_global_plan_ids()
        except Exception:
            global_plan_ids = set()
        trial_duration_days = _configured_trial_duration_days()

        # Group keys by user and mark global ones
        users_map = {}
        active_subscription_users: set[int] = set()
        active_trial_users: set[int] = set()
        active_paid_users: set[int] = set()
        expiry_cache: dict[tuple, tuple[dict, float]] = {}
        for key in all_keys:
            uid = key["user_id"]
            if uid not in users_map:
                users_map[uid] = {
                    "username": key.get("username") or f"User {uid}",
                    "user_id": uid,
                    "has_subscription_link": False,
                    "user_keys": [],
                }

            key["is_global"] = is_global_xui_key(
                key, global_plan_ids, enabled_xui_hosts
            )
            key["is_trial"] = _key_is_trial_for_owner(key, trial_duration_days)
            key["is_free_access"] = (
                _is_xui_key(key)
                and not key["is_trial"]
                and _key_plan_id(key) <= 0
            )
            cache_key = (key.get("expiry_date"), key["is_trial"])
            if cache_key not in expiry_cache:
                expiry = time_utils.parse_iso_to_msk(key.get("expiry_date"))
                expiry_cache[cache_key] = (
                    _build_key_expiry_status(expiry, is_trial=key["is_trial"], now=now),
                    expiry.timestamp() if expiry else 0.0,
                )
            key["expiry_status"], key["expiry_timestamp"] = expiry_cache[cache_key]
            if key["expiry_status"]["filter"] != "expired" and _is_xui_key(key):
                active_subscription_users.add(int(uid))
                if key["is_trial"]:
                    active_trial_users.add(int(uid))
                else:
                    active_paid_users.add(int(uid))
            key["has_copy_value"] = bool(
                (key.get("connection_string") or "").strip()
            )
            key["copy_kind"] = (
                "Telegram Proxy" if key.get("service_type") == "mtg" else "VPN ключ"
            )
            if not users_map[uid]["has_subscription_link"]:
                users_map[uid]["has_subscription_link"] = bool(
                    _build_subscription_link(
                        subscription_domain, key.get("subscription_token")
                    )
                )
            users_map[uid]["user_keys"].append(key)

        def _expiry_ts(key_item: dict) -> float:
            return key_item["expiry_timestamp"]

        # Keep only one GLOBAL key per host for display (latest expiry wins).
        # This prevents "3 servers from 2 hosts" when legacy duplicate rows exist.
        for user_data in users_map.values():
            global_by_host: dict[str, dict] = {}
            regular_keys: list[dict] = []
            for key in user_data["user_keys"]:
                if not key.get("is_global"):
                    regular_keys.append(key)
                    continue

                host_name = key.get("host_name") or ""
                prev = global_by_host.get(host_name)
                if not prev or _expiry_ts(key) >= _expiry_ts(prev):
                    global_by_host[host_name] = key

            deduped_global = sorted(global_by_host.values(), key=_expiry_ts)
            user_data["user_keys"] = deduped_global + regular_keys
            user_data["is_trial"] = bool(deduped_global) and all(
                key.get("is_trial") for key in deduped_global
            )
            user_data["is_free_access"] = bool(deduped_global) and all(
                key.get("is_free_access") for key in deduped_global
            )

        grouped_users = sorted(
            users_map.values(), key=lambda u: str(u["username"]).casefold()
        )
        key_stats = {
            "total_users": get_user_count(),
            "users_with_keys": len(grouped_users),
            "total_key_rows": len(all_keys),
            "active_subscriptions": len(active_subscription_users),
            "active_paid_users": len(active_paid_users),
            "active_trial_users": len(active_trial_users),
        }

        display_rows: list[dict] = []
        for user_data in grouped_users:
            global_keys = [
                key for key in user_data["user_keys"] if key.get("is_global")
            ]
            regular_keys = [
                key for key in user_data["user_keys"] if not key.get("is_global")
            ]
            if global_keys:
                first_key = global_keys[0]
                display_rows.append(
                    {
                        "kind": "global",
                        "user": user_data,
                        "key": first_key,
                        "global_keys": global_keys,
                        "filter_status": first_key["expiry_status"]["filter"],
                        "is_trial": bool(user_data["is_trial"]),
                        "search": " ".join(
                            [
                                str(user_data["user_id"]),
                                str(user_data["username"]),
                                "global",
                                *[
                                    f"{key.get('host_name') or ''} "
                                    f"{key.get('key_email') or ''}"
                                    for key in global_keys
                                ],
                            ]
                        ).casefold(),
                    }
                )
            for key in regular_keys:
                display_rows.append(
                    {
                        "kind": "regular",
                        "user": user_data,
                        "key": key,
                        "global_keys": [],
                        "filter_status": key["expiry_status"]["filter"],
                        "is_trial": bool(key["is_trial"]),
                        "search": " ".join(
                            str(value or "")
                            for value in (
                                user_data["user_id"],
                                user_data["username"],
                                key.get("host_name"),
                                key.get("key_email"),
                                key.get("key_id"),
                            )
                        ).casefold(),
                    }
                )

        allowed_statuses = {
            "all",
            "active",
            "expiring",
            "expired",
            "trial",
            "global",
        }
        query, selected_status, requested_page, per_page = (
            _admin_list_request_args(allowed_statuses)
        )
        normalized_query = query.casefold()

        def _key_row_matches(row: dict) -> bool:
            if normalized_query and normalized_query not in row["search"]:
                return False
            if selected_status == "all":
                return True
            if selected_status == "global":
                return row["kind"] == "global"
            if selected_status == "trial":
                return row["is_trial"]
            return row["filter_status"] == selected_status

        filtered_rows = [row for row in display_rows if _key_row_matches(row)]
        key_rows, pagination = _paginate_admin_items(
            filtered_rows, requested_page, per_page
        )
        previous_user_id = None
        for row in key_rows:
            user_id = row["user"]["user_id"]
            row["show_group_header"] = user_id != previous_user_id
            previous_user_id = user_id

        common_data = get_common_template_data()
        return render_template(
            "keys.html",
            key_rows=key_rows,
            key_stats=key_stats,
            list_query=query,
            selected_status=selected_status,
            pagination=pagination,
            task_statuses=_task_status_snapshot(),
            **common_data,
        )

    def _admin_secret_response(value: str | None, kind: str):
        if not value:
            return jsonify({"error": "Секрет не найден."}), 404
        response = jsonify({"value": value, "kind": kind})
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        return response

    @flask_app.route("/keys/<int:key_id>/secret")
    @login_required
    def key_secret_route(key_id: int):
        key = get_key_by_id(key_id)
        if not key:
            return _admin_secret_response(None, "")
        connection_string = (key.get("connection_string") or "").strip()
        if connection_string:
            kind = (
                "Telegram Proxy"
                if key.get("service_type") == "mtg"
                else "VPN ключ"
            )
            return _admin_secret_response(connection_string, kind)
        user = get_user(int(key["user_id"]))
        subscription_link = _build_subscription_link(
            get_setting("domain"), (user or {}).get("subscription_token")
        )
        return _admin_secret_response(subscription_link, "Subscription URL")

    @flask_app.route("/keys/bulk", methods=["POST"])
    @login_required
    @single_bulk_xui_action("keys_page")
    def bulk_keys_route():
        if (request.form.get("bulk_action") or "").strip() != "revoke":
            flash("Выберите действие для отмеченных ключей.", "warning")
            return redirect(url_for("keys_page"))

        key_ids = _requested_bulk_ids("key_ids", limit=250)
        if not key_ids:
            flash("Отметьте хотя бы один ключ.", "warning")
            return redirect(url_for("keys_page"))

        revoked_ids: list[int] = []
        skipped = 0
        failed = 0
        for key_id in key_ids:
            key = get_key_by_id(key_id)
            if not key:
                skipped += 1
                continue
            try:
                if _delete_remote_user_key(key):
                    revoked_ids.append(key_id)
                else:
                    failed += 1
            except Exception:
                failed += 1
                logger.exception("Bulk key revoke failed for key %s", key_id)

        if revoked_ids:
            local_deleted_count = delete_keys_by_ids(revoked_ids)
            if local_deleted_count != len(revoked_ids):
                failed += len(revoked_ids) - local_deleted_count
        else:
            local_deleted_count = 0

        flash(
            f"Отзыв ключей завершён: удалено — {local_deleted_count}; "
            f"пропущено — {skipped}; с ошибкой — {failed}. "
            "Ключи с ошибками сохранены в базе для повторной попытки.",
            "success" if failed == 0 else "warning",
        )
        return redirect(url_for("keys_page"))

    @flask_app.route("/users/<int:user_id>/subscription-secret")
    @login_required
    def user_subscription_secret_route(user_id: int):
        user = get_user(user_id)
        subscription_link = _build_subscription_link(
            get_setting("domain"), (user or {}).get("subscription_token")
        )
        return _admin_secret_response(subscription_link, "Subscription URL")

    @flask_app.route("/api/tasks/status", methods=["GET"])
    @login_required
    def tasks_status_route():
        return {"status": "success", "tasks": _task_status_snapshot()}

    def single_key_duration_operation(f):
        @wraps(f)
        def wrapped(key_id):
            key = get_key_by_id(key_id)
            if not key:
                return f(key_id)
            user_id = key["user_id"]
            if not subscription_operations.try_acquire(user_id):
                flash(
                    "Для этого пользователя уже выполняется выдача или синхронизация. Повторите позже.",
                    "warning",
                )
                return redirect(url_for("keys_page"))
            try:
                return f(key_id)
            finally:
                subscription_operations.release(user_id)

        return wrapped


    @flask_app.route("/keys/adjust/<int:key_id>", methods=["POST"])
    @login_required
    @single_key_duration_operation
    def adjust_key_duration(key_id):
        """Adjust key duration by days and/or hours. Supports negative values to reduce duration."""
        try:
            try:
                days_to_adjust = int((request.form.get("days") or "0").strip())
                hours_to_adjust = int((request.form.get("hours") or "0").strip())
            except (AttributeError, ValueError):
                flash("Дни и часы должны быть целыми числами.", "warning")
                return redirect(url_for("keys_page"))
            if not -365 <= days_to_adjust <= 365 or not -23 <= hours_to_adjust <= 23:
                flash(
                    "Допустимо от -365 до 365 дней и от -23 до 23 часов.",
                    "warning",
                )
                return redirect(url_for("keys_page"))

            # Calculate total seconds to adjust
            total_seconds = days_to_adjust * 86400 + hours_to_adjust * 3600

            if total_seconds == 0:
                flash("Укажите количество дней или часов для изменения.", "warning")
                return redirect(url_for("keys_page"))

            key_data = get_key_by_id(key_id)
            if not key_data:
                flash(f"Ключ {key_id} не найден.", "danger")
                return redirect(url_for("keys_page"))
            if (
                key_data.get("service_type") == "mtg"
                and (hours_to_adjust != 0 or days_to_adjust <= 0)
            ):
                flash(
                    "Telegram Proxy можно продлить только на положительное число полных дней.",
                    "warning",
                )
                return redirect(url_for("keys_page"))

            # Check if this key belongs to a Global Plan
            global_plan_ids = get_global_plan_ids()

            def belongs_to_global_vpn(key):
                return key.get("service_type", "xui") == "xui" and (
                    key.get("plan_id") == 0 or is_global_xui_key(key, global_plan_ids)
                )

            is_global = belongs_to_global_vpn(key_data)

            keys_to_adjust = [key_data]
            if is_global:
                user_keys = get_user_keys(key_data["user_id"])
                # Find other global keys for this user
                for k in user_keys:
                    if k["key_id"] != key_id and belongs_to_global_vpn(k):
                        keys_to_adjust.append(k)

            success_count = 0
            failed_hosts = []
            new_expiry_date = None
            positive_target_ms = None
            xui_target_ms = None
            if total_seconds > 0 or is_global:
                stored_expiries = [
                    time_utils.parse_iso_to_msk(item.get("expiry_date"))
                    for item in keys_to_adjust
                ]
                stored_expiries = [value for value in stored_expiries if value]
                duration_base = max([time_utils.get_msk_now(), *stored_expiries])
                common_target_ms = time_utils.get_timestamp_ms(
                    duration_base + timedelta(seconds=total_seconds)
                )
                if total_seconds > 0:
                    positive_target_ms = common_target_ms
                if key_data.get("service_type", "xui") == "xui":
                    xui_target_ms = common_target_ms

            for k in keys_to_adjust:
                if k.get("service_type") == "mtg":
                    try:
                        node_id = int(k.get("xui_client_uuid") or 0)
                    except (TypeError, ValueError):
                        logger.error(
                            "Cannot adjust MTG key_id=%s: invalid node id %r.",
                            k.get("key_id"),
                            k.get("xui_client_uuid"),
                        )
                        continue
                    panel_details = _run_async(
                        mtg_api.get_proxy_details(k["host_name"], k["key_email"])
                    )
                    panel_expiry_ms = int(
                        (panel_details or {}).get("expiry_timestamp_ms") or 0
                    )
                    if panel_expiry_ms <= 0 or positive_target_ms is None:
                        logger.error(
                            "Cannot safely extend MTG key_id=%s: panel expiry is unavailable.",
                            k.get("key_id"),
                        )
                        continue
                    if panel_expiry_ms >= positive_target_ms:
                        new_expiry_ms = panel_expiry_ms
                    else:
                        remaining_ms = positive_target_ms - panel_expiry_ms
                        renew_days = max(
                            1, (remaining_ms + 86_400_000 - 1) // 86_400_000
                        )
                        new_expiry_ms = _run_async(
                            mtg_api.renew_proxy_for_user(
                                k["host_name"],
                                k["key_email"],
                                node_id,
                                renew_days,
                                panel_expiry_ms,
                            )
                        )
                    if not new_expiry_ms:
                        continue
                    expiry_dt = time_utils.from_timestamp_ms(new_expiry_ms)
                    updated = update_key_info(k["key_id"], expiry_dt)
                    if not updated:
                        logger.error(
                            "Admin MTG duration adjustment succeeded on host %s but DB update failed for key_id=%s.",
                            k["host_name"],
                            k["key_id"],
                        )
                        continue
                    success_count += 1
                    new_expiry_date = expiry_dt
                    continue

                try:
                    if xui_target_ms is not None:
                        result = _run_async(
                            xui_api.create_or_update_key_on_host_absolute_expiry(
                                host_name=k["host_name"],
                                email=k["key_email"],
                                target_expiry_ms=xui_target_ms,
                                telegram_id=None,
                                preserve_longer_expiry=not is_global,
                            )
                        )
                    else:
                        result = _run_async(
                            xui_api.create_or_update_key_on_host_seconds(
                                host_name=k["host_name"],
                                email=k["key_email"],
                                seconds_to_add=total_seconds,
                                telegram_id=None,
                            )
                        )
                except TimeoutError:
                    logger.exception(
                        "Timed out adjusting key_id=%s on host %s",
                        k["key_id"], k["host_name"],
                    )
                    failed_hosts.append(k["host_name"])
                    continue

                if result and (
                    not is_global or int(result["expiry_timestamp_ms"]) == xui_target_ms
                ):
                    # Update local DB with new expiry from result
                    expiry_dt = time_utils.from_timestamp_ms(
                        result["expiry_timestamp_ms"]
                    )
                    updated = update_key_info(
                        k["key_id"], expiry_dt, result.get("connection_string")
                    )
                    if not updated:
                        logger.error(
                            "Admin duration adjustment succeeded on host %s but DB update failed for key_id=%s.",
                            k["host_name"],
                            k["key_id"],
                        )
                        failed_hosts.append(k["host_name"])
                        continue
                    success_count += 1
                    new_expiry_date = expiry_dt
                else:
                    failed_hosts.append(k["host_name"])

            deferred_saved = False
            if is_global and success_count and failed_hosts:
                deferred_saved = set_xui_keys_expiry(
                    key_data["user_id"], [key["key_id"] for key in keys_to_adjust],
                    xui_target_ms,
                )
                if deferred_saved:
                    flash(
                        "Единый срок сохранён. Недоступные серверы применят его после восстановления.",
                        "warning",
                    )

            if failed_hosts and not deferred_saved:
                flash(
                    f"Не удалось обновить {len(failed_hosts)} ключ(а): "
                    + ", ".join(failed_hosts)
                    + ". Проверьте сроки перед повторной попыткой.",
                    "warning",
                )

            if success_count > 0:
                # Format the change message
                action_text = "продлена" if total_seconds > 0 else "уменьшена"
                time_parts = []
                abs_days = abs(days_to_adjust)
                abs_hours = abs(hours_to_adjust)
                if abs_days > 0:
                    time_parts.append(f"{abs_days} дн.")
                if abs_hours > 0:
                    time_parts.append(f"{abs_hours} ч.")
                time_str = " ".join(time_parts) if time_parts else "0"

                if not failed_hosts or deferred_saved:
                    if total_seconds > 0:
                        msg_text = (
                            f"🎁 <b>Вам начислен бонус!</b>\n\n"
                            f"Администратор продлил вашу подписку на <b>{time_str}</b>."
                        )
                    else:
                        msg_text = (
                            f"⚠️ <b>Изменение подписки</b>\n\n"
                            f"Срок вашей подписки был уменьшен на <b>{time_str}</b>."
                        )
                    if new_expiry_date:
                        msg_text += f"\nНовая дата окончания: <b>{new_expiry_date:%d.%m.%Y %H:%M} МСК</b>"
                    _notify_subscription_change(key_data["user_id"], msg_text)

                if is_global and failed_hosts:
                    flash(
                        f"Частично обновлено {success_count} из {len(keys_to_adjust)} ключей.",
                        "warning",
                    )
                elif is_global:
                    flash(
                        f"Глобальная подписка {action_text}! Обновлено {success_count} ключей на {time_str}.",
                        "success",
                    )
                else:
                    service_label = (
                        "Telegram Proxy"
                        if key_data.get("service_type") == "mtg"
                        else f"Ключ #{key_id}"
                    )
                    flash(f"{service_label} успешно изменён на {time_str}.", "success")
            else:
                service_label = (
                    "Telegram Proxy"
                    if key_data.get("service_type") == "mtg"
                    else "XUI"
                )
                flash(f"Ошибка при изменении ключа(ей) на сервере {service_label}.", "danger")

        except Exception as e:
            logger.error(f"Error adjusting key duration: {e}", exc_info=True)
            flash("Произошла ошибка при изменении.", "danger")

        return redirect(url_for("keys_page"))

    @flask_app.route("/keys/sync", methods=["POST"])
    @login_required
    def sync_keys_configs():
        task_acquired = False
        try:
            loop = current_app.config.get("EVENT_LOOP")
            if not loop or not loop.is_running():
                flash("Цикл событий недоступен. Перезапустите приложение.", "danger")
                return redirect(url_for("keys_page"))

            task_acquired = _try_start_maintenance_task()
            if not task_acquired:
                flash(
                    "Другая задача обслуживания уже выполняется. Дождитесь её завершения.",
                    "warning",
                )
                return redirect(url_for("keys_page"))

            _set_task_status(
                "sync_configs", "running", "Синхронизация конфигов запущена"
            )

            async def _sync_all_keys_wrapper():
                try:
                    result = await _sync_keys_job()
                    has_errors = any(result[key] for key in ("errors", "unmatched", "write_errors"))
                    _set_task_status(
                        "sync_configs",
                        "error" if has_errors else "success",
                        f"Обновлено {result['updated']}, без изменений {result['unchanged']}, "
                        f"без соответствия {result['unmatched']}, "
                        f"ошибок сохранения {result['write_errors']}, "
                        f"ошибок панелей {result['errors']}.",
                        details=result,
                    )
                    logger.info(f"Sync keys completed: {result}")
                except Exception as e:
                    logger.error(
                        f"Error in sync keys background job: {e}", exc_info=True
                    )
                    _set_task_status(
                        "sync_configs", "error", f"Ошибка синхронизации: {e}"
                    )
                finally:
                    _finish_maintenance_task()

            asyncio.run_coroutine_threadsafe(_sync_all_keys_wrapper(), loop)
            flash("Синхронизация ключей запущена в фоне. Проверьте логи позже.", "info")
        except Exception as e:
            if task_acquired:
                _finish_maintenance_task()
            logger.error(f"Error syncing keys: {e}", exc_info=True)
            _set_task_status("sync_configs", "error", f"Не удалось запустить: {e}")
            flash("Не удалось запустить синхронизацию ключей.", "danger")

        return redirect(url_for("keys_page"))

    @flask_app.route("/keys/fix-parameters", methods=["POST"])
    @login_required
    def fix_client_parameters():
        task_acquired = False
        try:
            loop = current_app.config.get("EVENT_LOOP")
            if not loop or not loop.is_running():
                flash("Цикл событий недоступен. Перезапустите приложение.", "danger")
                return redirect(url_for("keys_page"))

            task_acquired = _try_start_maintenance_task()
            if not task_acquired:
                flash(
                    "Другая задача обслуживания уже выполняется. Дождитесь её завершения.",
                    "warning",
                )
                return redirect(url_for("keys_page"))

            _set_task_status(
                "fix_parameters", "running", "Исправление параметров запущено"
            )

            async def _fix_all_clients_wrapper():
                try:
                    result = await _fix_clients_job()
                    has_errors = result["errors"] > 0
                    _set_task_status(
                        "fix_parameters",
                        "error" if has_errors else "success",
                        (
                            f"Завершено с ошибками: {result['errors']} хост(а)"
                            if has_errors
                            else f"Готово: исправлено {result['fixed']} клиентов"
                        ),
                        details=result,
                    )
                    logger.info(f"Fix parameters completed: {result}")
                except Exception as e:
                    logger.error(
                        f"Fix parameters background job failed: {e}", exc_info=True
                    )
                    _set_task_status(
                        "fix_parameters", "error", f"Ошибка исправления: {e}"
                    )
                finally:
                    _finish_maintenance_task()

            asyncio.run_coroutine_threadsafe(_fix_all_clients_wrapper(), loop)
            flash(
                "Исправление параметров запущено в фоне. Проверьте логи позже.", "info"
            )
        except Exception as e:
            if task_acquired:
                _finish_maintenance_task()
            logger.error(f"Fix parameters error: {e}", exc_info=True)
            _set_task_status("fix_parameters", "error", f"Не удалось запустить: {e}")
            flash("Не удалось запустить исправление параметров клиентов.", "danger")
        return redirect(url_for("keys_page"))

    @flask_app.route("/keys/maintenance", methods=["POST"])
    @login_required
    def maintenance_route():
        task_acquired = False
        try:
            loop = current_app.config.get("EVENT_LOOP")
            if not loop or not loop.is_running():
                flash("Цикл событий недоступен. Перезапустите приложение.", "danger")
                return redirect(url_for("keys_page"))

            task_acquired = _try_start_maintenance_task()
            if not task_acquired:
                flash(
                    "Другая задача обслуживания уже выполняется. Дождитесь её завершения.",
                    "warning",
                )
                return redirect(url_for("keys_page"))

            _set_task_status(
                "maintenance", "running", "Комплексное обслуживание запущено"
            )
            _set_task_status(
                "fix_parameters", "running", "Исправление параметров запущено"
            )

            async def _maintenance_wrapper():
                try:
                    fix_result = await _fix_clients_job()
                    fix_has_errors = fix_result["errors"] > 0
                    _set_task_status(
                        "fix_parameters",
                        "error" if fix_has_errors else "success",
                        (
                            f"Завершено с ошибками: {fix_result['errors']} хост(а)"
                            if fix_has_errors
                            else f"Готово: исправлено {fix_result['fixed']} клиентов"
                        ),
                        details=fix_result,
                    )
                    _set_task_status(
                        "sync_configs",
                        "running",
                        "Синхронизация конфигов запущена",
                    )
                    sync_result = await _sync_keys_job()
                    sync_has_errors = sync_result["errors"] > 0
                    _set_task_status(
                        "sync_configs",
                        "error" if sync_has_errors else "success",
                        (
                            f"Завершено с ошибками: {sync_result['errors']} хост(а)"
                            if sync_has_errors
                            else f"Готово: обновлено {sync_result['updated']} ключей"
                        ),
                        details=sync_result,
                    )
                    has_errors = fix_has_errors or sync_has_errors
                    _set_task_status(
                        "maintenance",
                        "error" if has_errors else "success",
                        (
                            "Комплексное обслуживание завершено с ошибками"
                            if has_errors
                            else "Комплексное обслуживание завершено"
                        ),
                        details={"sync": sync_result, "fix": fix_result},
                    )
                except Exception as e:
                    logger.error(
                        f"Maintenance background job failed: {e}", exc_info=True
                    )
                    _set_task_status(
                        "maintenance", "error", f"Ошибка обслуживания: {e}"
                    )
                finally:
                    _finish_maintenance_task()

            asyncio.run_coroutine_threadsafe(_maintenance_wrapper(), loop)
            flash("Комплексное обслуживание запущено в фоне.", "info")
        except Exception as e:
            if task_acquired:
                _finish_maintenance_task()
            logger.error(f"Maintenance route error: {e}", exc_info=True)
            _set_task_status("maintenance", "error", f"Не удалось запустить: {e}")
            flash("Не удалось запустить комплексное обслуживание.", "danger")
        return redirect(url_for("keys_page"))

    @flask_app.route("/settings", methods=["GET", "POST"])
    @login_required
    def settings_page():
        if request.method == "POST":
            admin_ids_value = request.form.get("admin_telegram_id")
            if admin_ids_value is not None:
                try:
                    admin_ids_value = normalize_admin_telegram_ids(admin_ids_value)
                except ValueError:
                    flash(
                        "Telegram ID администраторов должны быть положительными числами через запятую.",
                        "danger",
                    )
                    return redirect(url_for("settings_page"))

            subscription_update_interval = request.form.get(
                "subscription_update_interval_hours"
            )
            if subscription_update_interval not in {"1", "3", "6", "12", "24"}:
                flash(
                    "Интервал обновления Happ должен быть 1, 3, 6, 12 или 24 часа.",
                    "danger",
                )
                return redirect(url_for("settings_page"))

            try:
                auto_cpu = float(
                    request.form.get("auto_selector_max_cpu_percent", "90")
                )
                auto_memory = float(
                    request.form.get("auto_selector_max_memory_percent", "90")
                )
                if not 50 <= auto_cpu <= 100 or not 50 <= auto_memory <= 100:
                    raise ValueError
            except (TypeError, ValueError):
                flash(
                    "Порог CPU и памяти для автовыбора должен быть от 50 до 100%.",
                    "danger",
                )
                return redirect(url_for("settings_page"))

            try:
                ip_limit_max = int(request.form.get("ip_limit_max_ips", "10"))
                ip_limit_grace = int(
                    request.form.get("ip_limit_warning_grace_hours", "24")
                )
                ip_limit_activity_window = int(
                    request.form.get("ip_limit_activity_window_minutes", "10")
                )
                if not 1 <= ip_limit_max <= 100:
                    raise ValueError
                if not 1 <= ip_limit_grace <= 168:
                    raise ValueError
                if not 1 <= ip_limit_activity_window <= 60:
                    raise ValueError
            except (TypeError, ValueError):
                flash(
                    "Лимит IP должен быть от 1 до 100, окно активности — от 1 "
                    "до 60 минут, время предупреждения — от 1 до 168 часов.",
                    "danger",
                )
                return redirect(url_for("settings_page"))

            changes = {}
            password = request.form.get("panel_password")
            if password:
                changes["panel_password"] = generate_password_hash(password)

            checkbox_keys = (
                "force_subscription",
                "show_about_menu_item",
                "sbp_enabled",
                "trial_enabled",
                "enable_referrals",
                "p2p_enabled",
                "stars_enabled",
                "yookassa_enabled",
                "cryptobot_enabled",
                "enable_admin_payment_notifications",
                "enable_admin_trial_notifications",
                "email_prompt_enabled",
                "enable_promo_codes",
                "happ_routing_enabled",
                "auto_selector_enabled",
                "ip_limit_enabled",
            )
            for checkbox_key in checkbox_keys:
                values = request.form.getlist(checkbox_key)
                value = values[-1] if values else "false"
                changes[checkbox_key] = "true" if value == "true" else "false"

            for key in ALL_SETTINGS_KEYS:
                if key == "panel_password" or key in checkbox_keys:
                    continue
                value = request.form.get(key)
                if value is not None:
                    if key == "admin_telegram_id":
                        value = admin_ids_value
                    if key in SECRET_SETTINGS_KEYS and not value.strip():
                        continue
                    changes[key] = value

            if not update_settings(changes):
                flash("Не удалось сохранить настройки. Изменения не применены.", "danger")
                return redirect(url_for("settings_page"))
            flash("Настройки успешно сохранены!", "success")
            return redirect(url_for("settings_page"))

        common_data = get_common_template_data()
        return render_template(
            "settings.html", **_load_settings_page_context(), **common_data
        )

    def _release_ip_limits_from_admin(user_ids: list[int] | None):
        released = release_xui_ip_limit_users(user_ids)
        if not released:
            flash("Активные ограничения для снятия не найдены.", "warning")
            return redirect(url_for("settings_page") + "#ip-limit-settings")

        released_user_ids = [int(item["user_id"]) for item in released]
        targets = _ip_limit_targets_for_users(released_user_ids)
        try:
            result = _run_async(
                _sync_ip_limit_value(targets, 0),
                timeout=120,
            )
        except Exception as e:
            logger.error(
                "IP limits were released in DB, but immediate panel sync failed: %s",
                e,
                exc_info=True,
            )
            flash(
                f"В базе снято ограничений: {len(released)}. Панели не ответили сразу; "
                "фоновая синхронизация повторит сброс автоматически.",
                "warning",
            )
            return redirect(url_for("settings_page") + "#ip-limit-settings")

        if result["errors"] or result["not_found"]:
            flash(
                f"Снято ограничений: {len(released)}. Не удалось сразу обновить: "
                f"{result['errors'] + result['not_found']}; фоновая синхронизация "
                "повторит попытку.",
                "warning",
            )
        else:
            flash(
                f"Снято ограничений: {len(released)}. Мониторинг продолжает работу.",
                "success",
            )
        return redirect(url_for("settings_page") + "#ip-limit-settings")

    @flask_app.route(
        "/settings/ip-limit-users/<int:user_id>/enforce",
        methods=["POST"],
    )
    @login_required
    def enforce_ip_limit_route(user_id: int):
        enforced = enforce_xui_ip_limit_user_now(user_id)
        if not enforced:
            flash(
                "Предупреждение не найдено или ограничение уже применено.",
                "warning",
            )
            return redirect(url_for("settings_page") + "#ip-limit-settings")

        try:
            configured_limit = max(
                1,
                min(int(get_setting("ip_limit_max_ips") or 10), 100),
            )
        except (TypeError, ValueError):
            configured_limit = 10

        try:
            targets = _ip_limit_targets_for_users([user_id])
            result = _run_async(
                _sync_ip_limit_value(targets, configured_limit),
                timeout=120,
            )
        except Exception as e:
            logger.error(
                "IP limit was enforced in DB, but immediate panel sync failed: %s",
                e,
                exc_info=True,
            )
            flash(
                "Ограничение включено в базе. Панель не ответила сразу; "
                "фоновая синхронизация повторит применение автоматически.",
                "warning",
            )
            return redirect(url_for("settings_page") + "#ip-limit-settings")

        if result["errors"] or result["not_found"]:
            flash(
                "Ограничение включено. Панель не подтвердила применение; "
                "фоновая синхронизация повторит попытку.",
                "warning",
            )
        else:
            flash(
                f"Принудительное ограничение {configured_limit} IP включено "
                "на всех конфигурациях пользователя.",
                "success",
            )
        return redirect(url_for("settings_page") + "#ip-limit-settings")

    @flask_app.route(
        "/settings/ip-limit-users/<int:user_id>/release",
        methods=["POST"],
    )
    @login_required
    def release_ip_limit_route(user_id: int):
        return _release_ip_limits_from_admin([user_id])

    @flask_app.route("/settings/ip-limit-users/release-all", methods=["POST"])
    @login_required
    def release_all_ip_limits_route():
        return _release_ip_limits_from_admin(None)

    @flask_app.route("/start-shop-bot", methods=["POST"])
    @login_required
    def start_shop_bot_route():
        result = _bot_controller.start_shop_bot()
        flash(
            result.get("message", "An error occurred."),
            "success" if result.get("status") == "success" else "danger",
        )
        return redirect(request.referrer or url_for("dashboard_page"))

    @flask_app.route("/stop-shop-bot", methods=["POST"])
    @login_required
    def stop_shop_bot_route():
        result = _bot_controller.stop_shop_bot()
        flash(
            result.get("message", "An error occurred."),
            "success" if result.get("status") == "success" else "danger",
        )
        return redirect(request.referrer or url_for("dashboard_page"))

    @flask_app.route("/start-support-bot", methods=["POST"])
    @login_required
    def start_support_bot_route():
        result = _bot_controller.start_support_bot()
        flash(
            result.get("message", "An error occurred."),
            "success" if result.get("status") == "success" else "danger",
        )
        return redirect(request.referrer or url_for("dashboard_page"))

    @flask_app.route("/stop-support-bot", methods=["POST"])
    @login_required
    def stop_support_bot_route():
        result = _bot_controller.stop_support_bot()
        flash(
            result.get("message", "An error occurred."),
            "success" if result.get("status") == "success" else "danger",
        )
        return redirect(request.referrer or url_for("dashboard_page"))

    # ==========================
    # UPDATE SYSTEM ROUTES
    # ==========================
    @flask_app.route("/updates", methods=["GET"])
    @login_required
    def updates_page():
        common_data = get_common_template_data()
        current_version = APP_VERSION
        return render_template(
            "updates.html", current_version=current_version, **common_data
        )

    @flask_app.route("/api/updates/check", methods=["POST"])
    @login_required
    def check_updates_route():
        result = update_manager.check_for_updates()
        if "error" in result:
            return {"status": "error", "message": result["error"]}, 500
        return {"status": "success", "data": result}

    @flask_app.route("/api/updates/perform", methods=["POST"])
    @login_required
    def perform_update_route():
        # This is a potentially long running task, ideally should be async.
        # But since it restarts the app, we can just return and let it die.
        result = update_manager.perform_update()
        if result["status"] == "error":
            return {"status": "error", "message": result["message"]}, 500

        # On success, the container will likely restart shortly, so the frontend might see a network error or reload.
        return {"status": "success", "message": result["message"]}

    @flask_app.route("/users/ban/<int:user_id>", methods=["POST"])
    @login_required
    def ban_user_route(user_id):
        if ban_user(user_id):
            flash(f"Пользователь {user_id} был заблокирован.", "success")
        else:
            flash("Блокировка не сохранена. Проверьте пользователя и логи.", "danger")
        return redirect(url_for("users_page"))

    def _requested_bulk_ids(field_name: str, *, limit: int = 100) -> list[int]:
        """Parse a bounded, de-duplicated list of positive integer form IDs."""
        parsed_ids: list[int] = []
        seen: set[int] = set()
        for raw_value in request.form.getlist(field_name):
            try:
                item_id = int(raw_value)
            except (TypeError, ValueError):
                continue
            if item_id <= 0 or item_id in seen:
                continue
            seen.add(item_id)
            parsed_ids.append(item_id)
            if len(parsed_ids) >= limit:
                break
        return parsed_ids

    def _revoke_user_keys(user_id: int) -> dict:
        """Revoke a user's keys remotely and delete only successful local rows."""
        keys_to_revoke = get_user_keys(user_id)
        deleted_key_ids: list[int] = []
        failed_keys: list[str] = []

        for key in keys_to_revoke:
            try:
                if _delete_remote_user_key(key):
                    if key.get("key_id") is not None:
                        deleted_key_ids.append(int(key["key_id"]))
                else:
                    failed_keys.append(
                        key.get("key_email") or f"key:{key.get('key_id')}"
                    )
            except Exception as exc:
                logger.error(
                    "Failed to revoke key '%s' for user %s: %s",
                    key.get("key_email"),
                    user_id,
                    exc,
                    exc_info=True,
                )
                failed_keys.append(key.get("key_email") or f"key:{key.get('key_id')}")

        if deleted_key_ids:
            local_deleted_count = delete_keys_by_ids(deleted_key_ids)
            if local_deleted_count != len(deleted_key_ids):
                failed_keys.append("ошибка удаления отозванных ключей из локальной БД")
        return {
            "total": len(keys_to_revoke),
            "revoked": local_deleted_count if deleted_key_ids else 0,
            "failed": failed_keys,
        }

    @flask_app.route("/users/unban/<int:user_id>", methods=["POST"])
    @login_required
    def unban_user_route(user_id):
        if unban_user(user_id):
            flash(f"Пользователь {user_id} был разблокирован.", "success")
        else:
            flash("Разблокировка не сохранена. Проверьте пользователя и логи.", "danger")
        return redirect(url_for("users_page"))

    @flask_app.route("/users/revoke/<int:user_id>", methods=["POST"])
    @login_required
    def revoke_keys_route(user_id):
        result = _revoke_user_keys(user_id)
        if not result["failed"]:
            flash(
                f"Все {result['total']} ключей для пользователя {user_id} были успешно отозваны.",
                "success",
            )
        else:
            flash(
                f"Удалось отозвать {result['revoked']} из {result['total']} ключей для пользователя {user_id}. "
                "Локально удалены только успешно отозванные ключи; остальные сохранены для повторной попытки.",
                "warning",
            )
            logger.warning(
                "User %s revoke aborted for keys still present on remote side: %s",
                user_id,
                ", ".join(result["failed"]),
            )

        return redirect(url_for("users_page"))

    @flask_app.route("/users/bulk", methods=["POST"])
    @login_required
    @single_bulk_xui_action("users_page")
    def bulk_users_route():
        action = (request.form.get("bulk_action") or "").strip()
        user_ids = _requested_bulk_ids("user_ids")
        allowed_actions = {"ban", "unban", "revoke", "delete"}
        if action not in allowed_actions or not user_ids:
            flash("Выберите пользователей и массовое действие.", "warning")
            return redirect(url_for("users_page"))

        completed = 0
        skipped = 0
        failed = 0
        for user_id in user_ids:
            if not get_user(user_id):
                skipped += 1
                continue
            try:
                if action == "ban":
                    if not ban_user(user_id):
                        failed += 1
                        continue
                elif action == "unban":
                    if not unban_user(user_id):
                        failed += 1
                        continue
                elif action == "revoke":
                    result = _revoke_user_keys(user_id)
                    if result["failed"]:
                        failed += 1
                        continue
                else:
                    result = _revoke_user_keys(user_id)
                    if result["failed"]:
                        failed += 1
                        continue
                    if not delete_user_everywhere(user_id):
                        failed += 1
                        continue
                completed += 1
            except Exception:
                failed += 1
                logger.exception(
                    "Bulk user action '%s' failed for user %s", action, user_id
                )

        action_labels = {
            "ban": "заблокировано",
            "unban": "разблокировано",
            "revoke": "ключи отозваны",
            "delete": "удалено",
        }
        category = "success" if failed == 0 else "warning"
        flash(
            f"Массовое действие завершено: {action_labels[action]} — {completed}; "
            f"пропущено — {skipped}; с ошибкой — {failed}.",
            category,
        )
        return redirect(url_for("users_page"))

    @flask_app.route("/users/issue-key/<int:user_id>", methods=["POST"])
    @login_required
    @single_manual_issue_per_user
    def issue_key_route(user_id):
        try:
            custom_days_raw = (request.form.get("custom_days") or "").strip()
            plan_id = request.form.get("plan_id")

            user = get_user(user_id)
            if not user:
                flash("Ошибка: Пользователь не найден.", "danger")
                return redirect(url_for("users_page"))

            # A custom number of days sets one expiry for every existing key.
            # Keep plan IDs so a trial grant does not become a paid purchase.
            if custom_days_raw:
                try:
                    custom_days = int(custom_days_raw)
                except ValueError:
                    flash("Количество дней должно быть целым числом.", "danger")
                    return redirect(url_for("users_page"))
                if not 1 <= custom_days <= 3650:
                    flash("Укажите от 1 до 3650 дней.", "warning")
                    return redirect(url_for("users_page"))

                user_keys = get_user_keys(user_id)
                if not user_keys:
                    flash(
                        "У пользователя ещё нет подписки. Сначала выдайте тариф.",
                        "warning",
                    )
                    return redirect(url_for("users_page"))

                if any(key.get("service_type") == "mtg" for key in user_keys):
                    flash(
                        "Для Telegram Proxy нельзя установить точный срок через эту форму.",
                        "warning",
                    )
                    return redirect(url_for("users_page"))

                target_expiry_ms = time_utils.get_timestamp_ms(
                    time_utils.get_msk_now() + timedelta(days=custom_days)
                )
                updated_count = 0

                async def update_duration(key):
                    nonlocal updated_count
                    try:
                        result = await asyncio.wait_for(
                            xui_api.create_or_update_key_on_host_absolute_expiry(
                                host_name=key["host_name"],
                                email=key["key_email"],
                                target_expiry_ms=target_expiry_ms,
                                telegram_id=str(user_id),
                                preserve_longer_expiry=False,
                            ),
                            timeout=45,
                        )
                        if not result or int(result["expiry_timestamp_ms"]) != target_expiry_ms:
                            logger.error(
                                "Manual duration grant did not reach target for user=%s key_id=%s",
                                user_id,
                                key["key_id"],
                            )
                            return
                        if await asyncio.to_thread(
                            update_key_info,
                            key["key_id"],
                            time_utils.from_timestamp_ms(
                                result["expiry_timestamp_ms"]
                            ),
                            result.get("connection_string"),
                        ):
                            updated_count += 1
                    except Exception:
                        logger.exception(
                            "Manual duration grant failed for user=%s key_id=%s",
                            user_id,
                            key.get("key_id"),
                        )

                _run_async(
                    run_panel_jobs(
                        user_keys, lambda key: key["host_name"], update_duration
                    ),
                    timeout=45 * (len(user_keys) + 1),
                )

                if updated_count != len(user_keys):
                    if updated_count and set_xui_keys_expiry(
                        user_id, [key["key_id"] for key in user_keys], target_expiry_ms,
                    ):
                        flash(
                            "Единый срок сохранён. Недоступные серверы применят его после восстановления.",
                            "warning",
                        )
                        return redirect(url_for("users_page"))
                    flash(
                        f"Срок установлен не для всех ключей: {updated_count} из {len(user_keys)}. "
                        "Проверьте сроки в разделе «Ключи» и повторите установку срока.",
                        "warning" if updated_count else "danger",
                    )
                    return redirect(url_for("users_page"))

                flash(
                    f"Пользователю установлен срок {custom_days} дн. от текущего момента "
                    f"({updated_count} ключей).",
                    "success",
                )
                return redirect(url_for("users_page"))

            if not plan_id:
                flash("Выберите тариф или укажите количество бонусных дней.", "danger")
                return redirect(url_for("users_page"))

            plan = get_plan_by_id(int(plan_id))
            if not plan:
                flash("Ошибка: Тариф не найден.", "danger")
                return redirect(url_for("users_page"))
            if plan.get("service_type", "xui") == "xui" and plan.get("host_name") != "ALL":
                flash(
                    "VPN можно выдать только как единую глобальную подписку.",
                    "warning",
                )
                return redirect(url_for("users_page"))

            month_qty = plan["months"]
            days_to_add = month_qty * 30
            target_expiry_dt = time_utils.get_msk_now() + timedelta(days=days_to_add)
            target_expiry_ms = time_utils.get_timestamp_ms(target_expiry_dt)

            user_keys = get_user_keys(user_id)
            key_number = None  # Will be fetched only if a NEW key is actually needed

            def _find_existing_manual_issue_key(host_name: str) -> dict | None:
                paid_match = None
                trial_match = None
                for key in user_keys:
                    if key.get("service_type", "xui") != "xui":
                        continue
                    if key.get("host_name") != host_name:
                        continue
                    if int(key.get("plan_id", 0) or 0) > 0:
                        paid_match = key
                        break
                    if trial_match is None:
                        trial_match = key
                return paid_match or trial_match

            issued_count = 0

            if plan.get("service_type") == "mtg":
                host_name = plan["host_name"]
                existing_key_db = next(
                    (
                        key
                        for key in user_keys
                        if key.get("service_type") == "mtg"
                        and key.get("host_name") == host_name
                    ),
                    None,
                )
                if existing_key_db:
                    try:
                        node_id = int(existing_key_db.get("xui_client_uuid") or 0)
                    except (TypeError, ValueError):
                        node_id = 0
                    if node_id <= 0:
                        flash(
                            "У существующего Telegram Proxy некорректный ID узла.",
                            "danger",
                        )
                        return redirect(url_for("users_page"))
                    expiry_ms = _run_async(
                        mtg_api.renew_proxy_for_user(
                            host_name,
                            existing_key_db["key_email"],
                            node_id,
                            days_to_add,
                        )
                    )
                    if expiry_ms:
                        updated = update_key_info(
                            existing_key_db["key_id"],
                            time_utils.from_timestamp_ms(expiry_ms),
                        )
                        updated = updated and update_key_plan_id(
                            existing_key_db["key_id"], int(plan["plan_id"])
                        )
                        issued_count = 1 if updated else 0
                else:
                    key_number = get_next_key_number(user_id)
                    email = f"user{user_id}key{key_number}mtg"
                    result = _run_async(
                        mtg_api.create_proxy_for_user(host_name, email, days_to_add)
                    )
                    if result:
                        new_key_id = add_new_key(
                            user_id=user_id,
                            host_name=host_name,
                            xui_client_uuid=str(result["node_id"]),
                            key_email=email,
                            expiry_timestamp_ms=result["expiry_timestamp_ms"],
                            connection_string=result["connection_string"],
                            plan_id=plan["plan_id"],
                            service_type="mtg",
                        )
                        issued_count = 1 if new_key_id else 0

                if not issued_count:
                    flash("Не удалось выдать или продлить Telegram Proxy.", "danger")
                    return redirect(url_for("users_page"))
                msg = "Telegram Proxy успешно выдан или продлён!"

            elif plan["host_name"] == "ALL":
                # Global Plan
                hosts = get_all_hosts(only_enabled=True)
                current_expiries = [
                    time_utils.parse_iso_to_msk(key.get("expiry_date"))
                    for key in user_keys
                    if key.get("service_type", "xui") == "xui"
                ]
                current_expiries = [value for value in current_expiries if value]
                global_base_dt = max([time_utils.get_msk_now(), *current_expiries])
                global_target_expiry_ms = time_utils.get_timestamp_ms(
                    global_base_dt + timedelta(days=days_to_add)
                )

                # We need a key number for any NEW keys we might create
                # To be consistent with existing logic, we fetch it once
                key_number = get_next_key_number(user_id)

                async def issue_host(h):
                    nonlocal issued_count
                    try:
                        existing_key_db = _find_existing_manual_issue_key(
                            h["host_name"]
                        )

                        if existing_key_db:
                            # A manual plan grant is additive: paid time already on the
                            # account must never be shortened or replaced.
                            result = await asyncio.wait_for(
                                xui_api.create_or_update_key_on_host_absolute_expiry(
                                    host_name=h["host_name"],
                                    email=existing_key_db["key_email"],
                                    target_expiry_ms=global_target_expiry_ms,
                                    telegram_id=str(user_id),
                                    preserve_longer_expiry=False,
                                ),
                                timeout=45,
                            )
                            if result and int(result["expiry_timestamp_ms"]) == global_target_expiry_ms:
                                expiry_dt = time_utils.from_timestamp_ms(
                                    result["expiry_timestamp_ms"]
                                )
                                updated = await asyncio.to_thread(
                                    update_key_info,
                                    existing_key_db["key_id"],
                                    expiry_dt,
                                    result["connection_string"],
                                )
                                updated = updated and await asyncio.to_thread(
                                    update_key_plan_id,
                                    existing_key_db["key_id"], int(plan["plan_id"])
                                )
                                if not updated:
                                    logger.error(
                                        "Manual global issue updated host %s but DB update failed for key_id=%s.",
                                        h["host_name"],
                                        existing_key_db["key_id"],
                                    )
                                    return
                                issued_count += 1
                        else:
                            # Create new key
                            email = f"user{user_id}-global-{h['host_name'].replace(' ', '').lower()}"
                            result = await asyncio.wait_for(
                                xui_api.create_or_update_key_on_host_absolute_expiry(
                                    host_name=h["host_name"],
                                    email=email,
                                    target_expiry_ms=global_target_expiry_ms,
                                    telegram_id=str(user_id),
                                    preserve_longer_expiry=False,
                                ),
                                timeout=45,
                            )
                            if result and int(result["expiry_timestamp_ms"]) == global_target_expiry_ms:
                                new_key_id = await asyncio.to_thread(
                                    add_new_key,
                                    user_id=user_id,
                                    host_name=h["host_name"],
                                    xui_client_uuid=result["client_uuid"],
                                    key_email=email,
                                    expiry_timestamp_ms=result["expiry_timestamp_ms"],
                                    connection_string=result["connection_string"],
                                    plan_id=plan["plan_id"],
                                )
                                if new_key_id is None:
                                    logger.error(
                                        "Manual global issue created host %s but DB persistence failed.",
                                        h["host_name"],
                                    )
                                    return
                                issued_count += 1
                    except Exception as e_h:
                        logger.error(
                            f"Failed to issue manual key on host {h['host_name']}: {e_h}"
                        )

                _run_async(
                    run_panel_jobs(hosts, lambda h: h["host_name"], issue_host),
                    timeout=45 * (len(hosts) + 1),
                )

                if issued_count == 0:
                    flash(
                        "Не удалось создать/обновить ни один ключ на серверах XUI.",
                        "danger",
                    )
                    return redirect(url_for("users_page"))
                if issued_count != len(hosts):
                    deferred_saved = set_xui_keys_expiry(
                        user_id,
                        [
                            key["key_id"] for key in user_keys
                            if key.get("service_type", "xui") == "xui"
                            and key.get("host_name") in {host["host_name"] for host in hosts}
                        ],
                        global_target_expiry_ms,
                    )
                    logger.error(
                        "Manual global issue incomplete for user %s: %s/%s hosts.",
                        user_id,
                        issued_count,
                        len(hosts),
                    )
                    flash(
                        f"Подписка выдана не полностью: {issued_count} из {len(hosts)} серверов. "
                        "Статистика не начислена. "
                        + (
                            "Единый срок сохранён для фоновой синхронизации."
                            if deferred_saved else
                            "Проверьте сроки в разделе «Ключи» перед повторной выдачей."
                        ),
                        "warning",
                    )
                    return redirect(url_for("users_page"))

                msg = f"Глобальная подписка успешно выдана! ({issued_count} ключей обработано)"

            else:
                # Single host
                try:
                    host_name = plan["host_name"]

                    existing_key_db = _find_existing_manual_issue_key(host_name)

                    if existing_key_db:
                        # Preserve the existing remainder and add the tariff duration.
                        result = _run_async(
                            xui_api.create_or_update_key_on_host_seconds(
                                host_name=host_name,
                                email=existing_key_db["key_email"],
                                seconds_to_add=days_to_add * 86400,
                                telegram_id=str(user_id),
                            )
                        )
                        if result:
                            expiry_dt = time_utils.from_timestamp_ms(
                                result["expiry_timestamp_ms"]
                            )
                            updated = update_key_info(
                                existing_key_db["key_id"],
                                expiry_dt,
                                result["connection_string"],
                            )
                            updated = updated and update_key_plan_id(
                                existing_key_db["key_id"], int(plan["plan_id"])
                            )
                            if not updated:
                                logger.error(
                                    "Manual issue updated host %s but DB update failed for key_id=%s.",
                                    host_name,
                                    existing_key_db["key_id"],
                                )
                                result = None
                            if not result:
                                issued_count = 0
                            else:
                                issued_count += 1
                    else:
                        # Create new
                        key_number = get_next_key_number(user_id)
                        email = f"user{user_id}-key{key_number}-{host_name.replace(' ', '').lower()}"

                        result = _run_async(
                            xui_api.create_or_update_key_on_host_absolute_expiry(
                                host_name=host_name,
                                email=email,
                                target_expiry_ms=target_expiry_ms,
                                telegram_id=str(user_id),
                                preserve_longer_expiry=False,
                            )
                        )

                        if result:
                            new_key_id = add_new_key(
                                user_id=user_id,
                                host_name=host_name,
                                xui_client_uuid=result["client_uuid"],
                                key_email=email,
                                expiry_timestamp_ms=result["expiry_timestamp_ms"],
                                connection_string=result["connection_string"],
                                plan_id=plan["plan_id"],
                            )
                            if new_key_id is not None:
                                issued_count += 1

                    if issued_count > 0:
                        msg = f"Подписка на сервер {host_name} успешно выдана!"
                    else:
                        flash(
                            "Не удалось создать/обновить ключ на сервере XUI.", "danger"
                        )
                        return redirect(url_for("users_page"))

                except Exception as e_s:
                    logger.error(f"Failed to issue manual key: {e_s}")
                    flash(f"Ошибка при выдаче: {e_s}", "danger")
                    return redirect(url_for("users_page"))

            # Update user stats
            update_user_stats(user_id, 0, month_qty)

            verdict_text = (
                f"Администратор выдал вам подписку: <b>{escape(plan['plan_name'])}</b>"
                f"\nСрок: {month_qty} мес."
            )
            _notify_subscription_change(
                user_id, f"🎁 <b>Вам выдана подписка!</b>\n\n{verdict_text}"
            )

            flash(msg, "success")

        except Exception as e:
            logger.error(f"Error issuing key manually: {e}", exc_info=True)
            flash(f"Ошибка при выдаче подписки: {e}", "danger")

        return redirect(url_for("users_page"))

    @flask_app.route("/users/delete/<int:user_id>", methods=["POST"])
    @login_required
    def delete_user_route(user_id):
        result = _revoke_user_keys(user_id)
        if result["failed"]:
            logger.warning(
                "User %s deletion cancelled because some remote keys remain: %s",
                user_id,
                ", ".join(result["failed"]),
            )
            flash(
                f"Удаление пользователя {user_id} остановлено: удалось удалить {result['revoked']} из {result['total']} ключей. "
                "Пользователь сохранён в БД, а локально удалены только уже удалённые на сервере ключи.",
                "warning",
            )
            return redirect(url_for("users_page"))

        deleted = delete_user_everywhere(user_id)
        if not deleted:
            flash(
                f"Ключи пользователя {user_id} удалены на панелях, но удаление из локальной базы завершилось ошибкой. Проверьте логи.",
                "danger",
            )
            return redirect(url_for("users_page"))

        flash(
            f"Пользователь {user_id} и все его данные были удалены. Ключей отозвано: {result['revoked']}.",
            "success",
        )

        return redirect(url_for("users_page"))

    @flask_app.route("/add-host", methods=["POST"])
    @login_required
    def add_host_route():
        host_name = request.form["host_name"].strip()
        host_url = request.form["host_url"].strip()
        host_username = request.form["host_username"].strip()
        host_pass = request.form["host_pass"]
        api_token = request.form.get("api_token", "").strip()
        url_ok, url_error = _validate_panel_url(host_url)
        if not url_ok:
            flash(f"Хост '{host_name}' не добавлен: {url_error}.", "warning")
            return redirect(url_for("settings_page"))

        try:
            inbound = int(request.form["host_inbound_id"].strip())
        except ValueError:
            flash("ID входящего подключения должен быть целым числом.", "warning")
            return redirect(url_for("settings_page"))

        preflight_ok, preflight_message = xui_api.validate_host_write_access(
            host_url=host_url,
            username=host_username,
            password=host_pass,
            inbound_id=inbound,
            api_token=api_token,
        )
        if not preflight_ok:
            flash(
                f"Хост '{host_name}' не добавлен: {preflight_message}.",
                "danger",
            )
            return redirect(url_for("settings_page"))

        success = create_host(
            name=host_name,
            url=host_url,
            user=host_username,
            passwd=host_pass,
            inbound=inbound,
            api_token=api_token,
        )

        if not success:
            flash(
                f"Не удалось добавить хост '{host_name}': хост с таким именем или идентичными параметрами уже существует.",
                "warning",
            )
            return redirect(url_for("settings_page"))

        # Auto-provision keys for all global subscription users immediately
        _run_auto_provision_for_global_users(host_name)

        flash(
            f"Хост '{host_name}' успешно добавлен. Автопровижининг глобальных ключей запущен.",
            "success",
        )
        return redirect(url_for("settings_page"))

    @flask_app.route("/edit-host/<host_name>", methods=["GET"])
    @login_required
    def edit_host_page(host_name):
        target_host = get_host(host_name)
        if not target_host:
            flash(f"Хост '{host_name}' не найден.", "warning")
            return redirect(url_for("settings_page"))

        common_data = get_common_template_data()
        return render_template(
            "settings.html",
            edit_host=target_host,
            **_load_settings_page_context(),
            **common_data,
        )

    @flask_app.route("/settings/backup", methods=["POST"])
    @login_required
    def backup_route():
        include_env = request.form.get("include_env") == "true"
        try:
            zip_path, temp_dir = _create_backup_zip(include_env=include_env)
        except Exception as e:
            logger.error(f"Failed to create backup: {e}", exc_info=True)
            flash("Не удалось создать бэкап. Проверьте логи.", "danger")
            return redirect(url_for("settings_page"))

        @after_this_request
        def cleanup(response):
            try:
                shutil.rmtree(temp_dir, ignore_errors=True)
            except Exception as cleanup_error:
                logger.debug(
                    f"Backup temp cleanup failed for '{temp_dir}': {cleanup_error}"
                )
            return response

        return send_file(
            zip_path,
            mimetype="application/zip",
            as_attachment=True,
            download_name=zip_path.name,
        )

    @flask_app.route("/settings/import", methods=["POST"])
    @login_required
    def import_route():
        if not request.files.get("backup_file"):
            flash("Файл бэкапа не выбран.", "warning")
            return redirect(url_for("settings_page"))

        backup_file = request.files["backup_file"]
        apply_env = request.form.get("apply_env") == "true"

        try:
            restore_result = _restore_from_backup(backup_file, apply_env=apply_env)
            flash(
                "Бэкап проверен и подготовлен. Приложение перезапускается; "
                "база будет заменена до запуска ботов и планировщика.",
                "success",
            )

            @after_this_request
            def restart_after_restore(response):
                if restore_result.get("restart_required"):
                    schedule_process_restart()
                return response
        except ValueError as e:
            flash(str(e), "warning")
        except Exception as e:
            logger.error(f"Failed to restore from backup: {e}", exc_info=True)
            flash("Ошибка при импорте бэкапа. Проверьте логи.", "danger")

        return redirect(url_for("settings_page"))

    @flask_app.route("/update-host", methods=["POST"])
    @login_required
    def update_host_route():
        old_host_name = request.form.get("old_host_name", "").strip()
        new_host_name = request.form.get("host_name", "").strip()
        host_url = request.form.get("host_url", "").strip()
        host_username = request.form.get("host_username", "").strip()
        host_pass = request.form.get("host_pass", "")
        api_token = request.form.get("api_token", "").strip()
        inbound_raw = request.form.get("host_inbound_id", "").strip()

        if (
            not old_host_name
            or not new_host_name
            or not host_url
            or not host_username
            or not inbound_raw
        ):
            flash("Не все обязательные поля хоста заполнены.", "warning")
            return redirect(
                url_for("edit_host_page", host_name=old_host_name or new_host_name)
            )
        url_ok, url_error = _validate_panel_url(host_url)
        if not url_ok:
            flash(f"Хост '{new_host_name}' не обновлен: {url_error}.", "warning")
            return redirect(url_for("edit_host_page", host_name=old_host_name))

        try:
            inbound = int(inbound_raw)
        except ValueError:
            flash("ID входящего подключения должен быть целым числом.", "warning")
            return redirect(url_for("edit_host_page", host_name=old_host_name))

        current_host = get_host(old_host_name)
        if not can_change_host_endpoint(old_host_name, host_url, inbound):
            flash(
                "Изменить адрес или inbound существующей локации с действующими "
                "ключами нельзя. Добавьте новую локацию и проверьте выдачу ключей "
                "перед отключением старой.",
                "warning",
            )
            return redirect(url_for("edit_host_page", host_name=old_host_name))
        preflight_password = host_pass or (
            current_host.get("host_pass") if current_host else ""
        )
        api_token_to_store = api_token or (
            current_host.get("api_token") if current_host else ""
        )
        preflight_ok, preflight_message = xui_api.validate_host_write_access(
            host_url=host_url,
            username=host_username,
            password=preflight_password,
            inbound_id=inbound,
            api_token=api_token_to_store,
        )
        if not preflight_ok:
            flash(
                f"Хост '{new_host_name}' не обновлен: {preflight_message}.",
                "danger",
            )
            return redirect(url_for("edit_host_page", host_name=old_host_name))

        success = update_host(
            old_name=old_host_name,
            new_name=new_host_name,
            url=host_url,
            user=host_username,
            passwd=host_pass,
            inbound=inbound,
            api_token=api_token_to_store,
        )

        if not success:
            flash(
                "Не удалось обновить хост. Проверьте имя хоста, URL и логи приложения.",
                "danger",
            )
            return redirect(url_for("edit_host_page", host_name=old_host_name))

        # Auto-provision keys for all global subscription users if host name changed or enabled
        _run_auto_provision_for_global_users(new_host_name)

        flash(
            f"Хост '{old_host_name}' успешно обновлен. Автопровижининг глобальных ключей запущен.",
            "success",
        )
        return redirect(url_for("settings_page"))

    @flask_app.route("/toggle-host/<host_name>", methods=["POST"])
    @login_required
    def toggle_host_route(host_name):
        host = get_host(host_name)
        if host:
            new_status = not bool(host["is_enabled"])
            toggle_host_status(host_name, new_status)

            # If enabling host, auto-provision keys for users missing this host
            if new_status:
                _run_auto_provision_for_global_users(host_name)
            flash(
                f"Хост '{host_name}' {'включен' if new_status else 'отключен'}.",
                "success",
            )
        else:
            flash(f"Хост '{host_name}' не найден.", "warning")
        return redirect(url_for("settings_page"))

    @flask_app.route("/delete-host/<host_name>", methods=["POST"])
    @login_required
    def delete_host_route(host_name):
        if not delete_host(host_name):
            flash(
                "Не удалось удалить локацию. Проверьте, что у её действующих "
                "ключей есть рабочая замена с сохранённым сроком доступа.",
                "danger",
            )
            return redirect(url_for("settings_page"))
        flash(
            f"Хост '{host_name}', его тарифы, ключи и связанные локальные записи удалены. "
            "Доступность 3x-ui панели при удалении не проверялась.",
            "success",
        )
        return redirect(url_for("settings_page"))

    @flask_app.route("/add-plan", methods=["POST"])
    @login_required
    def add_plan_route():
        service_type = request.form.get("service_type", "xui")
        host_name = request.form.get("host_name", "").strip()
        plan_name = request.form.get("plan_name", "").strip()
        try:
            months = int(request.form.get("months", ""))
            price_decimal = Decimal(request.form.get("price", ""))
        except (InvalidOperation, ValueError, TypeError):
            flash("Срок и цена тарифа должны быть числами.", "danger")
            return redirect(url_for("settings_page"))
        if (
            service_type not in {"xui", "mtg"}
            or not host_name
            or not plan_name
            or not 1 <= months <= 120
            or not price_decimal.is_finite()
            or price_decimal <= 0
            or price_decimal > Decimal("1000000")
        ):
            flash("Проверьте тип услуги, название, срок и цену тарифа.", "danger")
            return redirect(url_for("settings_page"))
        if service_type == "xui" and host_name != "ALL":
            flash(
                "VPN продается только как единая подписка. Добавляйте XUI-тарифы в блоке глобальных тарифов.",
                "warning",
            )
            return redirect(url_for("settings_page"))

        create_plan(
            host_name=host_name,
            plan_name=plan_name,
            months=months,
            price=float(price_decimal),
            service_type=service_type,
        )
        flash(f"Новый тариф для хоста '{host_name}' добавлен.", "success")
        return redirect(url_for("settings_page"))

    @flask_app.route("/delete-plan/<int:plan_id>", methods=["POST"])
    @login_required
    def delete_plan_route(plan_id):
        delete_plan(plan_id)
        flash("Тариф успешно удален.", "success")
        return redirect(url_for("settings_page"))

    @flask_app.route("/promo-codes/toggle-feature", methods=["POST"])
    @login_required
    def toggle_promo_codes_feature_route():
        enabled = request.form.get("enable_promo_codes") == "true"
        update_setting("enable_promo_codes", "true" if enabled else "false")
        flash(
            "Промокоды включены." if enabled else "Промокоды отключены.",
            "success",
        )
        return redirect(url_for("settings_page") + "#promo-codes")

    def _promo_expires_at_from_form() -> str | None:
        raw_date = (request.form.get("expires_on") or "").strip()
        if not raw_date:
            return None
        expiry_date = datetime.strptime(raw_date, "%Y-%m-%d")
        expiry_dt = time_utils.MSK_TZ.localize(
            expiry_date.replace(hour=23, minute=59, second=59)
        )
        return expiry_dt.isoformat()

    @flask_app.route("/promo-codes/add", methods=["POST"])
    @login_required
    def add_promo_code_route():
        try:
            duration_days = int(request.form.get("duration_days", "0"))
            max_uses = int(request.form.get("max_uses", "0"))
            expires_at = _promo_expires_at_from_form()
        except ValueError:
            flash(
                "Дни подписки, лимит применений и дата действия должны быть корректными.",
                "warning",
            )
            return redirect(url_for("settings_page") + "#promo-codes")

        success, message = create_promo_code(
            code=request.form.get("code", ""),
            duration_days=duration_days,
            max_uses=max_uses,
            expires_at=expires_at,
        )
        flash(message, "success" if success else "warning")
        return redirect(url_for("settings_page") + "#promo-codes")

    @flask_app.route("/promo-codes/update/<int:promo_id>", methods=["POST"])
    @login_required
    def update_promo_code_route(promo_id):
        try:
            duration_days = int(request.form.get("duration_days", "0"))
            max_uses = int(request.form.get("max_uses", "0"))
            expires_at = _promo_expires_at_from_form()
        except ValueError:
            flash(
                "Дни подписки, лимит применений и дата действия должны быть корректными.",
                "warning",
            )
            return redirect(url_for("settings_page") + "#promo-codes")

        success, message = update_promo_code(
            promo_id=promo_id,
            code=request.form.get("code", ""),
            duration_days=duration_days,
            max_uses=max_uses,
            expires_at=expires_at,
            is_active=request.form.get("is_active") == "true",
        )
        flash(message, "success" if success else "warning")
        return redirect(url_for("settings_page") + "#promo-codes")

    @flask_app.route("/promo-codes/toggle/<int:promo_id>", methods=["POST"])
    @login_required
    def toggle_promo_code_route(promo_id):
        is_active = request.form.get("is_active") == "true"
        if set_promo_code_active(promo_id, is_active):
            flash("Промокод включён." if is_active else "Промокод отключён.", "success")
        else:
            flash("Не удалось изменить статус промокода.", "danger")
        return redirect(url_for("settings_page") + "#promo-codes")

    @flask_app.route("/promo-codes/delete/<int:promo_id>", methods=["POST"])
    @login_required
    def delete_promo_code_route(promo_id):
        if delete_promo_code(promo_id):
            flash("Промокод удалён.", "success")
        else:
            flash("Не удалось удалить промокод.", "danger")
        return redirect(url_for("settings_page") + "#promo-codes")

    # ── MTG Proxy host routes ─────────────────────────────────────────────────

    @flask_app.route("/add-mtg-host", methods=["POST"])
    @login_required
    def add_mtg_host_route():
        host_name = request.form["host_name"]
        host_url = request.form["host_url"]
        url_ok, url_error = _validate_panel_url(host_url)
        if not url_ok:
            flash(f"MTG-хост '{host_name}' не добавлен: {url_error}.", "warning")
            return redirect(url_for("settings_page"))
        success = create_mtg_host(
            name=host_name,
            url=host_url,
            user=request.form["host_username"],
            passwd=request.form["host_pass"],
        )
        if not success:
            flash(
                f"Не удалось добавить MTG-хост '{host_name}': хост с таким именем уже существует.",
                "warning",
            )
        else:
            flash(f"MTG-хост '{host_name}' успешно добавлен.", "success")
        return redirect(url_for("settings_page"))

    @flask_app.route("/edit-mtg-host/<host_name>", methods=["GET"])
    @login_required
    def edit_mtg_host_page(host_name):
        edit_mtg_host = get_mtg_host(host_name)
        if not edit_mtg_host:
            flash(f"MTG-хост '{host_name}' не найден.", "warning")
            return redirect(url_for("settings_page"))
        common_data = get_common_template_data()
        return render_template(
            "settings.html",
            edit_mtg_host=edit_mtg_host,
            **_load_settings_page_context(),
            **common_data,
        )

    @flask_app.route("/update-mtg-host", methods=["POST"])
    @login_required
    def update_mtg_host_route():
        old_host_name = request.form["old_host_name"]
        new_host_name = request.form["host_name"]
        host_url = request.form["host_url"]
        url_ok, url_error = _validate_panel_url(host_url)
        if not url_ok:
            flash(f"MTG-хост '{new_host_name}' не обновлён: {url_error}.", "warning")
            return redirect(url_for("settings_page"))
        success = update_mtg_host(
            old_name=old_host_name,
            new_name=new_host_name,
            url=host_url,
            user=request.form["host_username"],
            passwd=request.form.get("host_pass", ""),
        )
        if success:
            flash(f"MTG-хост '{old_host_name}' успешно обновлён.", "success")
        else:
            flash(
                "Не удалось обновить MTG-хост. Проверьте имя, уникальность и логи приложения.",
                "danger",
            )
        return redirect(url_for("settings_page"))

    @flask_app.route("/toggle-mtg-host/<host_name>", methods=["POST"])
    @login_required
    def toggle_mtg_host_route(host_name):
        host = get_mtg_host(host_name)
        if host:
            new_status = not bool(host["is_enabled"])
            toggle_mtg_host_status(host_name, new_status)
            flash(
                f"MTG-хост '{host_name}' {'включён' if new_status else 'отключён'}.",
                "success",
            )
        else:
            flash(f"MTG-хост '{host_name}' не найден.", "warning")
        return redirect(url_for("settings_page"))

    @flask_app.route("/delete-mtg-host/<host_name>", methods=["POST"])
    @login_required
    def delete_mtg_host_route(host_name):
        if not delete_mtg_host(host_name):
            flash(
                "MTG-хост не удалось удалить из локальной базы. Проверьте логи.",
                "danger",
            )
            return redirect(url_for("settings_page"))
        flash(
            f"MTG-хост '{host_name}', его тарифы, ключи и связанные локальные записи удалены. "
            "Доступность MTG панели при удалении не проверялась.",
            "success",
        )
        return redirect(url_for("settings_page"))

    # ── Payment method rules ──────────────────────────────────────────────────

    @flask_app.route("/payment-rules/set", methods=["POST"])
    @login_required
    def set_payment_rule_route():
        context_key = request.form.get("context_key", "").strip()
        method = request.form.get("method", "").strip()
        is_enabled = request.form.get("is_enabled", "0") == "1"
        if context_key and method in ALL_PAYMENT_METHODS:
            set_payment_rule(context_key, method, is_enabled)
            logger.info(f"Payment rule set: {context_key} / {method} = {is_enabled}")
        else:
            logger.warning(
                f"Payment rule set IGNORED: context={context_key!r} method={method!r}"
            )
        return redirect(request.referrer or url_for("settings_page"))

    @flask_app.route("/payment-rules/reset", methods=["POST"])
    @login_required
    def reset_payment_rules_route():
        context_key = request.form.get("context_key", "").strip()
        if context_key:
            delete_payment_rules_for_context(context_key)
            flash(
                f"Правила оплаты для «{context_key}» сброшены до глобальных.", "success"
            )
        return redirect(request.referrer or url_for("settings_page"))

    # ─────────────────────────────────────────────────────────────────────────

    @flask_app.route("/yookassa-webhook", methods=["POST"])
    def yookassa_webhook_handler():
        reserved_payment_id: str | None = None
        reserved_attempt_id: str | None = None
        try:
            shop_id = get_setting("yookassa_shop_id")
            secret_key = get_setting("yookassa_secret_key")

            if not shop_id or not secret_key:
                logger.error(
                    "YooKassa Webhook: Shop ID or Secret Key not configured. Rejecting request."
                )
                return "Forbidden", 403

            event_json = request.get_json(silent=True)
            if not isinstance(event_json, dict):
                logger.warning("YooKassa Webhook: Invalid JSON payload.")
                return "Bad Request", 400
            if event_json.get("event") == "payment.succeeded":
                obj = event_json.get("object", {})
                payment_id = obj.get("id")
                if not payment_id:
                    logger.warning(
                        "YooKassa webhook: Missing payment id in succeeded event."
                    )
                    return "Bad Request", 400

                if _is_webhook_processed("yookassa", payment_id):
                    return "OK", 200

                # Do not spend an external API call/thread on arbitrary public
                # webhook input.  Only locally created pending payments are
                # eligible for provider verification and fulfillment.
                local_status = _get_transaction_status(str(payment_id))
                if local_status in {"paid", "processing"}:
                    return "OK", 200
                if local_status != "pending":
                    logger.warning(
                        "YooKassa webhook rejected unknown local payment id."
                    )
                    return "OK", 200

                Configuration.account_id = shop_id
                Configuration.secret_key = secret_key

                try:
                    payment = Payment.find_one(payment_id)
                    if not payment or getattr(payment, "status", None) != "succeeded":
                        logger.warning(
                            f"YooKassa webhook: Payment {payment_id} is not succeeded according to API."
                        )
                        return "OK", 200
                except Exception as e:
                    logger.error(
                        "YooKassa webhook: API verification failed for payment %s (%s)", payment_id, type(e).__name__
                    )
                    return "Error", 500

                api_amount = get_verified_payment_details(payment, str(payment_id))
                if api_amount is None:
                    logger.error("YooKassa webhook: invalid provider receipt for %s", payment_id)
                    return "Service Unavailable", 503
                provider_metadata = dict(getattr(payment, "metadata", None) or {})
                reserved_metadata = reserve_pending_transaction(
                    str(payment_id),
                    metadata=provider_metadata,
                    preserve_fulfillment_state=True,
                    verified_yookassa_amount=api_amount,
                )
                if reserved_metadata is not None:
                    # Reservation validated and normalized the persisted amount.
                    api_amount = float(api_amount)
                api_currency = "RUB"
                if reserved_metadata is None:
                    if _get_transaction_status(payment_id) == "paid":
                        _set_webhook_processed("yookassa", payment_id)
                        logger.info(
                            "YooKassa webhook: payment %s is already paid locally; marked webhook as processed.",
                            payment_id,
                        )
                        return "OK", 200
                    logger.warning(
                        "YooKassa webhook: payment %s is missing, already reserved, or no longer pending.",
                        payment_id,
                    )
                    return "Service Unavailable", 503
                reserved_payment_id = payment_id
                reserved_attempt_id = reserved_metadata.get("processing_attempt_id")
                metadata = reserved_metadata

                bot = _bot_controller.get_bot_instance()
                payment_processor = handlers.process_successful_payment

                if bot is None or payment_processor is None:
                    finalized = finalize_reserved_transaction(
                        payment_id,
                        success=False,
                        metadata=metadata,
                        payment_method="YooKassa",
                        amount_currency=(
                            float(api_amount) if api_amount is not None else None
                        ),
                        currency_name=api_currency,
                    )
                    reserved_payment_id = None
                    if not finalized:
                        logger.error(
                            "YooKassa webhook: failed to release reserved transaction %s while the bot or payment processor is unavailable.",
                            payment_id,
                        )
                    else:
                        logger.warning(
                            "YooKassa webhook: bot or payment processor is unavailable; payment %s returned to the retry queue.",
                            payment_id,
                        )
                    return "Service Unavailable", 503

                if metadata and bot is not None and payment_processor is not None:
                    loop = current_app.config.get("EVENT_LOOP")
                    if loop and loop.is_running():
                        processed_ok = _run_async(
                            payment_processor(bot, metadata), timeout=180
                        )
                        finalized = finalize_reserved_transaction(
                            payment_id,
                            success=bool(processed_ok),
                            metadata=metadata,
                            payment_method="YooKassa",
                            amount_currency=(
                                float(api_amount) if api_amount is not None else None
                            ),
                            currency_name=api_currency,
                        )
                        reserved_payment_id = None
                        if not finalized:
                            logger.error(
                                "YooKassa webhook: failed to finalize reserved transaction %s after processing=%s",
                                payment_id,
                                processed_ok,
                            )
                            return "Service Unavailable", 503
                        if processed_ok:
                            _set_webhook_processed("yookassa", payment_id)
                        else:
                            logger.warning(
                                f"YooKassa webhook: Payment {payment_id} was not fulfilled successfully. "
                                "Leaving webhook unmarked for retry."
                            )
                            return "Service Unavailable", 503
                    else:
                        if reserved_payment_id:
                            finalize_reserved_transaction(
                                reserved_payment_id,
                                success=False,
                                metadata=metadata,
                                payment_method="YooKassa",
                                amount_currency=(
                                    float(api_amount)
                                    if api_amount is not None
                                    else None
                                ),
                                currency_name=api_currency,
                            )
                            reserved_payment_id = None
                        logger.error(
                            "YooKassa webhook: Event loop is not available! Will retry."
                        )
                        return "Service Unavailable", 503
            return "OK", 200
        except Exception as e:
            if reserved_payment_id:
                finalize_reserved_transaction(
                    reserved_payment_id,
                    success=False,
                    payment_method="YooKassa",
                    expected_attempt_id=reserved_attempt_id,
                )
            logger.error(f"Error in yookassa webhook handler: {e}", exc_info=True)
            return "Error", 500

    def _cryptobot_webhook_handler_impl():
        reserved_payment_id: str | None = None
        reserved_attempt_id: str | None = None
        try:
            if not _is_valid_cryptobot_signature():
                logger.warning(
                    "CryptoBot Webhook: missing or invalid HMAC signature."
                )
                return "Forbidden", 403

            request_data = request.get_json(silent=True)
            if not isinstance(request_data, dict):
                logger.warning("CryptoBot Webhook: Invalid JSON payload.")
                return "Bad Request", 400

            if request_data and request_data.get("update_type") == "invoice_paid":
                payload_data = request_data.get("payload", {})
                if not isinstance(payload_data, dict):
                    logger.warning("CryptoBot Webhook: Payload is not an object.")
                    return "Bad Request", 400

                invoice_status = payload_data.get("status")
                if invoice_status and invoice_status != "paid":
                    logger.warning(
                        f"CryptoBot Webhook: invoice_paid update but status={invoice_status}. Ignoring."
                    )
                    return "OK", 200

                external_invoice_id = payload_data.get("invoice_id")
                if external_invoice_id and _is_webhook_processed(
                    "cryptobot", str(external_invoice_id)
                ):
                    return "OK", 200

                payload_string = payload_data.get("payload")

                if not payload_string:
                    logger.warning(
                        "CryptoBot Webhook: Received paid invoice but payload was empty."
                    )
                    return "OK", 200

                payment_id = None
                try:
                    payload_obj = json.loads(payload_string)
                    if isinstance(payload_obj, dict):
                        payment_id = str(payload_obj.get("tx_id") or "").strip()
                except json.JSONDecodeError:
                    payment_id = None

                external_id_fallback = None
                if not external_invoice_id:
                    external_id_fallback = hashlib.sha256(
                        payload_string.encode("utf-8")
                    ).hexdigest()
                    if _is_webhook_processed("cryptobot", external_id_fallback):
                        return "OK", 200

                metadata = None
                payload_price = None
                cb_amount = payload_data.get("amount")
                currency_name = payload_data.get("asset") or payload_data.get(
                    "currency"
                )
                currency_type = payload_data.get("currency_type")
                fiat_name = payload_data.get("fiat")
                normalized_currency = str(currency_name or fiat_name or "").upper()
                if normalized_currency != "RUB" or (
                    currency_type and str(currency_type).lower() != "fiat"
                ):
                    logger.error(
                        "CryptoBot webhook: Unexpected currency fields: currency=%s fiat=%s currency_type=%s",
                        currency_name,
                        fiat_name,
                        currency_type,
                    )
                    return "Bad Request", 400

                # Validate before passing provider values to SQLite. A signed
                # notification still needs a usable, finite positive amount.
                try:
                    if isinstance(cb_amount, bool):
                        raise ValueError("Boolean payment amount")
                    paid_amount = Decimal(str(cb_amount))
                    if not paid_amount.is_finite() or paid_amount <= 0:
                        raise ValueError("Non-positive or non-finite payment amount")
                    cb_amount = float(paid_amount)
                    if not math.isfinite(cb_amount) or cb_amount <= 0:
                        raise ValueError("Payment amount cannot be stored safely")
                except (InvalidOperation, ValueError, TypeError, OverflowError):
                    logger.error("CryptoBot webhook: Invalid paid amount.")
                    return "Bad Request", 400
                currency_name = "RUB"

                if payment_id:
                    invoice_identity = external_invoice_id or external_id_fallback
                    binding = get_cryptobot_binding_state(payment_id, invoice_identity, paid_amount)
                    if binding in {"awaiting_binding", "unavailable", "missing"}:
                        return "Service Unavailable", 503
                    if binding != "match":
                        logger.warning("CryptoBot invoice ownership mismatch; transaction unchanged")
                        return "Bad Request", 400
                    metadata = _reserve_pending_transaction_for_cryptobot(
                        payment_id, str(invoice_identity), paid_amount,
                    )
                    if metadata is None:
                        local_status = _get_transaction_status(payment_id)
                        if local_status == "paid":
                            if external_invoice_id:
                                _set_webhook_processed(
                                    "cryptobot", str(external_invoice_id)
                                )
                            elif external_id_fallback:
                                _set_webhook_processed(
                                    "cryptobot", external_id_fallback
                                )
                            logger.info(
                                "CryptoBot webhook: transaction %s is already paid locally; marked webhook as processed.",
                                payment_id,
                            )
                            return "OK", 200
                        if local_status == "processing":
                            logger.info(
                                "CryptoBot webhook: transaction %s is already being processed locally.",
                                payment_id,
                            )
                            return "OK", 200
                        logger.warning(
                            "CryptoBot webhook: paid invoice %s has no reservable local pending transaction (status=%s). Requesting retry.",
                            payment_id,
                            local_status,
                        )
                        return "Service Unavailable", 503
                    reserved_payment_id = payment_id
                    reserved_attempt_id = metadata.get("processing_attempt_id")
                    payload_price = metadata.get("price")
                    metadata["payment_method"] = "CryptoBot"
                    metadata["provider_payment_id"] = payment_id
                    # The reservation already claimed the canonical provider ID.
                    # Do not replace it with raw webhook formatting.
                    assert metadata.get("cryptobot_invoice_id")
                else:
                    logger.error(
                        "CryptoBot webhook: paid invoice payload has no known pending transaction id."
                    )
                    return "Bad Request", 400

                # Keep the established one-ruble tolerance, but never treat a
                # missing or malformed invoice price as successful validation.
                try:
                    if isinstance(payload_price, bool):
                        raise ValueError("Boolean invoice price")
                    expected_price = Decimal(str(payload_price))
                    price_matches = (
                        expected_price.is_finite()
                        and expected_price > 0
                        and math.isfinite(float(expected_price))
                        and abs(paid_amount - expected_price) <= Decimal("1")
                    )
                except (InvalidOperation, ValueError, TypeError, OverflowError):
                    price_matches = False
                if not price_matches:
                    finalize_reserved_transaction(
                        reserved_payment_id,
                        success=False,
                        metadata=metadata,
                    )
                    reserved_payment_id = None
                    logger.error(
                        "CryptoBot webhook: Paid amount does not match a valid invoice price."
                    )
                    return "Bad Request", 400

                metadata["payment_confirmation_verified"] = True
                if not update_reserved_transaction_metadata(payment_id, metadata):
                    # The unpersisted in-memory proof must not be written by a
                    # cleanup path or used to start fulfillment.
                    finalize_reserved_transaction(
                        reserved_payment_id,
                        success=False,
                        payment_method="CryptoBot",
                        expected_attempt_id=reserved_attempt_id,
                    )
                    reserved_payment_id = None
                    logger.error(
                        "CryptoBot webhook: Could not persist payment confirmation."
                    )
                    return "Service Unavailable", 503

                bot = _bot_controller.get_bot_instance()
                loop = current_app.config.get("EVENT_LOOP")
                payment_processor = handlers.process_successful_payment

                if bot and loop and loop.is_running():
                    processed_ok = _run_async(
                        payment_processor(bot, metadata), timeout=180
                    )
                    if reserved_payment_id:
                        finalized = finalize_reserved_transaction(
                            reserved_payment_id,
                            success=bool(processed_ok),
                            metadata=metadata,
                            payment_method="CryptoBot",
                            amount_currency=cb_amount,
                            currency_name=currency_name,
                        )
                        reserved_payment_id = None
                        if not finalized:
                            logger.error(
                                "CryptoBot webhook: failed to finalize reserved transaction %s after processing=%s",
                                payment_id,
                                processed_ok,
                            )
                            return "Service Unavailable", 503
                    if processed_ok:
                        if external_invoice_id:
                            _set_webhook_processed(
                                "cryptobot", str(external_invoice_id)
                            )
                        elif external_id_fallback:
                            _set_webhook_processed("cryptobot", external_id_fallback)
                    else:
                        logger.warning(
                            "CryptoBot webhook: payment was not fulfilled successfully. "
                            "Leaving webhook unmarked for retry."
                        )
                        return "Service Unavailable", 503
                else:
                    if reserved_payment_id:
                        finalize_reserved_transaction(
                            reserved_payment_id,
                            success=False,
                            metadata=metadata,
                            payment_method="CryptoBot",
                            amount_currency=cb_amount,
                            currency_name=currency_name,
                        )
                        reserved_payment_id = None
                    logger.error(
                        "cryptobot Webhook: Could not process payment because bot or event loop is not running. Will retry."
                    )
                    return "Service Unavailable", 503

            return "OK", 200

        except Exception as e:
            if reserved_payment_id:
                finalize_reserved_transaction(
                    reserved_payment_id,
                    success=False,
                    payment_method="CryptoBot",
                    expected_attempt_id=reserved_attempt_id,
                )
            logger.error(f"Error in cryptobot webhook handler: {e}", exc_info=True)
            return "Error", 500

    @flask_app.route("/cryptobot-webhook", methods=["POST"])
    def cryptobot_webhook_handler():
        if get_setting("cryptobot_token"):
            return _cryptobot_webhook_handler_impl()
        return "Forbidden", 403

    @flask_app.route("/cryptobot-webhook/<token>", methods=["POST"])
    def cryptobot_webhook_handler_with_token(token: str):
        configured_secret = get_setting("cryptobot_webhook_secret")
        if configured_secret and compare_digest(str(token), str(configured_secret)):
            logger.warning(
                "CryptoBot Webhook: path route is deprecated; HMAC signature is required."
            )
            return _cryptobot_webhook_handler_impl()
        return "Forbidden", 403

    @flask_app.route("/settings/toggle_global_plans", methods=["POST"])
    @login_required
    def toggle_global_plans_route():
        current_status = get_setting("enable_global_plans")
        # Default to 'true' if not set, so toggling makes it 'false'
        # Actually default is usually empty/none, so treat None as 'true' or 'false'?
        # Let's say default is enabled.
        if not current_status:
            current_status = "true"

        new_status = "false" if current_status == "true" else "true"
        update_setting("enable_global_plans", new_status)
        flash(
            f"Global plans {'enabled' if new_status == 'true' else 'disabled'}.",
            "success",
        )
        return redirect(url_for("settings_page"))

    return flask_app
