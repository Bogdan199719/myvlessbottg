import sqlite3
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from shop_bot.utils import time_utils
import logging
from pathlib import Path
import json
import math
import os
import uuid
import threading
from decimal import Decimal, DecimalException

logger = logging.getLogger(__name__)

# Use environment variable for DB path or default to the current working directory
# In Docker, os.getcwd() will be /app/project
DEFAULT_DB_PATH = Path(os.getcwd()) / "users.db"
DB_FILE = Path(os.getenv("DB_PATH", DEFAULT_DB_PATH))
_PAYMENT_PROCESS_INSTANCE_ID = uuid.uuid4().hex
_pending_payment_owners: dict[int, str | None] = {}
_pending_payment_owners_lock = threading.RLock()


def _now_iso() -> str:
    return time_utils.get_msk_now().isoformat()


def _local_datetime_text(value: str | datetime | None) -> str | None:
    """Return a stable MSK wall-clock timestamp for SQLite string comparisons."""
    if not value:
        return None
    if isinstance(value, datetime):
        return time_utils.to_msk(value).replace(tzinfo=None).isoformat(
            sep=" ", timespec="seconds"
        )
    raw = str(value).strip().replace("T", " ")
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw[:19]
    return time_utils.to_msk(parsed).replace(tzinfo=None).isoformat(
        sep=" ", timespec="seconds"
    )


def host_slug(host_name: str) -> str:
    """Generate the compact host slug used in key_email values (e.g. 'my server' → 'myserver')."""
    return (host_name or "").replace(" ", "").lower()


# Keep the private alias so existing internal callers don't break.
_host_slug = host_slug


DEFAULT_BOT_SETTINGS = {
    "panel_login": os.getenv("PANEL_LOGIN", "admin"),
    "panel_password": os.getenv("PANEL_PASSWORD"),
    "flask_secret_key": os.getenv("FLASK_SECRET_KEY"),
    "admin_ip_allowlist": os.getenv("ADMIN_IP_ALLOWLIST", ""),
    "show_about_menu_item": "true",
    "about_text": None,
    "terms_url": None,
    "privacy_url": None,
    "support_user": None,
    "support_text": None,
    "channel_url": None,
    "force_subscription": "true",
    "receipt_email": "example@example.com",
    "email_prompt_enabled": "false",
    "telegram_bot_token": os.getenv("TELEGRAM_BOT_TOKEN"),
    "support_bot_token": os.getenv("SUPPORT_BOT_TOKEN"),
    "telegram_bot_username": os.getenv("TELEGRAM_BOT_USERNAME"),
    "trial_enabled": "true",
    "trial_duration_days": "3",
    "trial_duration_value": "24",
    "trial_duration_unit": "hours",
    "trial_host_name": None,
    "enable_referrals": "true",
    "referral_percentage": "10",
    "referral_discount": "5",
    "minimum_withdrawal": "100",
    "support_group_id": None,
    "admin_telegram_id": os.getenv("ADMIN_TELEGRAM_ID"),
    "enable_admin_payment_notifications": "true",
    "enable_admin_trial_notifications": "true",
    "yookassa_shop_id": os.getenv("YOOKASSA_SHOP_ID"),
    "yookassa_secret_key": os.getenv("YOOKASSA_SECRET_KEY"),
    "yookassa_enabled": os.getenv("YOOKASSA_ENABLED", "false"),
    "sbp_enabled": "false",
    "stars_enabled": "false",
    "stars_rub_per_star": "0",
    "cryptobot_enabled": os.getenv("CRYPTOBOT_ENABLED", "false"),
    "cryptobot_token": os.getenv("CRYPTOBOT_TOKEN"),
    "cryptobot_webhook_secret": os.getenv("CRYPTOBOT_WEBHOOK_SECRET"),
    "domain": os.getenv("DOMAIN"),
    "subscription_name": "AresVPN",
    "subscription_update_interval_hours": "6",
    "subscription_announce": (
        "Если не работает VPN, нажмите на 🔄, чтобы обновить подписку, или смените страну из списка ниже."
    ),
    "auto_selector_enabled": "false",
    "auto_selector_max_cpu_percent": "90",
    "auto_selector_max_memory_percent": "90",
    "auto_selector_health_max_age_seconds": "900",
    "ip_limit_enabled": "true",
    "ip_limit_max_ips": "10",
    "ip_limit_warning_grace_hours": "24",
    "ip_limit_activity_window_minutes": "10",
    "p2p_enabled": "false",
    "p2p_card_number": None,
    "enable_global_plans": "true",
    "subscription_live_sync": "false",
    "subscription_live_stats": "false",
    "subscription_allow_fallback_host_fetch": "false",
    "subscription_auto_provision": "false",
    "happ_routing_enabled": "false",
    "happ_routing_rules": "",
    "provision_timeout_seconds": "45",
    "panel_sync_enabled": "false",
    "xtls_sync_enabled": "false",
    "enable_promo_codes": "true",
    "profit_bogdan_share_percent": "40",
    "profit_vlad_share_percent": "60",
    "profit_vlad_tax_percent": "9",
    "profit_server_cost_rub": "0",
}


def initialize_db():
    try:
        # Ensure directory exists
        DB_FILE.parent.mkdir(parents=True, exist_ok=True)

        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    telegram_id INTEGER PRIMARY KEY, username TEXT, total_spent REAL DEFAULT 0,
                    total_months INTEGER DEFAULT 0, trial_used BOOLEAN DEFAULT 0,
                    agreed_to_terms BOOLEAN DEFAULT 0,
                    registration_date TIMESTAMP,
                    is_banned BOOLEAN DEFAULT 0,
                    referred_by INTEGER,
                    referral_balance REAL DEFAULT 0,
                    referral_balance_all REAL DEFAULT 0,
                    subscription_token TEXT UNIQUE,
                    receipt_email TEXT
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS vpn_keys_missing (
                    key_email TEXT PRIMARY KEY,
                    host_name TEXT,
                    first_seen TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS vpn_keys (
                    key_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    host_name TEXT NOT NULL,
                    xui_client_uuid TEXT NOT NULL,
                    key_email TEXT NOT NULL UNIQUE,
                    expiry_date TIMESTAMP,
                    created_date TIMESTAMP,
                    connection_string TEXT
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS transactions (
                    username TEXT,
                    transaction_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    payment_id TEXT UNIQUE NOT NULL,
                    user_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    amount_rub REAL NOT NULL,
                    amount_currency REAL,
                    currency_name TEXT,
                    payment_method TEXT,
                    metadata TEXT,
                    created_date TIMESTAMP,
                    paid_date TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS processed_webhooks (
                    provider TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    created_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (provider, external_id)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS bot_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS support_threads (
                    user_id INTEGER PRIMARY KEY,
                    thread_id INTEGER NOT NULL
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS support_tickets (
                    ticket_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL UNIQUE,
                    username TEXT,
                    status TEXT NOT NULL DEFAULT 'open',
                    current_thread_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    closed_at TEXT,
                    reopen_count INTEGER NOT NULL DEFAULT 0,
                    last_message_at TEXT,
                    last_user_message_at TEXT,
                    last_admin_message_at TEXT,
                    last_delivery_error TEXT
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS support_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    direction TEXT NOT NULL,
                    sender_telegram_id INTEGER,
                    sender_name TEXT,
                    message_type TEXT NOT NULL DEFAULT 'text',
                    text TEXT,
                    created_at TEXT NOT NULL,
                    source_chat_id INTEGER,
                    source_message_id INTEGER,
                    source_thread_id INTEGER,
                    delivery_status TEXT NOT NULL DEFAULT 'pending',
                    delivery_error TEXT
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS xui_hosts(
                    host_name TEXT NOT NULL,
                    host_url TEXT NOT NULL,
                    host_username TEXT NOT NULL,
                    host_pass TEXT NOT NULL,
                    api_token TEXT,
                    host_inbound_id INTEGER NOT NULL
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS xui_host_health (
                    host_name TEXT PRIMARY KEY,
                    is_available INTEGER NOT NULL DEFAULT 0,
                    xray_running INTEGER NOT NULL DEFAULT 0,
                    cpu_percent REAL,
                    memory_percent REAL,
                    network_up_bps INTEGER,
                    network_down_bps INTEGER,
                    active_connections INTEGER,
                    tcp_count INTEGER,
                    latency_ms REAL,
                    checked_at TEXT NOT NULL,
                    failure_reason TEXT,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS xui_ip_limit_events (
                    key_id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    host_name TEXT NOT NULL,
                    key_email TEXT NOT NULL,
                    observed_ip_count INTEGER NOT NULL DEFAULT 0,
                    limit_count INTEGER NOT NULL,
                    state TEXT NOT NULL DEFAULT 'warning',
                    first_exceeded_at TEXT NOT NULL,
                    last_exceeded_at TEXT NOT NULL,
                    last_checked_at TEXT NOT NULL,
                    warned_at TEXT,
                    enforced_at TEXT,
                    resolved_at TEXT,
                    notification_error TEXT
                )
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_xui_ip_limit_events_state "
                "ON xui_ip_limit_events(state, last_exceeded_at DESC)"
            )
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS xui_ip_limit_user_events (
                    user_id INTEGER PRIMARY KEY,
                    observed_ip_count INTEGER NOT NULL DEFAULT 0,
                    limit_count INTEGER NOT NULL,
                    state TEXT NOT NULL DEFAULT 'candidate',
                    consecutive_exceeded INTEGER NOT NULL DEFAULT 0,
                    first_exceeded_at TEXT NOT NULL,
                    last_exceeded_at TEXT NOT NULL,
                    last_checked_at TEXT NOT NULL,
                    warned_at TEXT,
                    enforced_at TEXT,
                    resolved_at TEXT,
                    notification_error TEXT
                )
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_xui_ip_limit_user_events_state "
                "ON xui_ip_limit_user_events(state, last_exceeded_at DESC)"
            )
            # Preserve decisions already enforced by the legacy per-key monitor.
            # Warnings are intentionally not migrated because the new detector
            # requires a complete, fresh, subscription-wide snapshot.
            cursor.execute("""
                INSERT INTO xui_ip_limit_user_events (
                    user_id, observed_ip_count, limit_count, state,
                    consecutive_exceeded, first_exceeded_at,
                    last_exceeded_at, last_checked_at, warned_at,
                    enforced_at, resolved_at, notification_error
                )
                SELECT
                    user_id,
                    MAX(observed_ip_count),
                    MAX(limit_count),
                    'enforced',
                    0,
                    MIN(first_exceeded_at),
                    MAX(last_exceeded_at),
                    MAX(last_checked_at),
                    MIN(warned_at),
                    MAX(enforced_at),
                    NULL,
                    MAX(notification_error)
                FROM xui_ip_limit_events
                WHERE state='enforced'
                GROUP BY user_id
                ON CONFLICT(user_id) DO NOTHING
            """)
            # ``run_migration`` opens its own SQLite connection below.
            # Release the write transaction created by the legacy-state import.
            conn.commit()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS mtg_hosts (
                    host_name TEXT NOT NULL PRIMARY KEY,
                    host_url TEXT NOT NULL,
                    username TEXT NOT NULL,
                    password TEXT NOT NULL,
                    is_enabled INTEGER NOT NULL DEFAULT 1
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS plans (
                    plan_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    host_name TEXT NOT NULL,
                    plan_name TEXT NOT NULL,
                    months INTEGER NOT NULL,
                    price REAL NOT NULL
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS payment_method_rules (
                    context_key TEXT NOT NULL,
                    method TEXT NOT NULL,
                    is_enabled INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (context_key, method)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS p2p_requests (
                    request_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    plan_id INTEGER,
                    months INTEGER,
                    price REAL,
                    action TEXT,
                    key_id INTEGER,
                    host_name TEXT,
                    customer_email TEXT,
                    service_type TEXT,
                    plan_name TEXT,
                    referral_discount_applied INTEGER NOT NULL DEFAULT 0,
                    submitted INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS referral_withdrawals (
                    request_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    amount_kopecks INTEGER NOT NULL CHECK (amount_kopecks >= 10000),
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'approved', 'declined')),
                    created_at TEXT NOT NULL,
                    decided_at TEXT
                )
            """)
            cursor.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_referral_withdrawals_pending_user
                ON referral_withdrawals(user_id) WHERE status = 'pending'
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS promo_codes (
                    promo_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    duration_days INTEGER NOT NULL,
                    max_uses INTEGER NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    expires_at TEXT,
                    created_at TEXT NOT NULL
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS promo_code_redemptions (
                    redemption_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    promo_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    redeemed_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'reserved',
                    fulfillment_target_expiry_ms INTEGER,
                    UNIQUE (promo_id, user_id)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS profit_distributions (
                    distribution_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    period_start TEXT,
                    period_end TEXT NOT NULL,
                    revenue_rub REAL NOT NULL,
                    bogdan_share_percent REAL NOT NULL,
                    vlad_share_percent REAL NOT NULL,
                    vlad_tax_percent REAL NOT NULL,
                    server_cost_rub REAL NOT NULL DEFAULT 0,
                    bogdan_profit_rub REAL NOT NULL,
                    vlad_gross_rub REAL NOT NULL,
                    vlad_tax_rub REAL NOT NULL,
                    vlad_net_rub REAL NOT NULL,
                    note TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            run_migration()
            for key, value in DEFAULT_BOT_SETTINGS.items():
                cursor.execute(
                    "INSERT OR IGNORE INTO bot_settings (key, value) VALUES (?, ?)",
                    (key, value),
                )
            conn.commit()
            logging.info(f"Database initialized successfully at {DB_FILE}")

        # Clear any stale pending payment flags on startup
        clear_all_pending_payments()
    except sqlite3.Error as e:
        logging.error(f"Database error on initialization: {e}")
        raise


def run_migration():
    if not DB_FILE.exists():
        logging.error(
            "Users.db database file was not found. There is nothing to migrate."
        )
        return

    logging.info(f"Starting the migration of the database: {DB_FILE}")

    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()

            logging.info("The migration of the table 'users' ...")

            cursor.execute("PRAGMA table_info(users)")
            columns = [row[1] for row in cursor.fetchall()]

            if "referred_by" not in columns:
                cursor.execute("ALTER TABLE users ADD COLUMN referred_by INTEGER")
                logging.info(" -> The column 'referred_by' is successfully added.")
            else:
                logging.info(" -> The column 'referred_by' already exists.")

            if "referral_balance" not in columns:
                cursor.execute(
                    "ALTER TABLE users ADD COLUMN referral_balance REAL DEFAULT 0"
                )
                logging.info(" -> The column 'referral_balance' is successfully added.")
            else:
                logging.info(" -> The column 'referral_balance' already exists.")

            if "referral_balance_all" not in columns:
                cursor.execute(
                    "ALTER TABLE users ADD COLUMN referral_balance_all REAL DEFAULT 0"
                )
                logging.info(
                    " -> The column 'referral_balance_all' is successfully added."
                )
            else:
                logging.info(" -> The column 'referral_balance_all' already exists.")

            if "subscription_token" not in columns:
                cursor.execute("ALTER TABLE users ADD COLUMN subscription_token TEXT")
                logging.info(
                    " -> The column 'subscription_token' is successfully added."
                )

                # Generate tokens for existing users
                cursor.execute(
                    "SELECT telegram_id FROM users WHERE subscription_token IS NULL"
                )
                users_without_token = cursor.fetchall()
                for (uid,) in users_without_token:
                    new_token = str(uuid.uuid4())
                    cursor.execute(
                        "UPDATE users SET subscription_token = ? WHERE telegram_id = ?",
                        (new_token, uid),
                    )

                # Create unique index after populating
                cursor.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_subscription_token ON users (subscription_token)"
                )
                logging.info(
                    f" -> Generated subscription tokens for {len(users_without_token)} existing users and created unique index."
                )
            else:
                logging.info(" -> The column 'subscription_token' already exists.")
                # Backfill missing tokens if any users have NULL/empty values
                cursor.execute(
                    "SELECT telegram_id FROM users WHERE subscription_token IS NULL OR subscription_token = ''"
                )
                users_without_token = cursor.fetchall()
                for (uid,) in users_without_token:
                    new_token = str(uuid.uuid4())
                    cursor.execute(
                        "UPDATE users SET subscription_token = ? WHERE telegram_id = ?",
                        (new_token, uid),
                    )
                if users_without_token:
                    logging.info(
                        f" -> Backfilled subscription tokens for {len(users_without_token)} users."
                    )
                cursor.execute(
                    """
                    SELECT subscription_token, GROUP_CONCAT(telegram_id) AS user_ids
                    FROM users
                    WHERE subscription_token IS NOT NULL AND subscription_token != ''
                    GROUP BY subscription_token
                    HAVING COUNT(*) > 1
                    """
                )
                duplicate_token_groups = cursor.fetchall()
                duplicate_tokens_fixed = 0
                for _token, user_ids_raw in duplicate_token_groups:
                    user_ids = [
                        int(uid)
                        for uid in str(user_ids_raw or "").split(",")
                        if str(uid).strip()
                    ]
                    for uid in user_ids[1:]:
                        cursor.execute(
                            "UPDATE users SET subscription_token = ? WHERE telegram_id = ?",
                            (str(uuid.uuid4()), uid),
                        )
                        duplicate_tokens_fixed += 1
                if duplicate_tokens_fixed:
                    logging.warning(
                        " -> Replaced %s duplicate subscription_token value(s) before creating unique index.",
                        duplicate_tokens_fixed,
                    )
                # Ensure unique index exists after missing/duplicate tokens are fixed.
                cursor.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_subscription_token ON users (subscription_token)"
                )

            # Check for is_enabled column in xui_hosts
            cursor.execute("PRAGMA table_info(xui_hosts)")
            host_columns = [row[1] for row in cursor.fetchall()]
            if "is_enabled" not in host_columns:
                cursor.execute(
                    "ALTER TABLE xui_hosts ADD COLUMN is_enabled BOOLEAN DEFAULT 1"
                )
                logging.info(
                    " -> The column 'is_enabled' is successfully added to xui_hosts."
                )
            else:
                logging.info(" -> The column 'is_enabled' already exists in xui_hosts.")

            if "api_token" not in host_columns:
                cursor.execute("ALTER TABLE xui_hosts ADD COLUMN api_token TEXT")
                logging.info(
                    " -> The column 'api_token' is successfully added to xui_hosts."
                )
            else:
                logging.info(" -> The column 'api_token' already exists in xui_hosts.")

            cursor.execute("PRAGMA table_info(vpn_keys)")
            vpn_keys_columns = [row[1] for row in cursor.fetchall()]
            if "connection_string" not in vpn_keys_columns:
                cursor.execute("ALTER TABLE vpn_keys ADD COLUMN connection_string TEXT")
                logging.info(
                    " -> The column 'connection_string' is successfully added to vpn_keys."
                )
            else:
                logging.info(
                    " -> The column 'connection_string' already exists in vpn_keys."
                )

            # Migrate new payment method toggle settings
            logging.info("Migration of bot_settings for payment methods...")
            new_payment_settings = {
                "yookassa_enabled": "false",
                "cryptobot_enabled": "false",
            }

            for key, default_value in new_payment_settings.items():
                cursor.execute("SELECT 1 FROM bot_settings WHERE key = ?", (key,))
                if not cursor.fetchone():
                    cursor.execute(
                        "INSERT INTO bot_settings (key, value) VALUES (?, ?)",
                        (key, default_value),
                    )
                    logging.info(
                        f" -> Added setting '{key}' with default value '{default_value}'."
                    )
                else:
                    logging.info(f" -> Setting '{key}' already exists.")

            # Add plan_id column to vpn_keys for trial/paid key distinction
            logging.info("Migration of vpn_keys table to add plan_id...")
            cursor.execute("PRAGMA table_info(vpn_keys)")
            vpn_keys_columns = [row[1] for row in cursor.fetchall()]
            if "plan_id" not in vpn_keys_columns:
                cursor.execute(
                    "ALTER TABLE vpn_keys ADD COLUMN plan_id INTEGER DEFAULT 0"
                )
                logging.info(
                    " -> The column 'plan_id' is successfully added to vpn_keys."
                )
                logging.info(
                    " -> Existing keys will have plan_id=0 (trial). Update manually if needed."
                )
            else:
                logging.info(" -> The column 'plan_id' already exists in vpn_keys.")

            # Add service_type column to vpn_keys (distinguishes 'xui' from 'mtg' keys)
            logging.info("Migration of vpn_keys table to add service_type...")
            cursor.execute("PRAGMA table_info(vpn_keys)")
            vpn_keys_cols = [row[1] for row in cursor.fetchall()]
            if "service_type" not in vpn_keys_cols:
                cursor.execute(
                    "ALTER TABLE vpn_keys ADD COLUMN service_type TEXT NOT NULL DEFAULT 'xui'"
                )
                logging.info(
                    " -> The column 'service_type' is successfully added to vpn_keys."
                )
            else:
                logging.info(
                    " -> The column 'service_type' already exists in vpn_keys."
                )

            # Add service_type column to plans
            logging.info("Migration of plans table to add service_type...")
            cursor.execute("PRAGMA table_info(plans)")
            plans_cols = [row[1] for row in cursor.fetchall()]
            if "service_type" not in plans_cols:
                cursor.execute(
                    "ALTER TABLE plans ADD COLUMN service_type TEXT NOT NULL DEFAULT 'xui'"
                )
                logging.info(
                    " -> The column 'service_type' is successfully added to plans."
                )
            else:
                logging.info(" -> The column 'service_type' already exists in plans.")

            # Add pending_payment flag to prevent race conditions
            logging.info(
                "Migration of users table to add pending_payment protection..."
            )
            cursor.execute("PRAGMA table_info(users)")
            user_columns = [row[1] for row in cursor.fetchall()]
            if "pending_payment" not in user_columns:
                cursor.execute(
                    "ALTER TABLE users ADD COLUMN pending_payment BOOLEAN DEFAULT 0"
                )
                logging.info(
                    " -> The column 'pending_payment' is successfully added for race condition protection."
                )
            else:
                logging.info(
                    " -> The column 'pending_payment' already exists in users."
                )
            if "receipt_email" not in user_columns:
                cursor.execute("ALTER TABLE users ADD COLUMN receipt_email TEXT")
                logging.info(" -> The column 'receipt_email' is successfully added.")
            else:
                logging.info(" -> The column 'receipt_email' already exists in users.")

            try:
                cursor.execute(
                    """
                    SELECT user_id, metadata
                    FROM transactions
                    WHERE metadata IS NOT NULL AND metadata != ''
                    ORDER BY created_date DESC
                    """
                )
                backfilled_users: set[int] = set()
                for user_id, metadata_raw in cursor.fetchall():
                    if user_id in backfilled_users:
                        continue
                    try:
                        metadata = json.loads(metadata_raw)
                    except (TypeError, json.JSONDecodeError):
                        continue
                    email = str(metadata.get("customer_email") or "").strip()
                    if "@" not in email or "." not in email:
                        continue
                    cursor.execute(
                        """
                        UPDATE users
                        SET receipt_email = ?
                        WHERE telegram_id = ?
                          AND (receipt_email IS NULL OR receipt_email = '')
                        """,
                        (email, user_id),
                    )
                    if cursor.rowcount:
                        backfilled_users.add(int(user_id))
                if backfilled_users:
                    logging.info(
                        " -> Backfilled receipt_email for %s users from transactions.",
                        len(backfilled_users),
                    )
            except sqlite3.Error as e:
                logging.error(f"Failed to backfill user receipt emails: {e}")

            # Create indexes for performance
            logging.info("Creating performance indexes...")
            try:
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_vpn_keys_user_id ON vpn_keys(user_id)"
                )
                logging.info(" -> Index on vpn_keys.user_id created.")
            except sqlite3.OperationalError:
                logging.info(" -> Index on vpn_keys.user_id already exists.")

            try:
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_vpn_keys_host_name ON vpn_keys(host_name)"
                )
                logging.info(" -> Index on vpn_keys.host_name created.")
            except sqlite3.OperationalError:
                logging.info(" -> Index on vpn_keys.host_name already exists.")

            try:
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_vpn_keys_expiry ON vpn_keys(expiry_date)"
                )
                logging.info(" -> Index on vpn_keys.expiry_date created.")
            except sqlite3.OperationalError:
                logging.info(" -> Index on vpn_keys.expiry_date already exists.")

            try:
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_transactions_user_id ON transactions(user_id)"
                )
                logging.info(" -> Index on transactions.user_id created.")
            except sqlite3.OperationalError:
                logging.info(" -> Index on transactions.user_id already exists.")

            try:
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_users_banned ON users(is_banned)"
                )
                logging.info(" -> Index on users.is_banned created.")
            except sqlite3.OperationalError:
                logging.info(" -> Index on users.is_banned already exists.")

            # Hard guard: one paid key per user, service and host.
            # Prevents accidental duplicates that inflate "servers count" and break global expiry logic.
            try:
                cursor.execute(
                    "DROP INDEX IF EXISTS idx_vpn_keys_user_host_paid_unique"
                )
                cursor.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_vpn_keys_user_host_paid_unique "
                    "ON vpn_keys(user_id, service_type, host_name) WHERE plan_id > 0"
                )
                logging.info(
                    " -> Partial unique index on paid keys "
                    "(user_id, service_type, host_name) created."
                )
            except sqlite3.OperationalError as e:
                logging.warning(f" -> Could not create paid-keys unique index: {e}")

            logging.info("The table 'users' has been successfully updated.")

            logging.info("The migration of the table 'Transactions' ...")

            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='transactions'"
            )
            table_exists = cursor.fetchone()

            if table_exists:
                cursor.execute("PRAGMA table_info(transactions)")
                trans_columns = [row[1] for row in cursor.fetchall()]

                if (
                    "payment_id" in trans_columns
                    and "status" in trans_columns
                    and "username" in trans_columns
                ):
                    if "paid_date" not in trans_columns:
                        cursor.execute(
                            "ALTER TABLE transactions ADD COLUMN paid_date TIMESTAMP"
                        )
                        cursor.execute(
                            """
                            UPDATE transactions
                            SET paid_date = created_date
                            WHERE status = 'paid'
                              AND paid_date IS NULL
                              AND created_date IS NOT NULL
                            """
                        )
                        logging.info(
                            " -> The column 'paid_date' is successfully added to transactions."
                        )
                    logging.info(
                        "The 'Transactions' table already has a new structure. Migration is not required."
                    )
                else:
                    raise sqlite3.OperationalError(
                        "Unsupported legacy transactions schema; automatic migration "
                        "was stopped to preserve payment history"
                    )
            else:
                logging.info("TRANSACTIONS table was not found. I create a new one ...")
                create_new_transactions_table(cursor)
                logging.info(
                    "The new table 'Transactions' has been successfully created."
                )

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS processed_webhooks (
                    provider TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    created_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (provider, external_id)
                )
            """)

            logging.info("The migration of the table 'sent_notifications' ...")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS sent_notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    key_id INTEGER,
                    notification_type TEXT NOT NULL,
                    hours_mark INTEGER,
                    sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_sent_notifications_unique "
                "ON sent_notifications(user_id, COALESCE(key_id, -1), notification_type, COALESCE(hours_mark, -999999))"
            )
            logging.info(" -> Table 'sent_notifications' is ready.")

            logging.info("The migration of support ticket tables ...")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS support_tickets (
                    ticket_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL UNIQUE,
                    username TEXT,
                    status TEXT NOT NULL DEFAULT 'open',
                    current_thread_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    closed_at TEXT,
                    reopen_count INTEGER NOT NULL DEFAULT 0,
                    last_message_at TEXT,
                    last_user_message_at TEXT,
                    last_admin_message_at TEXT,
                    last_delivery_error TEXT
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS support_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    direction TEXT NOT NULL,
                    sender_telegram_id INTEGER,
                    sender_name TEXT,
                    message_type TEXT NOT NULL DEFAULT 'text',
                    text TEXT,
                    created_at TEXT NOT NULL,
                    source_chat_id INTEGER,
                    source_message_id INTEGER,
                    source_thread_id INTEGER,
                    delivery_status TEXT NOT NULL DEFAULT 'pending',
                    delivery_error TEXT
                )
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_support_tickets_status_updated ON support_tickets(status, updated_at DESC)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_support_tickets_thread ON support_tickets(current_thread_id)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_support_messages_ticket_created ON support_messages(ticket_id, created_at ASC)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_support_messages_user_created ON support_messages(user_id, created_at ASC)"
            )

            logging.info("The migration of promo code tables ...")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS promo_codes (
                    promo_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    duration_days INTEGER NOT NULL,
                    max_uses INTEGER NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    expires_at TEXT,
                    created_at TEXT NOT NULL
                )
            """)
            cursor.execute("PRAGMA table_info(promo_codes)")
            promo_cols = [row[1] for row in cursor.fetchall()]
            if "expires_at" not in promo_cols:
                cursor.execute("ALTER TABLE promo_codes ADD COLUMN expires_at TEXT")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS promo_code_redemptions (
                    redemption_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    promo_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    redeemed_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'reserved',
                    fulfillment_target_expiry_ms INTEGER,
                    UNIQUE (promo_id, user_id)
                )
            """)
            cursor.execute("PRAGMA table_info(promo_code_redemptions)")
            promo_redemption_cols = [row[1] for row in cursor.fetchall()]
            if "fulfillment_target_expiry_ms" not in promo_redemption_cols:
                cursor.execute(
                    "ALTER TABLE promo_code_redemptions "
                    "ADD COLUMN fulfillment_target_expiry_ms INTEGER"
                )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_promo_redemptions_promo_status ON promo_code_redemptions(promo_id, status)"
            )

            cursor.execute("PRAGMA table_info(p2p_requests)")
            p2p_columns = {row[1] for row in cursor.fetchall()}
            for column_name, column_sql in (
                ("service_type", "TEXT"),
                ("plan_name", "TEXT"),
                ("referral_discount_applied", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if column_name not in p2p_columns:
                    cursor.execute(
                        f"ALTER TABLE p2p_requests ADD COLUMN {column_name} {column_sql}"
                    )

            logging.info("The migration of profit distribution tables ...")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS profit_distributions (
                    distribution_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    period_start TEXT,
                    period_end TEXT NOT NULL,
                    revenue_rub REAL NOT NULL,
                    bogdan_share_percent REAL NOT NULL,
                    vlad_share_percent REAL NOT NULL,
                    vlad_tax_percent REAL NOT NULL,
                    server_cost_rub REAL NOT NULL DEFAULT 0,
                    bogdan_profit_rub REAL NOT NULL,
                    vlad_gross_rub REAL NOT NULL,
                    vlad_tax_rub REAL NOT NULL,
                    vlad_net_rub REAL NOT NULL,
                    note TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_profit_distributions_status_end "
                "ON profit_distributions(status, period_end DESC)"
            )
            for key, value in DEFAULT_BOT_SETTINGS.items():
                cursor.execute(
                    "INSERT OR IGNORE INTO bot_settings (key, value) VALUES (?, ?)",
                    (key, value),
                )

            backfill_now = _now_iso()
            cursor.execute("SELECT user_id, thread_id FROM support_threads")
            for user_id, thread_id in cursor.fetchall():
                cursor.execute(
                    "SELECT username FROM users WHERE telegram_id = ?", (user_id,)
                )
                user_row = cursor.fetchone()
                username = user_row[0] if user_row else None
                cursor.execute(
                    """
                    INSERT INTO support_tickets (
                        user_id, username, status, current_thread_id,
                        created_at, updated_at, last_message_at
                    )
                    VALUES (?, ?, 'open', ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = COALESCE(excluded.username, support_tickets.username),
                        current_thread_id = COALESCE(excluded.current_thread_id, support_tickets.current_thread_id),
                        updated_at = excluded.updated_at,
                        last_message_at = COALESCE(support_tickets.last_message_at, excluded.last_message_at)
                    """,
                    (
                        user_id,
                        username,
                        thread_id,
                        backfill_now,
                        backfill_now,
                        backfill_now,
                    ),
                )

            # Never guess which duplicate host configuration is authoritative.
            cursor.execute(
                "SELECT host_name FROM xui_hosts GROUP BY host_name HAVING COUNT(*) > 1 LIMIT 1"
            )
            if cursor.fetchone():
                raise sqlite3.IntegrityError(
                    "Duplicate xui_hosts names require an explicit manual merge"
                )
            cursor.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_xui_hosts_name ON xui_hosts(host_name)"
            )
            logging.info(" -> UNIQUE index on xui_hosts.host_name is ready.")

            conn.commit()

        logging.info("--- The database is successfully completed! ---")

    except sqlite3.Error as e:
        logging.error(f"An error occurred during migration: {e}")
        raise


def create_new_transactions_table(cursor: sqlite3.Cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS transactions (
            username TEXT,
            transaction_id INTEGER PRIMARY KEY AUTOINCREMENT,
            payment_id TEXT UNIQUE NOT NULL,
            user_id INTEGER NOT NULL,
            status TEXT NOT NULL,
            amount_rub REAL NOT NULL,
            amount_currency REAL,
            currency_name TEXT,
            payment_method TEXT,
            metadata TEXT,
            created_date TIMESTAMP,
            paid_date TIMESTAMP
        )
    """)


def create_host(
    name: str,
    url: str,
    user: str,
    passwd: str,
    inbound: int,
    api_token: str | None = None,
):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            # Check if host with same name and identical parameters already exists
            cursor.execute(
                """
                SELECT host_name
                FROM xui_hosts
                WHERE host_name=?
                  AND host_url=?
                  AND host_username=?
                  AND host_pass=?
                  AND host_inbound_id=?
                  AND COALESCE(api_token, '')=?
                """,
                (name, url, user, passwd, inbound, api_token or ""),
            )
            if cursor.fetchone():
                logging.warning(
                    f"Host '{name}' with identical parameters already exists."
                )
                return False

            # Also check if host name already exists (even with different params)
            cursor.execute("SELECT host_name FROM xui_hosts WHERE host_name=?", (name,))
            if cursor.fetchone():
                logging.warning(f"Host with name '{name}' already exists.")
                return False

            cursor.execute(
                """
                INSERT INTO xui_hosts (
                    host_name, host_url, host_username, host_pass,
                    api_token, host_inbound_id, is_enabled
                )
                VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (name, url, user, passwd, api_token or None, inbound),
            )
            conn.commit()
            logging.info(f"Host '{name}' added.")
            return True
    except sqlite3.Error as e:
        logging.error(f"Failed to add host: {e}")
        return False


def _host_endpoint_update_allowed(
    conn: sqlite3.Connection, name: str, url: str, inbound: int
) -> bool:
    host = conn.execute(
        "SELECT host_url, host_inbound_id FROM xui_hosts WHERE host_name = ?", (name,)
    ).fetchone()
    if host is None:
        return False
    if str(host[0] or "").rstrip("/") == url.rstrip("/") and host[1] == inbound:
        return True
    active_key = conn.execute(
        """
        SELECT 1 FROM vpn_keys
        WHERE host_name = ? AND COALESCE(service_type, 'xui') = 'xui'
          AND julianday(expiry_date) > julianday('now')
        LIMIT 1
        """,
        (name,),
    ).fetchone()
    return active_key is None


def can_change_host_endpoint(name: str, url: str, inbound: int) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            return _host_endpoint_update_allowed(conn, name, url, inbound)
    except sqlite3.Error:
        logger.exception("Could not check VPN host replacement")
        return False


def update_host(
    old_name: str,
    new_name: str,
    url: str,
    user: str,
    passwd: str,
    inbound: int,
    api_token: str | None = None,
) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not _host_endpoint_update_allowed(conn, old_name, url, inbound):
                logger.warning("VPN host missing or endpoint has active keys: %s", old_name)
                return False
            cursor = conn.cursor()

            if old_name != new_name:
                cursor.execute(
                    "SELECT 1 FROM xui_hosts WHERE host_name = ?", (new_name,)
                )
                if cursor.fetchone():
                    logging.warning(
                        f"Cannot rename host '{old_name}' to '{new_name}': target already exists."
                    )
                    return False

            api_token_value = (api_token or "").strip() or None

            # If password is empty, don't update it
            if passwd:
                cursor.execute(
                    """
                    UPDATE xui_hosts 
                    SET host_name=?, host_url=?, host_username=?, host_pass=?, api_token=?, host_inbound_id=?
                    WHERE host_name=?
                    """,
                    (new_name, url, user, passwd, api_token_value, inbound, old_name),
                )
            else:
                cursor.execute(
                    """
                    UPDATE xui_hosts 
                    SET host_name=?, host_url=?, host_username=?, api_token=?, host_inbound_id=?
                    WHERE host_name=?
                    """,
                    (new_name, url, user, api_token_value, inbound, old_name),
                )

            # Also update related plans and keys if name changed
            if old_name != new_name:
                cursor.execute(
                    "UPDATE plans SET host_name=? WHERE host_name=?",
                    (new_name, old_name),
                )
                cursor.execute(
                    "UPDATE vpn_keys SET host_name=? WHERE host_name=?",
                    (new_name, old_name),
                )
                cursor.execute(
                    "UPDATE vpn_keys_missing SET host_name=? WHERE host_name=?",
                    (new_name, old_name),
                )
                cursor.execute(
                    "UPDATE payment_method_rules SET context_key=? WHERE context_key=?",
                    (f"xui:{new_name}", f"xui:{old_name}"),
                )
                cursor.execute(
                    "UPDATE p2p_requests SET host_name=? WHERE host_name=?",
                    (new_name, old_name),
                )
                cursor.execute(
                    """
                    UPDATE bot_settings
                    SET value = ?
                    WHERE key = 'trial_host_name' AND value = ?
                    """,
                    (new_name, old_name),
                )
                cursor.execute(
                    "UPDATE xui_host_health SET host_name=? WHERE host_name=?",
                    (new_name, old_name),
                )
                cursor.execute(
                    "UPDATE xui_ip_limit_events SET host_name=? WHERE host_name=?",
                    (new_name, old_name),
                )

            conn.commit()
            logging.info(f"Host '{old_name}' updated to '{new_name}'.")
            return True
    except sqlite3.Error as e:
        logging.error(f"Failed to update host '{old_name}': {e}")
        return False


def toggle_host_status(host_name: str, is_enabled: bool):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE xui_hosts SET is_enabled=? WHERE host_name=?",
                (1 if is_enabled else 0, host_name),
            )
            conn.commit()
            logging.info(f"Host '{host_name}' status set to {is_enabled}.")
    except sqlite3.Error as e:
        logging.error(f"Failed to toggle status for host '{host_name}': {e}")


def delete_host(host_name: str) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute("BEGIN IMMEDIATE")
            without_replacement = conn.execute(
                """
                SELECT 1 FROM vpn_keys AS original
                WHERE original.host_name = ?
                  AND COALESCE(original.service_type, 'xui') = 'xui'
                  AND julianday(original.expiry_date) > julianday('now')
                  AND NOT EXISTS (
                    SELECT 1 FROM vpn_keys AS replacement
                    JOIN xui_hosts AS host ON host.host_name = replacement.host_name
                    WHERE replacement.user_id = original.user_id
                      AND replacement.host_name != original.host_name
                      AND COALESCE(replacement.service_type, 'xui') = 'xui'
                      AND julianday(replacement.expiry_date) >= julianday(original.expiry_date)
                      AND NULLIF(TRIM(replacement.connection_string), '') IS NOT NULL
                      AND host.is_enabled = 1
                  )
                LIMIT 1
                """,
                (host_name,),
            ).fetchone()
            if without_replacement:
                return False
            cursor = conn.cursor()
            host_slug = _host_slug(host_name)
            cursor.execute(
                "SELECT plan_id FROM plans WHERE host_name = ? AND service_type = 'xui'",
                (host_name,),
            )
            plan_ids = [row[0] for row in cursor.fetchall()]
            cursor.execute("DELETE FROM xui_hosts WHERE host_name = ?", (host_name,))
            cursor.execute(
                "DELETE FROM xui_host_health WHERE host_name = ?", (host_name,)
            )
            cursor.execute(
                "DELETE FROM xui_ip_limit_events WHERE host_name = ?", (host_name,)
            )
            cursor.execute(
                "DELETE FROM plans WHERE host_name = ? AND service_type = 'xui'",
                (host_name,),
            )
            cursor.execute(
                "DELETE FROM vpn_keys WHERE host_name = ? AND service_type = 'xui'",
                (host_name,),
            )
            cursor.execute(
                "DELETE FROM vpn_keys_missing WHERE host_name = ?", (host_name,)
            )
            if host_slug:
                cursor.execute(
                    "DELETE FROM vpn_keys_missing WHERE key_email LIKE ?",
                    (f"%{host_slug}%",),
                )
            cursor.execute("DELETE FROM p2p_requests WHERE host_name = ?", (host_name,))
            cursor.execute(
                "DELETE FROM payment_method_rules WHERE context_key = ?",
                (f"xui:{host_name}",),
            )
            for plan_id in plan_ids:
                cursor.execute(
                    "DELETE FROM payment_method_rules WHERE context_key = ?",
                    (f"plan:{plan_id}",),
                )
            cursor.execute(
                "UPDATE bot_settings SET value = NULL WHERE key = 'trial_host_name' AND value = ?",
                (host_name,),
            )
            conn.commit()
            logging.info(f"Host '{host_name}' deleted.")
            return True
    except sqlite3.Error as e:
        logging.error(f"Failed to delete host '{host_name}': {e}")
        return False


def get_host(host_name: str) -> dict | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM xui_hosts WHERE host_name = ?", (host_name,))
            result = cursor.fetchone()
            return dict(result) if result else None
    except sqlite3.Error as e:
        logging.error(f"Error getting host '{host_name}': {e}")
        return None


def get_all_hosts(only_enabled: bool = False) -> list[dict]:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            if only_enabled:
                cursor.execute("SELECT * FROM xui_hosts WHERE is_enabled = 1")
            else:
                cursor.execute("SELECT * FROM xui_hosts")
            hosts = cursor.fetchall()
            return [dict(row) for row in hosts]
    except sqlite3.Error as e:
        logging.error(f"Error getting list of all hosts: {e}")
        return []


def get_enabled_xui_host_names() -> set[str]:
    return {
        host["host_name"]
        for host in get_all_hosts(only_enabled=True)
        if host.get("host_name") and host["host_name"] != "ALL"
    }


def update_xui_host_health(host_name: str, metrics: dict) -> bool:
    """Persist one sanitized health snapshot for the automatic selector."""
    if not host_name:
        return False
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO xui_host_health (
                    host_name, is_available, xray_running, cpu_percent,
                    memory_percent, network_up_bps, network_down_bps,
                    active_connections, tcp_count, latency_ms, checked_at,
                    failure_reason, consecutive_failures
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(host_name) DO UPDATE SET
                    is_available = excluded.is_available,
                    xray_running = excluded.xray_running,
                    cpu_percent = excluded.cpu_percent,
                    memory_percent = excluded.memory_percent,
                    network_up_bps = excluded.network_up_bps,
                    network_down_bps = excluded.network_down_bps,
                    active_connections = excluded.active_connections,
                    tcp_count = excluded.tcp_count,
                    latency_ms = excluded.latency_ms,
                    checked_at = excluded.checked_at,
                    failure_reason = excluded.failure_reason,
                    consecutive_failures = excluded.consecutive_failures
                """,
                (
                    host_name,
                    1 if metrics.get("is_available") else 0,
                    1 if metrics.get("xray_running") else 0,
                    metrics.get("cpu_percent"),
                    metrics.get("memory_percent"),
                    metrics.get("network_up_bps"),
                    metrics.get("network_down_bps"),
                    metrics.get("active_connections"),
                    metrics.get("tcp_count"),
                    metrics.get("latency_ms"),
                    metrics.get("checked_at") or _now_iso(),
                    (str(metrics.get("failure_reason") or "").strip()[:300] or None),
                    max(0, int(metrics.get("consecutive_failures") or 0)),
                ),
            )
            conn.commit()
        return True
    except (sqlite3.Error, TypeError, ValueError) as e:
        logging.error("Failed to update health for host '%s': %s", host_name, e)
        return False


def record_xui_host_health_failure(host_name: str, reason: str) -> bool:
    """Record a failed probe while retaining the last numeric snapshot."""
    if not host_name:
        return False
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO xui_host_health (
                    host_name, is_available, xray_running, checked_at,
                    failure_reason, consecutive_failures
                )
                VALUES (?, 0, 0, ?, ?, 1)
                ON CONFLICT(host_name) DO UPDATE SET
                    is_available = 0,
                    xray_running = 0,
                    checked_at = excluded.checked_at,
                    failure_reason = excluded.failure_reason,
                    consecutive_failures = xui_host_health.consecutive_failures + 1
                """,
                (host_name, _now_iso(), str(reason or "probe failed").strip()[:300]),
            )
            conn.commit()
        return True
    except sqlite3.Error as e:
        logging.error("Failed to record health failure for host '%s': %s", host_name, e)
        return False


def get_all_xui_host_health() -> list[dict]:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM xui_host_health ORDER BY host_name"
            ).fetchall()
            return [dict(row) for row in rows]
    except sqlite3.Error as e:
        logging.error("Failed to get XUI host health: %s", e)
        return []


def process_xui_ip_limit_observations(
    observations: list[dict],
    limit_count: int,
    warning_grace_hours: int,
    clean_minutes: int = 60,
) -> dict:
    """Persist IP counts without copying source addresses from 3x-ui."""
    result = {"warnings": [], "enforced": [], "resolved": []}
    if not observations:
        return result

    limit_count = max(1, int(limit_count))
    warning_grace_hours = max(1, int(warning_grace_hours))
    clean_minutes = max(1, int(clean_minutes))
    now = time_utils.get_msk_now()
    now_text = _now_iso()

    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            for observation in observations:
                try:
                    key_id = int(observation["key_id"])
                    user_id = int(observation["user_id"])
                    observed_count = max(0, int(observation.get("ip_count", 0)))
                except (KeyError, TypeError, ValueError):
                    continue

                host_name = str(observation.get("host_name") or "")
                key_email = str(observation.get("key_email") or "")
                cursor.execute(
                    "SELECT * FROM xui_ip_limit_events WHERE key_id = ?",
                    (key_id,),
                )
                existing_row = cursor.fetchone()
                existing = dict(existing_row) if existing_row else None

                if observed_count > limit_count:
                    if not existing or existing.get("state") in {
                        "resolved",
                        "released",
                    }:
                        cursor.execute(
                            """
                            INSERT INTO xui_ip_limit_events (
                                key_id, user_id, host_name, key_email,
                                observed_ip_count, limit_count, state,
                                first_exceeded_at, last_exceeded_at, last_checked_at,
                                warned_at, enforced_at, resolved_at, notification_error
                            ) VALUES (?, ?, ?, ?, ?, ?, 'warning', ?, ?, ?, NULL, NULL, NULL, NULL)
                            ON CONFLICT(key_id) DO UPDATE SET
                                user_id=excluded.user_id,
                                host_name=excluded.host_name,
                                key_email=excluded.key_email,
                                observed_ip_count=excluded.observed_ip_count,
                                limit_count=excluded.limit_count,
                                state='warning',
                                first_exceeded_at=excluded.first_exceeded_at,
                                last_exceeded_at=excluded.last_exceeded_at,
                                last_checked_at=excluded.last_checked_at,
                                warned_at=NULL,
                                enforced_at=NULL,
                                resolved_at=NULL,
                                notification_error=NULL
                            """,
                            (
                                key_id,
                                user_id,
                                host_name,
                                key_email,
                                observed_count,
                                limit_count,
                                now_text,
                                now_text,
                                now_text,
                            ),
                        )
                        result["warnings"].append(
                            {
                                "key_id": key_id,
                                "user_id": user_id,
                                "host_name": host_name,
                                "ip_count": observed_count,
                                "limit_count": limit_count,
                            }
                        )
                        continue

                    cursor.execute(
                        """
                        UPDATE xui_ip_limit_events
                        SET user_id=?, host_name=?, key_email=?,
                            observed_ip_count=?, limit_count=?,
                            last_exceeded_at=?, last_checked_at=?, resolved_at=NULL
                        WHERE key_id=?
                        """,
                        (
                            user_id,
                            host_name,
                            key_email,
                            observed_count,
                            limit_count,
                            now_text,
                            now_text,
                            key_id,
                        ),
                    )
                    warned_at = time_utils.parse_iso_to_msk(existing.get("warned_at"))
                    if (
                        existing.get("state") == "warning"
                        and warned_at
                        and now - warned_at >= timedelta(hours=warning_grace_hours)
                    ):
                        cursor.execute(
                            """
                            UPDATE xui_ip_limit_events
                            SET state='enforced', enforced_at=?
                            WHERE key_id=?
                            """,
                            (now_text, key_id),
                        )
                        result["enforced"].append(
                            {
                                "key_id": key_id,
                                "user_id": user_id,
                                "host_name": host_name,
                                "ip_count": observed_count,
                                "limit_count": limit_count,
                            }
                        )
                    elif existing.get("state") == "warning" and not warned_at:
                        result["warnings"].append(
                            {
                                "key_id": key_id,
                                "user_id": user_id,
                                "host_name": host_name,
                                "ip_count": observed_count,
                                "limit_count": limit_count,
                            }
                        )
                    continue

                if not existing or existing.get("state") in {
                    "resolved",
                    "released",
                }:
                    continue

                cursor.execute(
                    """
                    UPDATE xui_ip_limit_events
                    SET observed_ip_count=?, limit_count=?, last_checked_at=?
                    WHERE key_id=?
                    """,
                    (observed_count, limit_count, now_text, key_id),
                )
                last_exceeded_at = time_utils.parse_iso_to_msk(
                    existing.get("last_exceeded_at")
                )
                if (
                    existing.get("state") == "warning"
                    and last_exceeded_at
                    and now - last_exceeded_at >= timedelta(minutes=clean_minutes)
                ):
                    cursor.execute(
                        """
                        UPDATE xui_ip_limit_events
                        SET state='resolved', resolved_at=?
                        WHERE key_id=?
                        """,
                        (now_text, key_id),
                    )
                    result["resolved"].append(
                        {
                            "key_id": key_id,
                            "user_id": user_id,
                            "host_name": host_name,
                        }
                    )

            conn.commit()
    except (sqlite3.Error, TypeError, ValueError) as e:
        logger.error("Failed to process XUI IP-limit observations: %s", e)

    return result


def mark_xui_ip_limit_warning_result(
    key_id: int, notification_error: str | None = None
) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE xui_ip_limit_events
                SET warned_at=?, notification_error=?
                WHERE key_id=? AND state='warning' AND warned_at IS NULL
                """,
                (
                    _now_iso(),
                    (notification_error or "")[:500] or None,
                    int(key_id),
                ),
            )
            conn.commit()
            return cursor.rowcount == 1
    except (sqlite3.Error, TypeError, ValueError) as e:
        logger.error("Failed to mark XUI IP-limit warning for key %s: %s", key_id, e)
        return False


def get_enforced_xui_ip_limit_key_ids() -> set[int]:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT key_id FROM xui_ip_limit_events WHERE state='enforced'"
            )
            return {int(row[0]) for row in cursor.fetchall()}
    except sqlite3.Error as e:
        logger.error("Failed to load enforced XUI IP-limit keys: %s", e)
        return set()


def enforce_xui_ip_limit_now(key_id: int) -> dict | None:
    """Move one warned key to enforcement immediately by administrator action."""
    try:
        safe_key_id = int(key_id)
    except (TypeError, ValueError):
        return None

    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            row = cursor.execute(
                """
                SELECT key_id, user_id, host_name, key_email
                FROM xui_ip_limit_events
                WHERE key_id=? AND state='warning'
                """,
                (safe_key_id,),
            ).fetchone()
            if not row:
                return None

            cursor.execute(
                """
                UPDATE xui_ip_limit_events
                SET state='enforced', enforced_at=?, resolved_at=NULL
                WHERE key_id=? AND state='warning'
                """,
                (_now_iso(), safe_key_id),
            )
            if cursor.rowcount != 1:
                return None
            conn.commit()
            return dict(row)
    except sqlite3.Error as e:
        logger.error("Failed to enforce XUI IP limit for key %s: %s", key_id, e)
        return None


def release_xui_ip_limits(key_ids: list[int] | None = None) -> list[dict]:
    """Release enforced native limits while keeping an auditable event record.

    ``None`` releases every enforced key. An explicit list limits the operation
    to those key IDs. Released events are terminal, so a later breach starts a
    fresh warning and grace-period cycle.
    """
    normalized_ids: list[int] | None = None
    if key_ids is not None:
        normalized_ids = []
        for key_id in key_ids:
            try:
                normalized_ids.append(int(key_id))
            except (TypeError, ValueError):
                continue
        normalized_ids = sorted(set(normalized_ids))
        if not normalized_ids:
            return []

    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            where_sql = "state='enforced'"
            params: list[int] = []
            if normalized_ids is not None:
                placeholders = ",".join("?" for _ in normalized_ids)
                where_sql += f" AND key_id IN ({placeholders})"
                params.extend(normalized_ids)

            rows = cursor.execute(
                f"""
                SELECT key_id, user_id, host_name, key_email
                FROM xui_ip_limit_events
                WHERE {where_sql}
                ORDER BY key_id
                """,
                params,
            ).fetchall()
            if not rows:
                return []

            released_at = _now_iso()
            released_ids = [int(row["key_id"]) for row in rows]
            placeholders = ",".join("?" for _ in released_ids)
            cursor.execute(
                f"""
                UPDATE xui_ip_limit_events
                SET state='released', resolved_at=?
                WHERE state='enforced' AND key_id IN ({placeholders})
                """,
                [released_at, *released_ids],
            )
            conn.commit()
            return [dict(row) for row in rows]
    except sqlite3.Error as e:
        logger.error("Failed to release XUI IP limits: %s", e)
        return []


def prune_xui_ip_limit_history(retention_days: int = 7) -> int:
    """Delete completed IP-limit events after the audit retention period."""
    try:
        safe_retention_days = max(1, int(retention_days))
    except (TypeError, ValueError):
        safe_retention_days = 7
    cutoff = (
        time_utils.get_msk_now() - timedelta(days=safe_retention_days)
    ).isoformat()

    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                DELETE FROM xui_ip_limit_events
                WHERE state IN ('resolved', 'released')
                  AND resolved_at IS NOT NULL
                  AND resolved_at < ?
                """,
                (cutoff,),
            )
            deleted = max(0, int(cursor.rowcount))
            conn.commit()
            return deleted
    except sqlite3.Error as e:
        logger.error("Failed to prune XUI IP-limit history: %s", e)
        return 0


def process_xui_ip_limit_user_observations(
    observations: list[dict],
    limit_count: int,
    warning_grace_hours: int,
    confirmation_checks: int = 2,
    clean_minutes: int = 60,
    confirmation_gap_minutes: int = 15,
) -> dict:
    """Process one privacy-preserving, subscription-wide IP count per user."""
    result = {"warnings": [], "enforced": [], "resolved": []}
    if not observations:
        return result

    limit_count = max(1, int(limit_count))
    warning_grace_hours = max(1, int(warning_grace_hours))
    confirmation_checks = max(1, int(confirmation_checks))
    clean_minutes = max(1, int(clean_minutes))
    confirmation_gap_minutes = max(1, int(confirmation_gap_minutes))
    now = time_utils.get_msk_now()
    now_text = _now_iso()

    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            for observation in observations:
                try:
                    user_id = int(observation["user_id"])
                    observed_count = max(
                        0,
                        int(observation.get("ip_count", 0)),
                    )
                except (KeyError, TypeError, ValueError):
                    continue

                row = cursor.execute(
                    """
                    SELECT *
                    FROM xui_ip_limit_user_events
                    WHERE user_id=?
                    """,
                    (user_id,),
                ).fetchone()
                existing = dict(row) if row else None
                state = str(existing.get("state") or "") if existing else ""

                if observed_count > limit_count:
                    if not existing or state in {"resolved", "released"}:
                        initial_state = (
                            "warning"
                            if confirmation_checks == 1
                            else "candidate"
                        )
                        cursor.execute(
                            """
                            INSERT INTO xui_ip_limit_user_events (
                                user_id, observed_ip_count, limit_count, state,
                                consecutive_exceeded, first_exceeded_at,
                                last_exceeded_at, last_checked_at, warned_at,
                                enforced_at, resolved_at, notification_error
                            ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, NULL, NULL, NULL, NULL)
                            ON CONFLICT(user_id) DO UPDATE SET
                                observed_ip_count=excluded.observed_ip_count,
                                limit_count=excluded.limit_count,
                                state=excluded.state,
                                consecutive_exceeded=1,
                                first_exceeded_at=excluded.first_exceeded_at,
                                last_exceeded_at=excluded.last_exceeded_at,
                                last_checked_at=excluded.last_checked_at,
                                warned_at=NULL,
                                enforced_at=NULL,
                                resolved_at=NULL,
                                notification_error=NULL
                            """,
                            (
                                user_id,
                                observed_count,
                                limit_count,
                                initial_state,
                                now_text,
                                now_text,
                                now_text,
                            ),
                        )
                        if initial_state == "warning":
                            result["warnings"].append(
                                {
                                    "user_id": user_id,
                                    "ip_count": observed_count,
                                    "limit_count": limit_count,
                                }
                            )
                        continue

                    if state == "candidate":
                        previous_check = time_utils.parse_iso_to_msk(
                            existing.get("last_checked_at")
                        )
                        is_consecutive = bool(
                            previous_check
                            and now - previous_check
                            <= timedelta(minutes=confirmation_gap_minutes)
                        )
                        consecutive = (
                            int(existing.get("consecutive_exceeded") or 0) + 1
                            if is_consecutive
                            else 1
                        )
                        next_state = (
                            "warning"
                            if consecutive >= confirmation_checks
                            else "candidate"
                        )
                        cursor.execute(
                            """
                            UPDATE xui_ip_limit_user_events
                            SET observed_ip_count=?, limit_count=?, state=?,
                                consecutive_exceeded=?, last_exceeded_at=?,
                                last_checked_at=?,
                                first_exceeded_at=CASE
                                    WHEN ? THEN first_exceeded_at
                                    ELSE ?
                                END,
                                resolved_at=NULL
                            WHERE user_id=?
                            """,
                            (
                                observed_count,
                                limit_count,
                                next_state,
                                consecutive,
                                now_text,
                                now_text,
                                1 if is_consecutive else 0,
                                now_text,
                                user_id,
                            ),
                        )
                        if next_state == "warning":
                            result["warnings"].append(
                                {
                                    "user_id": user_id,
                                    "ip_count": observed_count,
                                    "limit_count": limit_count,
                                }
                            )
                        continue

                    cursor.execute(
                        """
                        UPDATE xui_ip_limit_user_events
                        SET observed_ip_count=?, limit_count=?,
                            consecutive_exceeded=consecutive_exceeded + 1,
                            last_exceeded_at=?, last_checked_at=?,
                            resolved_at=NULL
                        WHERE user_id=?
                        """,
                        (
                            observed_count,
                            limit_count,
                            now_text,
                            now_text,
                            user_id,
                        ),
                    )
                    warned_at = time_utils.parse_iso_to_msk(
                        existing.get("warned_at")
                    )
                    if (
                        state == "warning"
                        and warned_at
                        and now - warned_at
                        >= timedelta(hours=warning_grace_hours)
                    ):
                        cursor.execute(
                            """
                            UPDATE xui_ip_limit_user_events
                            SET state='enforced', enforced_at=?
                            WHERE user_id=? AND state='warning'
                            """,
                            (now_text, user_id),
                        )
                        result["enforced"].append(
                            {
                                "user_id": user_id,
                                "ip_count": observed_count,
                                "limit_count": limit_count,
                            }
                        )
                    elif state == "warning" and not warned_at:
                        result["warnings"].append(
                            {
                                "user_id": user_id,
                                "ip_count": observed_count,
                                "limit_count": limit_count,
                            }
                        )
                    continue

                if not existing or state in {"resolved", "released"}:
                    continue
                if state == "candidate":
                    cursor.execute(
                        """
                        DELETE FROM xui_ip_limit_user_events
                        WHERE user_id=? AND state='candidate'
                        """,
                        (user_id,),
                    )
                    continue

                cursor.execute(
                    """
                    UPDATE xui_ip_limit_user_events
                    SET observed_ip_count=?, limit_count=?,
                        consecutive_exceeded=0, last_checked_at=?
                    WHERE user_id=?
                    """,
                    (observed_count, limit_count, now_text, user_id),
                )
                last_exceeded_at = time_utils.parse_iso_to_msk(
                    existing.get("last_exceeded_at")
                )
                if (
                    state == "warning"
                    and last_exceeded_at
                    and now - last_exceeded_at
                    >= timedelta(minutes=clean_minutes)
                ):
                    cursor.execute(
                        """
                        UPDATE xui_ip_limit_user_events
                        SET state='resolved', resolved_at=?
                        WHERE user_id=? AND state='warning'
                        """,
                        (now_text, user_id),
                    )
                    result["resolved"].append({"user_id": user_id})

            conn.commit()
    except (sqlite3.Error, TypeError, ValueError) as e:
        logger.error("Failed to process global XUI IP-limit observations: %s", e)

    return result


def mark_xui_ip_limit_user_warning_result(
    user_id: int,
    notification_error: str | None = None,
) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE xui_ip_limit_user_events
                SET warned_at=?, notification_error=?
                WHERE user_id=? AND state='warning' AND warned_at IS NULL
                """,
                (
                    _now_iso(),
                    (notification_error or "")[:500] or None,
                    int(user_id),
                ),
            )
            conn.commit()
            return cursor.rowcount == 1
    except (sqlite3.Error, TypeError, ValueError) as e:
        logger.error(
            "Failed to mark global XUI IP-limit warning for user %s: %s",
            user_id,
            e,
        )
        return False


def get_enforced_xui_ip_limit_user_ids() -> set[int]:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            rows = conn.execute(
                """
                SELECT user_id
                FROM xui_ip_limit_user_events
                WHERE state='enforced'
                """
            ).fetchall()
            return {int(row[0]) for row in rows}
    except sqlite3.Error as e:
        logger.error("Failed to load globally limited XUI users: %s", e)
        return set()


def get_pending_xui_ip_limit_user_ids() -> set[int]:
    """Return candidates/warnings so missing or expired subscriptions can clear."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            rows = conn.execute(
                """
                SELECT user_id
                FROM xui_ip_limit_user_events
                WHERE state IN ('candidate', 'warning')
                """
            ).fetchall()
            return {int(row[0]) for row in rows}
    except sqlite3.Error as e:
        logger.error("Failed to load pending global XUI IP-limit users: %s", e)
        return set()


def enforce_xui_ip_limit_user_now(user_id: int) -> dict | None:
    try:
        safe_user_id = int(user_id)
    except (TypeError, ValueError):
        return None
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            row = cursor.execute(
                """
                SELECT user_id
                FROM xui_ip_limit_user_events
                WHERE user_id=? AND state='warning'
                """,
                (safe_user_id,),
            ).fetchone()
            if not row:
                return None
            cursor.execute(
                """
                UPDATE xui_ip_limit_user_events
                SET state='enforced', enforced_at=?, resolved_at=NULL
                WHERE user_id=? AND state='warning'
                """,
                (_now_iso(), safe_user_id),
            )
            if cursor.rowcount != 1:
                return None
            conn.commit()
            return dict(row)
    except sqlite3.Error as e:
        logger.error(
            "Failed to enforce global XUI IP limit for user %s: %s",
            user_id,
            e,
        )
        return None


def release_xui_ip_limit_users(
    user_ids: list[int] | None = None,
) -> list[dict]:
    normalized_ids: list[int] | None = None
    if user_ids is not None:
        normalized_ids = []
        for user_id in user_ids:
            try:
                normalized_ids.append(int(user_id))
            except (TypeError, ValueError):
                continue
        normalized_ids = sorted(set(normalized_ids))
        if not normalized_ids:
            return []

    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            where_sql = "state='enforced'"
            params: list[int] = []
            if normalized_ids is not None:
                placeholders = ",".join("?" for _ in normalized_ids)
                where_sql += f" AND user_id IN ({placeholders})"
                params.extend(normalized_ids)
            rows = cursor.execute(
                f"""
                SELECT user_id
                FROM xui_ip_limit_user_events
                WHERE {where_sql}
                ORDER BY user_id
                """,
                params,
            ).fetchall()
            if not rows:
                return []
            released_ids = [int(row["user_id"]) for row in rows]
            placeholders = ",".join("?" for _ in released_ids)
            cursor.execute(
                f"""
                UPDATE xui_ip_limit_user_events
                SET state='released', resolved_at=?
                WHERE state='enforced'
                  AND user_id IN ({placeholders})
                """,
                [_now_iso(), *released_ids],
            )
            conn.commit()
            return [dict(row) for row in rows]
    except sqlite3.Error as e:
        logger.error("Failed to release global XUI IP limits: %s", e)
        return []


def get_xui_ip_limit_user_events(limit: int = 100) -> list[dict]:
    try:
        safe_limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        safe_limit = 100
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT e.*, u.username
                FROM xui_ip_limit_user_events AS e
                LEFT JOIN users AS u ON u.telegram_id=e.user_id
                WHERE e.state <> 'candidate'
                ORDER BY
                    CASE e.state
                        WHEN 'enforced' THEN 0
                        WHEN 'warning' THEN 1
                        ELSE 2
                    END,
                    e.last_exceeded_at DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
            return [dict(row) for row in rows]
    except sqlite3.Error as e:
        logger.error("Failed to load global XUI IP-limit events: %s", e)
        return []


def prune_xui_ip_limit_user_history(retention_days: int = 7) -> int:
    try:
        safe_retention_days = max(1, int(retention_days))
    except (TypeError, ValueError):
        safe_retention_days = 7
    cutoff = (
        time_utils.get_msk_now() - timedelta(days=safe_retention_days)
    ).isoformat()
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                DELETE FROM xui_ip_limit_user_events
                WHERE state IN ('resolved', 'released')
                  AND resolved_at IS NOT NULL
                  AND resolved_at < ?
                """,
                (cutoff,),
            )
            deleted = max(0, int(cursor.rowcount))
            conn.commit()
            return deleted
    except sqlite3.Error as e:
        logger.error("Failed to prune global XUI IP-limit history: %s", e)
        return 0


def get_xui_ip_limit_events(limit: int = 100) -> list[dict]:
    try:
        safe_limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        safe_limit = 100
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT e.*, u.username
                FROM xui_ip_limit_events AS e
                LEFT JOIN users AS u ON u.telegram_id = e.user_id
                ORDER BY
                    CASE e.state
                        WHEN 'enforced' THEN 0
                        WHEN 'warning' THEN 1
                        ELSE 2
                    END,
                    e.last_exceeded_at DESC
                LIMIT ?
                """,
                (safe_limit,),
            )
            return [dict(row) for row in cursor.fetchall()]
    except sqlite3.Error as e:
        logger.error("Failed to load XUI IP-limit events: %s", e)
        return []


# ─────────────────────────────────────────────
# MTG Proxy host CRUD
# ─────────────────────────────────────────────


def create_mtg_host(name: str, url: str, user: str, passwd: str) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT host_name FROM mtg_hosts WHERE host_name=?", (name,))
            if cursor.fetchone():
                logging.warning(f"MTG host with name '{name}' already exists.")
                return False
            cursor.execute(
                "INSERT INTO mtg_hosts (host_name, host_url, username, password, is_enabled) VALUES (?, ?, ?, ?, 1)",
                (name, url, user, passwd),
            )
            conn.commit()
            logging.info(f"MTG host '{name}' added.")
            return True
    except sqlite3.Error as e:
        logging.error(f"Failed to add MTG host: {e}")
        return False


def update_mtg_host(
    old_name: str, new_name: str, url: str, user: str, passwd: str
) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM mtg_hosts WHERE host_name = ?", (old_name,))
            if not cursor.fetchone():
                logging.warning(f"MTG host '{old_name}' not found for update.")
                return False

            if old_name != new_name:
                cursor.execute(
                    "SELECT 1 FROM mtg_hosts WHERE host_name = ?", (new_name,)
                )
                if cursor.fetchone():
                    logging.warning(
                        f"Cannot rename MTG host '{old_name}' to '{new_name}': target already exists."
                    )
                    return False

            if passwd:
                cursor.execute(
                    "UPDATE mtg_hosts SET host_name=?, host_url=?, username=?, password=? WHERE host_name=?",
                    (new_name, url, user, passwd, old_name),
                )
            else:
                cursor.execute(
                    "UPDATE mtg_hosts SET host_name=?, host_url=?, username=? WHERE host_name=?",
                    (new_name, url, user, old_name),
                )
            if old_name != new_name:
                cursor.execute(
                    "UPDATE plans SET host_name=? WHERE host_name=? AND service_type='mtg'",
                    (new_name, old_name),
                )
                cursor.execute(
                    "UPDATE vpn_keys SET host_name=? WHERE host_name=? AND service_type='mtg'",
                    (new_name, old_name),
                )
                cursor.execute(
                    "UPDATE payment_method_rules SET context_key=? WHERE context_key=?",
                    (f"mtg:{new_name}", f"mtg:{old_name}"),
                )
                cursor.execute(
                    "UPDATE p2p_requests SET host_name=? WHERE host_name=?",
                    (new_name, old_name),
                )
            conn.commit()
            logging.info(f"MTG host '{old_name}' updated to '{new_name}'.")
            return True
    except sqlite3.Error as e:
        logging.error(f"Failed to update MTG host '{old_name}': {e}")
        return False


def toggle_mtg_host_status(host_name: str, is_enabled: bool):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE mtg_hosts SET is_enabled=? WHERE host_name=?",
                (1 if is_enabled else 0, host_name),
            )
            conn.commit()
            logging.info(f"MTG host '{host_name}' status set to {is_enabled}.")
    except sqlite3.Error as e:
        logging.error(f"Failed to toggle MTG host '{host_name}': {e}")


def delete_mtg_host(host_name: str) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT plan_id FROM plans WHERE host_name = ? AND service_type = 'mtg'",
                (host_name,),
            )
            plan_ids = [row[0] for row in cursor.fetchall()]
            cursor.execute("DELETE FROM mtg_hosts WHERE host_name = ?", (host_name,))
            cursor.execute(
                "DELETE FROM plans WHERE host_name = ? AND service_type = 'mtg'",
                (host_name,),
            )
            cursor.execute(
                "DELETE FROM vpn_keys WHERE host_name = ? AND service_type = 'mtg'",
                (host_name,),
            )
            cursor.execute("DELETE FROM p2p_requests WHERE host_name = ?", (host_name,))
            cursor.execute(
                "DELETE FROM payment_method_rules WHERE context_key = ?",
                (f"mtg:{host_name}",),
            )
            for plan_id in plan_ids:
                cursor.execute(
                    "DELETE FROM payment_method_rules WHERE context_key = ?",
                    (f"plan:{plan_id}",),
                )
            conn.commit()
            logging.info(f"MTG host '{host_name}' deleted.")
            return True
    except sqlite3.Error as e:
        logging.error(f"Failed to delete MTG host '{host_name}': {e}")
        return False


def get_mtg_host(host_name: str) -> dict | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM mtg_hosts WHERE host_name = ?", (host_name,))
            result = cursor.fetchone()
            return dict(result) if result else None
    except sqlite3.Error as e:
        logging.error(f"Error getting MTG host '{host_name}': {e}")
        return None


def get_all_mtg_hosts(only_enabled: bool = False) -> list[dict]:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            if only_enabled:
                cursor.execute("SELECT * FROM mtg_hosts WHERE is_enabled = 1")
            else:
                cursor.execute("SELECT * FROM mtg_hosts")
            return [dict(row) for row in cursor.fetchall()]
    except sqlite3.Error as e:
        logging.error(f"Error getting MTG hosts: {e}")
        return []


def get_keys_by_service_type(service_type: str) -> list[dict]:
    """Return all vpn_keys rows that match the given service_type ('xui' or 'mtg')."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM vpn_keys WHERE service_type = ?", (service_type,)
            )
            return [dict(row) for row in cursor.fetchall()]
    except sqlite3.Error as e:
        logging.error(f"Failed to get keys by service_type '{service_type}': {e}")
        return []


# ─────────────────────────────────────────────


def get_all_keys_with_usernames() -> list[dict]:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("""
                SELECT k.*, u.username, u.subscription_token,
                       u.total_spent, u.total_months, u.trial_used,
                       (julianday(k.expiry_date) - julianday('now')) as days_left
                FROM vpn_keys k
                LEFT JOIN users u ON k.user_id = u.telegram_id
                ORDER BY k.created_date DESC
            """)
            results = [dict(row) for row in cursor.fetchall()]

            # Post-process days_left for better display
            for res in results:
                if res["days_left"] is not None:
                    res["days_left"] = int(res["days_left"])

            return results
    except sqlite3.Error as e:
        logging.error(f"Failed to get all keys with usernames: {e}")
        return []


def get_all_key_status_rows() -> list[dict]:
    """Batch read only the fields needed for administrative status summaries."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(
                "SELECT user_id, expiry_date, created_date, plan_id, service_type FROM vpn_keys"
            )]
    except sqlite3.Error:
        logger.exception("Failed to load VPN key status rows")
        return []


def get_all_keys(*, include_banned: bool = True) -> list[dict]:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            if include_banned:
                cursor.execute("SELECT * FROM vpn_keys")
            else:
                cursor.execute(
                    """SELECT k.* FROM vpn_keys k
                    JOIN users u ON u.telegram_id=k.user_id
                    WHERE COALESCE(u.is_banned, 0)=0"""
                )
            return [dict(row) for row in cursor.fetchall()]
    except sqlite3.Error as e:
        logging.error(f"Failed to get all keys: {e}")
        return []


def get_setting(key: str) -> str | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM bot_settings WHERE key = ?", (key,))
            result = cursor.fetchone()
            return result[0] if result else None
    except sqlite3.Error as e:
        logging.error(f"Failed to get setting '{key}': {e}")
        return None


def get_all_settings() -> dict:
    settings = {}
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT key, value FROM bot_settings")
            rows = cursor.fetchall()
            for row in rows:
                settings[row["key"]] = row["value"]
    except sqlite3.Error as e:
        logging.error(f"Failed to get all settings: {e}")
    return settings


def update_settings(values: dict[str, str]) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.executemany(
                "INSERT OR REPLACE INTO bot_settings (key, value) VALUES (?, ?)",
                values.items(),
            )
            if cursor.rowcount != len(values):
                raise sqlite3.IntegrityError("One or more settings were not written")
        return True
    except sqlite3.Error:
        logger.exception("Could not save settings")
        return False


def update_setting(key: str, value: str):
    if update_settings({key: value}):
        logger.info("Setting '%s' updated.", key)


def set_setting(key: str, value: str):
    update_setting(key, value)


def get_paid_revenue_between(
    start_at: str | None = None, end_at: str | None = None,
    *, connection: sqlite3.Connection | None = None,
) -> float:
    query = "SELECT SUM(amount_rub) FROM transactions WHERE status = 'paid'"
    params: list[str] = []
    if start_at:
        query += " AND substr(COALESCE(paid_date, created_date), 1, 19) >= ?"
        params.append(_local_datetime_text(start_at))
    if end_at:
        query += " AND substr(COALESCE(paid_date, created_date), 1, 19) < ?"
        params.append(_local_datetime_text(end_at))

    try:
        with (nullcontext(connection) if connection is not None else sqlite3.connect(DB_FILE)) as conn:
            cursor = conn.cursor()
            cursor.execute(query, tuple(params))
            return float(cursor.fetchone()[0] or 0.0)
    except sqlite3.Error as e:
        if connection is not None:
            raise
        logging.error(f"Failed to get paid revenue between dates: {e}")
        return 0.0


def get_first_paid_transaction_date() -> str | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT COALESCE(paid_date, created_date)
                FROM transactions
                WHERE status = 'paid'
                  AND COALESCE(paid_date, created_date) IS NOT NULL
                ORDER BY substr(COALESCE(paid_date, created_date), 1, 19) ASC, transaction_id ASC
                LIMIT 1
                """
            )
            row = cursor.fetchone()
            return row[0] if row else None
    except sqlite3.Error as e:
        logging.error(f"Failed to get first paid transaction date: {e}")
        return None


def create_profit_distribution(
    *,
    period_start: str | None,
    period_end: str,
    revenue_rub: float,
    bogdan_share_percent: float,
    vlad_share_percent: float,
    vlad_tax_percent: float,
    server_cost_rub: float,
    bogdan_profit_rub: float,
    vlad_gross_rub: float,
    vlad_tax_rub: float,
    vlad_net_rub: float,
    note: str | None = None,
    connection: sqlite3.Connection | None = None,
) -> int | None:
    now = _now_iso()
    try:
        with (nullcontext(connection) if connection is not None else sqlite3.connect(DB_FILE)) as conn:
            if connection is None:
                conn.execute("BEGIN IMMEDIATE")
            if has_profit_distribution_overlap(period_start, period_end, connection=conn):
                return None
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO profit_distributions (
                    period_start, period_end, revenue_rub,
                    bogdan_share_percent, vlad_share_percent, vlad_tax_percent,
                    server_cost_rub, bogdan_profit_rub, vlad_gross_rub,
                    vlad_tax_rub, vlad_net_rub, note, status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    period_start,
                    period_end,
                    revenue_rub,
                    bogdan_share_percent,
                    vlad_share_percent,
                    vlad_tax_percent,
                    server_cost_rub,
                    bogdan_profit_rub,
                    vlad_gross_rub,
                    vlad_tax_rub,
                    vlad_net_rub,
                    note,
                    now,
                    now,
                ),
            )
            return int(cursor.lastrowid) if cursor.rowcount == 1 else None
    except sqlite3.Error as e:
        if connection is not None:
            raise
        logging.error(f"Failed to create profit distribution: {e}")
        return None


def get_profit_distributions(limit: int = 12, include_void: bool = True) -> list[dict]:
    rows: list[dict] = []
    query = "SELECT * FROM profit_distributions"
    params: list[object] = []
    if not include_void:
        query += " WHERE status = 'active'"
    query += " ORDER BY period_end DESC, distribution_id DESC LIMIT ?"
    params.append(limit)

    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(query, tuple(params))
            rows = [dict(row) for row in cursor.fetchall()]
    except sqlite3.Error as e:
        logging.error(f"Failed to get profit distributions: {e}")
    return rows


def get_last_active_profit_distribution() -> dict | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT *
                FROM profit_distributions
                WHERE status IN ('active', 'paid')
                ORDER BY period_end DESC, distribution_id DESC
                LIMIT 1
                """
            )
            row = cursor.fetchone()
            return dict(row) if row else None
    except sqlite3.Error as e:
        logging.error(f"Failed to get last active profit distribution: {e}")
        return None


def has_profit_distribution_overlap(
    period_start: str | None, period_end: str, exclude_distribution_id: int | None = None,
    *, connection: sqlite3.Connection | None = None,
) -> bool:
    query = """
        SELECT 1
        FROM profit_distributions
        WHERE status IN ('active', 'paid')
          AND COALESCE(substr(period_start, 1, 19), '0001-01-01 00:00:00') < ?
          AND substr(period_end, 1, 19) > COALESCE(?, '0001-01-01 00:00:00')
    """
    params: list[object] = [
        _local_datetime_text(period_end),
        _local_datetime_text(period_start),
    ]
    if exclude_distribution_id is not None:
        query += " AND distribution_id != ?"
        params.append(exclude_distribution_id)
    query += " LIMIT 1"

    try:
        with (nullcontext(connection) if connection is not None else sqlite3.connect(DB_FILE)) as conn:
            cursor = conn.cursor()
            cursor.execute(query, tuple(params))
            return cursor.fetchone() is not None
    except sqlite3.Error as e:
        if connection is not None:
            raise
        logging.error(f"Failed to check profit distribution overlap: {e}")
        return True


def update_profit_distribution(
    distribution_id: int,
    *,
    period_start: str | None,
    period_end: str,
    revenue_rub: float,
    bogdan_share_percent: float,
    vlad_share_percent: float,
    vlad_tax_percent: float,
    server_cost_rub: float,
    bogdan_profit_rub: float,
    vlad_gross_rub: float,
    vlad_tax_rub: float,
    vlad_net_rub: float,
    note: str | None = None,
    connection: sqlite3.Connection | None = None,
) -> bool:
    try:
        with (nullcontext(connection) if connection is not None else sqlite3.connect(DB_FILE)) as conn:
            if connection is None:
                conn.execute("BEGIN IMMEDIATE")
            if has_profit_distribution_overlap(
                period_start, period_end, exclude_distribution_id=distribution_id, connection=conn
            ):
                return False
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE profit_distributions
                SET period_start = ?,
                    period_end = ?,
                    revenue_rub = ?,
                    bogdan_share_percent = ?,
                    vlad_share_percent = ?,
                    vlad_tax_percent = ?,
                    server_cost_rub = ?,
                    bogdan_profit_rub = ?,
                    vlad_gross_rub = ?,
                    vlad_tax_rub = ?,
                    vlad_net_rub = ?,
                    note = ?,
                    updated_at = ?
                WHERE distribution_id = ? AND status = 'active'
                """,
                (
                    period_start,
                    period_end,
                    revenue_rub,
                    bogdan_share_percent,
                    vlad_share_percent,
                    vlad_tax_percent,
                    server_cost_rub,
                    bogdan_profit_rub,
                    vlad_gross_rub,
                    vlad_tax_rub,
                    vlad_net_rub,
                    note,
                    _now_iso(),
                    distribution_id,
                ),
            )
            return cursor.rowcount > 0
    except sqlite3.Error as e:
        if connection is not None:
            raise
        logging.error(f"Failed to update profit distribution {distribution_id}: {e}")
        return False


def void_profit_distribution(distribution_id: int) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE profit_distributions
                SET status = 'void', updated_at = ?
                WHERE distribution_id = ? AND status = 'active'
                """,
                (_now_iso(), distribution_id),
            )
            conn.commit()
            return cursor.rowcount > 0
    except sqlite3.Error as e:
        logging.error(f"Failed to void profit distribution {distribution_id}: {e}")
        return False


def mark_profit_distribution_paid(distribution_id: int) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE profit_distributions
                SET status = 'paid', updated_at = ?
                WHERE distribution_id = ? AND status = 'active'
                """,
                (_now_iso(), distribution_id),
            )
            conn.commit()
            return cursor.rowcount > 0
    except sqlite3.Error as e:
        logging.error(f"Failed to mark profit distribution {distribution_id} paid: {e}")
        return False


def create_plan(
    host_name: str, plan_name: str, months: int, price: float, service_type: str = "xui"
):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO plans (host_name, plan_name, months, price, service_type) VALUES (?, ?, ?, ?, ?)",
                (host_name, plan_name, months, price, service_type),
            )
            conn.commit()
            logging.info(
                f"Created new plan '{plan_name}' for host '{host_name}' (service_type={service_type})."
            )
    except sqlite3.Error as e:
        logging.error(f"Failed to create plan for host '{host_name}': {e}")


def get_plans_for_host(host_name: str, service_type: str | None = None) -> list[dict]:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            if service_type:
                cursor.execute(
                    "SELECT * FROM plans WHERE host_name = ? AND service_type = ? ORDER BY months",
                    (host_name, service_type),
                )
            else:
                cursor.execute(
                    "SELECT * FROM plans WHERE host_name = ? ORDER BY months",
                    (host_name,),
                )
            plans = cursor.fetchall()
            return [dict(plan) for plan in plans]
    except sqlite3.Error as e:
        logging.error(f"Failed to get plans for host '{host_name}': {e}")
        return []


def get_global_plan_ids(include_legacy_transactions: bool = True) -> set[int]:
    """Return plan IDs that represent global XUI subscriptions.

    Global plan rows can be deleted/recreated from the admin panel, so older
    paid keys may keep a plan_id that no longer exists in plans. Paid
    transaction metadata is the durable source for those legacy IDs.
    """
    plan_ids: set[int] = set()
    for plan in get_plans_for_host("ALL", service_type="xui"):
        try:
            plan_id = int(plan.get("plan_id") or 0)
        except (TypeError, ValueError):
            continue
        if plan_id > 0:
            plan_ids.add(plan_id)

    if not include_legacy_transactions:
        return plan_ids

    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT metadata
                FROM transactions
                WHERE status = 'paid'
                  AND metadata IS NOT NULL
                  AND metadata != ''
                """
            )
            for row in cursor.fetchall():
                try:
                    metadata = json.loads(row["metadata"])
                except (TypeError, json.JSONDecodeError):
                    continue

                if str(metadata.get("host_name") or "").upper() != "ALL":
                    continue
                try:
                    plan_id = int(metadata.get("plan_id") or 0)
                except (TypeError, ValueError):
                    continue
                if plan_id > 0:
                    plan_ids.add(plan_id)
    except sqlite3.Error as e:
        logging.error(f"Failed to load legacy global plan IDs: {e}")

    return plan_ids


def is_global_xui_key(
    key: dict,
    global_plan_ids: set[int] | None = None,
    enabled_host_names: set[str] | None = None,
) -> bool:
    """Detect keys that belong to the global XUI subscription product."""
    if key.get("service_type", "xui") != "xui":
        return False

    plan_ids = (
        global_plan_ids if global_plan_ids is not None else get_global_plan_ids()
    )
    try:
        plan_id = int(key.get("plan_id") or 0)
    except (TypeError, ValueError):
        plan_id = 0
    if plan_id > 0 and plan_id in plan_ids:
        return True

    key_email = str(key.get("key_email") or "").lower()
    if "-global-" in key_email:
        return True

    if enabled_host_names is not None:
        return bool(key.get("subscription_token")) and (
            key.get("host_name") in enabled_host_names
        )

    return False


def get_plan_by_id(plan_id: int) -> dict | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM plans WHERE plan_id = ?", (plan_id,))
            plan = cursor.fetchone()
            return dict(plan) if plan else None
    except sqlite3.Error as e:
        logging.error(f"Failed to get plan by id '{plan_id}': {e}")
        return None


def delete_plan(plan_id: int):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM plans WHERE plan_id = ?", (plan_id,))
            conn.commit()
            logging.info(f"Deleted plan with id {plan_id}.")
    except sqlite3.Error as e:
        logging.error(f"Failed to delete plan with id {plan_id}: {e}")


def register_user_if_not_exists(telegram_id: int, username: str, referrer_id):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            # Referral deep links are untrusted input.  Only persist an existing
            # user as the referrer; otherwise a fabricated numeric id would
            # incorrectly make the new account eligible for the first-purchase
            # referral discount.
            validated_referrer_id = None
            try:
                candidate_referrer_id = int(referrer_id) if referrer_id else None
            except (TypeError, ValueError):
                candidate_referrer_id = None
            if candidate_referrer_id and candidate_referrer_id != int(telegram_id):
                cursor.execute(
                    "SELECT 1 FROM users WHERE telegram_id = ?",
                    (candidate_referrer_id,),
                )
                if cursor.fetchone():
                    validated_referrer_id = candidate_referrer_id
            cursor.execute(
                "SELECT telegram_id, subscription_token FROM users WHERE telegram_id = ?",
                (telegram_id,),
            )
            row = cursor.fetchone()
            if not row:
                token = str(uuid.uuid4())
                cursor.execute(
                    "INSERT INTO users (telegram_id, username, registration_date, referred_by, subscription_token) VALUES (?, ?, ?, ?, ?)",
                    (
                        telegram_id,
                        username,
                        time_utils.get_msk_now(),
                        validated_referrer_id,
                        token,
                    ),
                )
            else:
                cursor.execute(
                    "UPDATE users SET username = ? WHERE telegram_id = ?",
                    (username, telegram_id),
                )
                # Ensure legacy users have a subscription token
                existing_token = row[1] if len(row) > 1 else None
                if not existing_token:
                    new_token = str(uuid.uuid4())
                    cursor.execute(
                        "UPDATE users SET subscription_token = ? WHERE telegram_id = ?",
                        (new_token, telegram_id),
                    )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(f"Failed to register user {telegram_id}: {e}")


def get_or_create_subscription_token(telegram_id: int) -> str | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT subscription_token FROM users WHERE telegram_id = ?",
                (telegram_id,),
            )
            row = cursor.fetchone()
            if row and row[0]:
                return row[0]
            new_token = str(uuid.uuid4())
            cursor.execute(
                "UPDATE users SET subscription_token = ? WHERE telegram_id = ?",
                (new_token, telegram_id),
            )
            conn.commit()
            return new_token
    except sqlite3.Error as e:
        logging.error(
            f"Failed to get/create subscription token for user {telegram_id}: {e}"
        )
        return None


def add_to_referral_balance(user_id: int, amount: float):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            # referral_balance     — текущий выводимый баланс (сбрасывается при выводе)
            # referral_balance_all — lifetime-счётчик всего заработанного (никогда не сбрасывается)
            cursor.execute(
                "UPDATE users SET referral_balance = referral_balance + ?, "
                "referral_balance_all = referral_balance_all + ? WHERE telegram_id = ?",
                (amount, amount, user_id),
            )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(f"Failed to add to referral balance for user {user_id}: {e}")


def set_referral_balance(user_id: int, value: float):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET referral_balance = ? WHERE telegram_id = ?",
                (value, user_id),
            )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(f"Failed to set referral balance for user {user_id}: {e}")


def open_referral_withdrawal(user_id: int) -> tuple[str, dict | None]:
    """Return the same amount and request when delivery into Telegram is retried."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            pending = conn.execute(
                """
                SELECT request_id, amount_kopecks FROM referral_withdrawals
                WHERE user_id = ? AND status = 'pending'
                """,
                (user_id,),
            ).fetchone()
            if pending is not None:
                return "pending", dict(pending)
            row = conn.execute(
                "SELECT CAST(ROUND(referral_balance * 100) AS INTEGER) FROM users WHERE telegram_id = ?",
                (user_id,),
            ).fetchone()
            if row is None or (row[0] or 0) < 10000:
                return "insufficient", None
            amount = row[0]
            cursor = conn.execute(
                "INSERT INTO referral_withdrawals(user_id, amount_kopecks, created_at) VALUES (?, ?, ?)",
                (user_id, amount, _now_iso()),
            )
            return "pending", {"request_id": cursor.lastrowid, "amount_kopecks": amount}
    except sqlite3.Error:
        logger.exception("Could not save referral withdrawal")
        return "error", None


def resolve_referral_withdrawal(
    request_id: int, approve: bool
) -> tuple[str, dict | None]:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            request = conn.execute(
                "SELECT * FROM referral_withdrawals WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if request is None:
                return "missing", None
            if request["status"] != "pending":
                return "decided", None
            if approve:
                amount = request["amount_kopecks"]
                debit = conn.execute(
                    """
                    UPDATE users
                    SET referral_balance = (ROUND(referral_balance * 100) - ?) / 100.0
                    WHERE telegram_id = ? AND ROUND(referral_balance * 100) >= ?
                    """,
                    (amount, request["user_id"], amount),
                )
                if debit.rowcount != 1:
                    return "insufficient", None
            status = "approved" if approve else "declined"
            result = conn.execute(
                """
                UPDATE referral_withdrawals SET status = ?, decided_at = ?
                WHERE request_id = ? AND status = 'pending'
                """,
                (status, _now_iso(), request_id),
            )
            if result.rowcount != 1:
                raise sqlite3.IntegrityError("Could not update withdrawal state")
            return status, dict(request)
    except sqlite3.Error:
        logger.exception("Could not resolve referral withdrawal")
        return "error", None


def set_referral_balance_all(user_id: int, value: float):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET referral_balance_all = ? WHERE telegram_id = ?",
                (value, user_id),
            )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(f"Failed to set total referral balance for user {user_id}: {e}")


def get_referral_balance(user_id: int) -> float:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT referral_balance FROM users WHERE telegram_id = ?", (user_id,)
            )
            result = cursor.fetchone()
            return result[0] if result else 0.0
    except sqlite3.Error as e:
        logging.error(f"Failed to get referral balance for user {user_id}: {e}")
        return 0.0


def get_referral_count(user_id: int) -> int:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT COUNT(*) FROM users WHERE referred_by = ?", (user_id,)
            )
            return cursor.fetchone()[0] or 0
    except sqlite3.Error as e:
        logging.error(f"Failed to get referral count for user {user_id}: {e}")
        return 0


def get_user(telegram_id: int):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,))
            user_data = cursor.fetchone()
            return dict(user_data) if user_data else None
    except sqlite3.Error as e:
        logging.error(f"Failed to get user {telegram_id}: {e}")
        return None


def get_user_by_token(token: str):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM users WHERE subscription_token = ?", (token,))
            user_data = cursor.fetchone()
            return dict(user_data) if user_data else None
    except sqlite3.Error as e:
        logging.error(f"Failed to get user by token: {e}")
        return None


def set_terms_agreed(telegram_id: int):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET agreed_to_terms = 1 WHERE telegram_id = ?",
                (telegram_id,),
            )
            conn.commit()
            logging.info(f"User {telegram_id} has agreed to terms.")
    except sqlite3.Error as e:
        logging.error(f"Failed to set terms agreed for user {telegram_id}: {e}")


def update_user_receipt_email(telegram_id: int, receipt_email: str | None) -> bool:
    email = (receipt_email or "").strip() or None
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET receipt_email = ? WHERE telegram_id = ?",
                (email, telegram_id),
            )
            conn.commit()
            return cursor.rowcount > 0
    except sqlite3.Error as e:
        logging.error(f"Failed to update receipt email for user {telegram_id}: {e}")
        return False


def update_user_stats(telegram_id: int, amount_spent: float, months_purchased: int):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET total_spent = total_spent + ?, total_months = total_months + ? WHERE telegram_id = ?",
                (amount_spent, months_purchased, telegram_id),
            )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(f"Failed to update user stats for {telegram_id}: {e}")


def get_user_count() -> int:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM users")
            return cursor.fetchone()[0] or 0
    except sqlite3.Error as e:
        logging.error(f"Failed to get user count: {e}")
        return 0


def get_total_keys_count() -> int:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM vpn_keys")
            return cursor.fetchone()[0] or 0
    except sqlite3.Error as e:
        logging.error(f"Failed to get total keys count: {e}")
        return 0


def get_total_spent_sum() -> float:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT SUM(total_spent) FROM users")
            return cursor.fetchone()[0] or 0.0
    except sqlite3.Error as e:
        logging.error(f"Failed to get total spent sum: {e}")
        return 0.0


def has_paid_vpn_transaction(user_id: int) -> bool:
    """Return whether payment history proves that the user bought VPN access.

    Legacy rows did not snapshot ``service_type``.  For those, use the current
    plan/host tables when available and default unknown historical purchases to
    XUI, while never treating a positively identified MTG purchase as VPN.
    """
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT metadata
                FROM transactions
                WHERE user_id = ? AND status = 'paid'
                """,
                (int(user_id),),
            ).fetchall()
            xui_hosts = {
                str(row[0])
                for row in conn.execute("SELECT host_name FROM xui_hosts").fetchall()
            }
            mtg_hosts = {
                str(row[0])
                for row in conn.execute("SELECT host_name FROM mtg_hosts").fetchall()
            }
            for row in rows:
                try:
                    metadata = json.loads(row["metadata"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    metadata = {}
                service_type = str(metadata.get("service_type") or "").lower()
                if service_type == "mtg":
                    continue
                if service_type == "xui":
                    return True

                plan_id = metadata.get("plan_id")
                if plan_id is not None:
                    plan_row = conn.execute(
                        "SELECT service_type FROM plans WHERE plan_id = ?",
                        (plan_id,),
                    ).fetchone()
                    if plan_row:
                        if str(plan_row[0] or "xui").lower() == "mtg":
                            continue
                        return True

                host_name = str(metadata.get("host_name") or "")
                if host_name and host_name in mtg_hosts and host_name not in xui_hosts:
                    continue
                # Promo and pre-service_type transaction rows represented XUI
                # subscriptions. Preserve that historical eligibility rule.
                return True
        return False
    except sqlite3.Error as e:
        logging.error("Failed to inspect paid VPN history for user %s: %s", user_id, e)
        return False


def create_pending_transaction(
    payment_id: str, user_id: int, amount_rub: float, metadata: dict
) -> int:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            if metadata.get("referral_discount_applied"):
                cursor.execute(
                    """
                    SELECT metadata
                    FROM transactions
                    WHERE user_id = ?
                      AND status IN ('pending', 'processing', 'paid')
                      AND payment_id != ?
                    """,
                    (int(user_id), str(payment_id)),
                )
                for row in cursor.fetchall():
                    try:
                        other_metadata = json.loads(row[0] or "{}")
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if other_metadata.get("referral_discount_applied"):
                        conn.rollback()
                        logging.warning(
                            "Refusing a second active first-purchase discount invoice for user %s",
                            user_id,
                        )
                        return 0
                cursor.execute(
                    """
                    SELECT 1 FROM p2p_requests
                    WHERE user_id = ? AND referral_discount_applied = 1
                      AND request_id != ?
                    LIMIT 1
                    """,
                    (int(user_id), str(metadata.get("request_id") or "")),
                )
                if cursor.fetchone():
                    conn.rollback()
                    logging.warning(
                        "Refusing a discounted invoice while a discounted P2P request exists for user %s",
                        user_id,
                    )
                    return 0
            cursor.execute(
                "SELECT username FROM users WHERE telegram_id = ?", (user_id,)
            )
            user_row = cursor.fetchone()
            username = user_row[0] if user_row else None
            cursor.execute(
                """
                INSERT INTO transactions
                (username, payment_id, user_id, status, amount_rub, metadata, created_date)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    username,
                    payment_id,
                    user_id,
                    "pending",
                    amount_rub,
                    json.dumps(
                        {
                            **metadata,
                            "fulfillment_protocol_version": 1,
                            **(
                                {"payment_confirmation_verified": False}
                                if str(metadata.get("payment_method") or "").lower()
                                == "cryptobot"
                                else {}
                            ),
                        }
                    ),
                    time_utils.get_msk_now(),
                ),
            )
            conn.commit()
            return cursor.lastrowid
    except sqlite3.Error as e:
        logging.error(f"Failed to create pending transaction: {e}")
        return 0


def _cryptobot_identity(value) -> str | None:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text if text and len(text) <= 128 else None


def _cryptobot_binding_protocol(metadata: dict) -> str:
    if "cryptobot_binding_version" not in metadata and "cryptobot_binding_state" not in metadata:
        return "legacy"
    version = metadata.get("cryptobot_binding_version")
    state = metadata.get("cryptobot_binding_state")
    if type(version) is not int or version != 1 or not isinstance(state, str) or state not in {"creating", "bound"}:
        return "invalid"
    identity = _cryptobot_identity(metadata.get("cryptobot_invoice_id"))
    if (state == "bound" and identity is None) or (state == "creating" and identity is not None):
        return "invalid"
    return "v1"


def _cryptobot_binding_state(row, metadata, invoice_id) -> str:
    if not isinstance(metadata, dict):
        return "mismatch"
    if (str(metadata.get("payment_method") or "").lower() != "cryptobot"
            or str(row["payment_method"] or "cryptobot").lower() != "cryptobot"):
        return "mismatch"
    identity = _cryptobot_identity(invoice_id)
    if not identity:
        return "mismatch"
    saved = _cryptobot_identity(metadata.get("cryptobot_invoice_id"))
    protocol = _cryptobot_binding_protocol(metadata)
    if protocol == "invalid":
        return "mismatch"
    if protocol == "v1" and metadata["cryptobot_binding_state"] == "creating":
        return "awaiting_binding"
    return "match" if saved is None or saved == identity else "mismatch"


def _preserve_cryptobot_binding(stored: dict, incoming: dict) -> None:
    """Binding is durable local evidence, never replaced by a caller snapshot."""
    if not isinstance(stored, dict):
        stored = {}
    for key in ("cryptobot_binding_version", "cryptobot_binding_state", "cryptobot_invoice_id"):
        if key in stored:
            incoming[key] = stored[key]
        else:
            incoming.pop(key, None)


def _cryptobot_amount_matches(metadata, paid_amount) -> bool:
    try:
        if isinstance(metadata.get("price"), bool) or isinstance(paid_amount, bool):
            return False
        expected = Decimal(str(metadata.get("price")))
        paid = Decimal(str(paid_amount))
        return (expected.is_finite() and paid.is_finite() and expected > 0 and paid > 0
                and math.isfinite(float(expected)) and math.isfinite(float(paid))
                and abs(expected - paid) <= Decimal("1"))
    except (DecimalException, ValueError, TypeError, OverflowError):
        return False


def _cryptobot_invoice_used_elsewhere(conn, payment_id, invoice_id) -> bool:
    identity = _cryptobot_identity(invoice_id)
    if identity is None:
        return True
    # Use exactly the same normalizer for legacy stored values and incoming IDs.
    # SQL trim() differs from Python strip() on tabs/newlines/Unicode whitespace.
    rows = conn.execute(
        """SELECT CASE WHEN json_valid(metadata)
            THEN json_extract(metadata, '$.cryptobot_invoice_id') ELSE NULL END
        FROM transactions WHERE payment_id != ?""",
        (payment_id,),
    )
    return any(_cryptobot_identity(row[0]) == identity for row in rows)


def get_cryptobot_binding_state(payment_id: str, invoice_id, paid_amount=None) -> str:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM transactions WHERE payment_id = ?", (payment_id,)).fetchone()
            if not row:
                return "missing"
            metadata = json.loads(row["metadata"] or "{}")
            state = _cryptobot_binding_state(row, metadata, invoice_id)
            if state == "match" and paid_amount is not None and not _cryptobot_amount_matches(metadata, paid_amount):
                return "amount_mismatch"
            if state == "match" and _cryptobot_invoice_used_elsewhere(conn, payment_id, invoice_id):
                return "mismatch"
            return state
    except (sqlite3.Error, ValueError, TypeError):
        return "unavailable"


def bind_cryptobot_invoice(payment_id: str, invoice_id) -> bool:
    """Save the provider identity before publishing a new invoice's payment link."""
    identity = _cryptobot_identity(invoice_id)
    if not identity:
        return False
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM transactions WHERE payment_id = ?", (payment_id,)).fetchone()
            if not row or row["status"] != "pending":
                return False
            metadata = json.loads(row["metadata"] or "{}")
            if (not isinstance(metadata, dict) or _cryptobot_binding_protocol(metadata) != "v1"
                    or str(metadata.get("payment_method") or "").lower() != "cryptobot"
                    or str(row["payment_method"] or "cryptobot").lower() != "cryptobot"):
                return False
            existing = _cryptobot_identity(metadata.get("cryptobot_invoice_id"))
            if (existing is not None and existing != identity) or _cryptobot_invoice_used_elsewhere(conn, payment_id, identity):
                return False
            metadata.update(cryptobot_invoice_id=identity, cryptobot_binding_state="bound")
            conn.execute("UPDATE transactions SET metadata=? WHERE payment_id=? AND status='pending'",
                         (json.dumps(metadata), payment_id))
            conn.commit()
            return True
    except (sqlite3.Error, ValueError, TypeError):
        logger.error("Could not persist CryptoBot invoice binding")
        return False


def _yookassa_amount_matches(expected, actual) -> bool:
    try:
        if isinstance(expected, bool) or isinstance(actual, bool):
            return False
        expected = Decimal(str(expected))
        actual = Decimal(str(actual))
        return (
            expected.is_finite() and actual.is_finite()
            and expected > 0 and actual > 0
            and abs(expected - actual) <= Decimal("0.01")
        )
    except (DecimalException, TypeError, ValueError):
        return False


def reserve_pending_transaction(
    payment_id: str,
    metadata: dict | None = None,
    *,
    payment_method: str | None = None,
    amount_currency: float | int | None = None,
    currency_name: str | None = None,
    allowed_statuses: tuple[str, ...] = ("pending",),
    preserve_fulfillment_state: bool = False,
    require_paid_confirmation: bool = False,
    expected_cryptobot_invoice_id: str | None = None,
    expected_cryptobot_amount=None,
    verified_yookassa_amount=None,
) -> dict | None:
    """
    Atomically reserve a pending transaction for processing.
    Returns metadata if the transaction was reserved, otherwise None.
    Provider retries can preserve local checkpoints from the current row,
    rather than a snapshot read before another fulfillment attempt completed.
    """
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            statuses = tuple(
                status
                for status in allowed_statuses
                if status in {"pending", "expired"}
            )
            if not statuses:
                return None
            # Keep the read, attempt ownership and reservation together.
            # No external work is performed while holding this write lock.
            cursor.execute("BEGIN IMMEDIATE")
            placeholders = ",".join("?" for _ in statuses)
            cursor.execute(
                f"""
                SELECT * FROM transactions
                WHERE payment_id = ? AND status IN ({placeholders})
                """,
                (payment_id, *statuses),
            )
            row = cursor.fetchone()
            if not row:
                return None

            metadata_raw = row["metadata"]
            if expected_cryptobot_invoice_id is not None:
                try:
                    binding_metadata = json.loads(metadata_raw or "{}")
                except (ValueError, TypeError):
                    return None
                if (_cryptobot_binding_state(row, binding_metadata, expected_cryptobot_invoice_id) != "match"
                        or not _cryptobot_amount_matches(binding_metadata, expected_cryptobot_amount)
                        or _cryptobot_invoice_used_elsewhere(conn, payment_id, expected_cryptobot_invoice_id)):
                    return None
                if row["status"] == "expired" and binding_metadata.get(
                    "cryptobot_expiration_confirmed"
                ) is not True:
                    return None
            if require_paid_confirmation:
                try:
                    confirmation_metadata = json.loads(metadata_raw or "{}")
                except (TypeError, json.JSONDecodeError):
                    return None
                if not isinstance(confirmation_metadata, dict):
                    return None
                if not _paid_retry_is_confirmed(dict(row), confirmation_metadata):
                    return None
                if (str(confirmation_metadata.get("payment_method") or "").lower() == "cryptobot"
                        and confirmation_metadata.get("cryptobot_invoice_id")
                        and _cryptobot_invoice_used_elsewhere(conn, payment_id, confirmation_metadata["cryptobot_invoice_id"])):
                    return None
            if preserve_fulfillment_state:
                try:
                    stored_metadata = json.loads(metadata_raw) if metadata_raw else {}
                except (TypeError, json.JSONDecodeError):
                    logging.error("Cannot reserve payment with invalid local metadata")
                    return None
                if not isinstance(stored_metadata, dict):
                    logging.error("Cannot reserve payment with non-object local metadata")
                    return None
                metadata_to_store = dict(stored_metadata)
                metadata_to_store.update(metadata or {})
                for key, value in stored_metadata.items():
                    if key.startswith("fulfillment_") or key in {
                        "accounting_applied",
                        "recovered_from_interrupted_processing_at",
                        "payment_confirmation_verified",
                    }:
                        metadata_to_store[key] = value
                if "fulfillment_protocol_version" not in stored_metadata:
                    # Provider metadata must not upgrade an ambiguous old order.
                    metadata_to_store.pop("fulfillment_protocol_version", None)
                metadata_to_store["processing_instance_id"] = (
                    _PAYMENT_PROCESS_INSTANCE_ID
                )
            elif metadata is None:
                try:
                    metadata_to_store = json.loads(metadata_raw) if metadata_raw else {}
                except json.JSONDecodeError:
                    metadata_to_store = {}
            else:
                metadata_to_store = dict(metadata)
            if not isinstance(metadata_to_store, dict):
                return None
            # A reservation may carry fresh fulfillment data, but may not
            # manufacture or erase a payment confirmation from caller input.
            try:
                confirmation_state = json.loads(metadata_raw or "{}")
            except (TypeError, json.JSONDecodeError):
                confirmation_state = {}
            if (
                isinstance(confirmation_state, dict)
                and "payment_confirmation_verified" in confirmation_state
            ):
                metadata_to_store["payment_confirmation_verified"] = confirmation_state[
                    "payment_confirmation_verified"
                ]
            else:
                metadata_to_store.pop("payment_confirmation_verified", None)
            _preserve_cryptobot_binding(confirmation_state, metadata_to_store)
            if verified_yookassa_amount is not None:
                if not isinstance(confirmation_state, dict):
                    return None
                local_methods = {
                    str(method).strip().lower()
                    for method in (row["payment_method"], confirmation_state.get("payment_method"))
                    if method
                }
                if local_methods - {"yookassa"} or not _yookassa_amount_matches(
                    row["amount_rub"], verified_yookassa_amount
                ):
                    return None
                if any(
                    not _yookassa_amount_matches(row["amount_rub"], snapshot["price"])
                    for snapshot in (confirmation_state, metadata or {}) if "price" in snapshot
                ):
                    return None
                # Local order fields are authoritative. Provider fields only
                # fill gaps in old saved orders.
                metadata_to_store.update(confirmation_state)
                metadata_to_store.update(
                    payment_method="YooKassa",
                    provider_payment_id=payment_id,
                    payment_confirmation_verified=True,
                    price=confirmation_state.get("price", row["amount_rub"]),
                )
                metadata_to_store.setdefault("fulfillment_yookassa_confirmed_at", time_utils.get_msk_now().isoformat())
                metadata_to_store["processing_instance_id"] = _PAYMENT_PROCESS_INSTANCE_ID
                payment_method = "YooKassa"
                amount_currency = float(verified_yookassa_amount)
                currency_name = "RUB"
            if expected_cryptobot_invoice_id is not None:
                # Claim a legacy invoice under the same DB write lock as reservation.
                metadata_to_store["cryptobot_invoice_id"] = _cryptobot_identity(expected_cryptobot_invoice_id)
            metadata_to_store["processing_attempt_id"] = uuid.uuid4().hex
            metadata_to_store["processing_started_at"] = (
                time_utils.get_msk_now().isoformat()
            )

            cursor.execute(
                f"""
                UPDATE transactions
                SET status = 'processing',
                    amount_currency = COALESCE(?, amount_currency),
                    currency_name = COALESCE(?, currency_name),
                    payment_method = COALESCE(?, payment_method),
                    metadata = ?,
                    created_date = COALESCE(created_date, ?),
                    username = COALESCE(
                        username,
                        (SELECT username FROM users WHERE telegram_id = transactions.user_id)
                    )
                WHERE payment_id = ? AND status IN ({placeholders})
                """,
                (
                    amount_currency,
                    currency_name,
                    payment_method,
                    json.dumps(metadata_to_store),
                    time_utils.get_msk_now(),
                    payment_id,
                    *statuses,
                ),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return None
            conn.commit()
            return metadata_to_store
    except sqlite3.Error as e:
        logging.error(f"Failed to reserve pending transaction {payment_id}: {e}")
        return None


def _owned_processing_metadata(
    conn: sqlite3.Connection, payment_id: str, expected_attempt_id: str | None
) -> dict | None:
    """Read the reservation for a caller, never grant it the current owner's id."""
    row = conn.execute(
        "SELECT status, metadata FROM transactions WHERE payment_id = ?",
        (payment_id,),
    ).fetchone()
    if not row or row[0] != "processing":
        return None
    try:
        stored = json.loads(row[1] or "{}")
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(stored, dict):
        return None
    if "processing_attempt_id" not in stored:
        # Compatibility only for historical rows, never for a new reservation.
        return stored if expected_attempt_id is None else None
    owner = stored["processing_attempt_id"]
    if (
        not isinstance(owner, str)
        or len(owner) != 32
        or any(ch not in "0123456789abcdef" for ch in owner)
        or owner != expected_attempt_id
    ):
        return None
    return stored


def is_reserved_transaction_owner(payment_id: str, metadata: dict) -> bool:
    """Check ownership without changing transaction or caller state."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            return _owned_processing_metadata(
                conn, payment_id, metadata.get("processing_attempt_id")
            ) is not None
    except sqlite3.Error:
        logger.exception("Failed to check payment attempt ownership")
        return False


def _cryptobot_payment_is_confirmed(row: dict, metadata: dict) -> bool:
    """Use a durable verified receipt, or conservative evidence for old orders."""
    protocol = _cryptobot_binding_protocol(metadata)
    if protocol == "invalid" or (protocol == "v1" and metadata["cryptobot_binding_state"] != "bound"):
        return False
    if "payment_confirmation_verified" in metadata:
        return metadata["payment_confirmation_verified"] is True
    if (
        str(row.get("payment_method") or "").lower() != "cryptobot"
        or metadata.get("provider_payment_id") != row.get("payment_id")
        or not metadata.get("cryptobot_invoice_id")
        or str(row.get("currency_name") or "").upper() != "RUB"
    ):
        return False
    try:
        paid = Decimal(str(row.get("amount_currency")))
        price = Decimal(str(metadata.get("price")))
        return (
            paid.is_finite()
            and price.is_finite()
            and paid > 0
            and price > 0
            and abs(paid - price) <= Decimal("1")
        )
    except (DecimalException, ValueError, TypeError, OverflowError):
        return False


def _paid_retry_is_confirmed(row: dict, metadata: dict) -> bool:
    method = str(metadata.get("payment_method") or "").lower()
    if not metadata.get("provider_payment_id"):
        return False
    if method == "telegram stars":
        return True
    if method == "yookassa":
        return (
            metadata.get("payment_confirmation_verified") is True
            and isinstance(metadata.get("fulfillment_yookassa_confirmed_at"), str)
            and metadata["provider_payment_id"] == row.get("payment_id")
            and str(row.get("payment_method") or "").lower() == "yookassa"
            and str(row.get("currency_name") or "").upper() == "RUB"
            and _yookassa_amount_matches(row.get("amount_rub"), row.get("amount_currency"))
        )
    return method == "cryptobot" and _cryptobot_payment_is_confirmed(row, metadata)


def _processing_fulfillment_is_allowed(
    conn: sqlite3.Connection, payment_id: str, stored: dict
) -> bool:
    row = conn.execute(
        "SELECT * FROM transactions WHERE payment_id = ?", (payment_id,)
    )
    values = row.fetchone()
    if values is None:
        return False
    item = dict(zip((column[0] for column in row.description), values))
    # Check both representations so a caller cannot hide CryptoBot by changing
    # its metadata method while the reserved transaction still names it.
    if "cryptobot" in {
        str(stored.get("payment_method") or "").lower(),
        str(item.get("payment_method") or "").lower(),
    }:
        if (stored.get("cryptobot_invoice_id") and _cryptobot_invoice_used_elsewhere(
                conn, payment_id, stored["cryptobot_invoice_id"])):
            return False
        return _cryptobot_payment_is_confirmed(item, stored)
    return True


def is_reserved_transaction_fulfillment_allowed(payment_id: str, metadata: dict) -> bool:
    """Verify ownership and payment confirmation before external fulfillment."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute("BEGIN")
            stored = _owned_processing_metadata(
                conn, payment_id, metadata.get("processing_attempt_id")
            )
            return stored is not None and _processing_fulfillment_is_allowed(
                conn, payment_id, stored
            )
    except sqlite3.Error:
        logger.exception("Failed to check payment fulfillment permission")
        return False


def _reserve_global_payment_target(
    conn: sqlite3.Connection, payment_id: str, stored: dict, metadata: dict, days: int
) -> int:
    if _valid_recovery_target(stored):
        return int(stored["fulfillment_target_expiry_ms"])

    target = int(metadata["fulfillment_target_expiry_ms"])
    # A finalized order is reflected in local keys. An order still waiting for
    # its first working panel is represented by its saved fulfillment target.
    rows = conn.execute(
        """
        SELECT payment_id, metadata FROM transactions
        WHERE user_id = (SELECT user_id FROM transactions WHERE payment_id = ?)
          AND payment_id != ? AND status IN ('pending', 'processing')
        """,
        (payment_id, payment_id),
    )
    for other_payment_id, raw_metadata in rows:
        try:
            other = json.loads(raw_metadata or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if (
            isinstance(other, dict)
            and other.get("provider_payment_id") == other_payment_id
            and other.get("host_name") == "ALL"
            and other.get("service_type", "xui") == "xui"
            and _valid_recovery_target(other)
        ):
            target = max(
                target, int(other["fulfillment_target_expiry_ms"]) + days * 86_400_000
            )
    return target


def update_reserved_transaction_metadata(
    payment_id: str, metadata: dict, global_term_days: int | None = None
) -> bool:
    """Persist resumable fulfillment state while a transaction is processing."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute("BEGIN IMMEDIATE")
            stored = _owned_processing_metadata(
                conn, payment_id, metadata.get("processing_attempt_id")
            )
            if stored is None:
                return False
            metadata_to_store = dict(metadata)
            if global_term_days is not None:
                metadata_to_store["fulfillment_target_expiry_ms"] = (
                    _reserve_global_payment_target(
                        conn, payment_id, stored, metadata, global_term_days
                    )
                )
            _preserve_cryptobot_binding(stored, metadata_to_store)
            if (
                "payment_confirmation_verified" in stored
                and "payment_confirmation_verified" not in metadata_to_store
            ):
                metadata_to_store["payment_confirmation_verified"] = stored[
                    "payment_confirmation_verified"
                ]
            if stored.get("accounting_applied"):
                metadata_to_store["accounting_applied"] = True
            if stored.get("payment_confirmation_verified") is True:
                metadata_to_store["payment_confirmation_verified"] = True
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE transactions
                SET metadata = ?
                WHERE payment_id = ? AND status = 'processing'
                """,
                (json.dumps(metadata_to_store), payment_id),
            )
            if cursor.rowcount != 1:
                return False
            conn.commit()
            if global_term_days is not None:
                metadata["fulfillment_target_expiry_ms"] = metadata_to_store[
                    "fulfillment_target_expiry_ms"
                ]
            return True
    except sqlite3.Error as e:
        logging.error(
            "Failed to persist processing metadata for transaction %s: %s",
            payment_id,
            e,
        )
        return False


def commit_global_payment_entitlement(
    payment_id: str,
    metadata: dict,
    successful_hosts: list[str],
    target_hosts: list[str],
) -> bool:
    """Persist paid access despite panel outages; scheduler applies DB state later.

    At least one panel key must already have been issued and persisted. Existing
    keys on deferred hosts store the desired expiry, never a fabricated client.
    Missing hosts are handled by global auto-provisioning using these same dates.
    """
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute("BEGIN IMMEDIATE")
            stored = _owned_processing_metadata(
                conn, payment_id, metadata.get("processing_attempt_id")
            )
            if (stored is None
                    or not _processing_fulfillment_is_allowed(conn, payment_id, stored)
                    or stored.get("host_name") != "ALL"
                    or stored.get("service_type", "xui") != "xui"):
                return False
            user_id = int(stored["user_id"])
            plan_id = int(stored["plan_id"])
            target_ms = int(stored["fulfillment_target_expiry_ms"])
            if target_ms <= 0 or target_ms != int(metadata.get("fulfillment_target_expiry_ms") or 0):
                return False
            targets = set(target_hosts)
            successful = set(successful_hosts)
            if not successful or not successful <= targets:
                return False
            keys = conn.execute(
                "SELECT key_id, host_name, expiry_date FROM vpn_keys "
                "WHERE user_id = ? AND service_type = 'xui'", (user_id,)
            ).fetchall()
            issued = {
                host for _, host, expiry in keys
                if (dt := time_utils.parse_iso_to_msk(expiry))
                and time_utils.get_timestamp_ms(dt) >= target_ms
            }
            if not successful <= issued:
                return False
            # A resumed payment can be older than a later renewal. Keep the
            # later local term as one deadline across all of the target hosts.
            if not stored.get("fulfillment_target_corrected_at"):
                target_ms = max(
                    [target_ms] + [
                        time_utils.get_timestamp_ms(current)
                        for _, host, expiry in keys
                        if host in targets
                        and (current := time_utils.parse_iso_to_msk(expiry))
                    ]
                )
            target_date = time_utils.from_timestamp_ms(target_ms)
            for key_id, host, _ in keys:
                if host not in targets:
                    continue
                conn.execute(
                    "UPDATE vpn_keys SET expiry_date = ?, plan_id = ? WHERE key_id = ?",
                    (target_date.isoformat(sep=" "), plan_id, key_id),
                )
            stored["fulfillment_deferred_hosts"] = sorted(targets - successful)
            stored["fulfillment_entitlement_committed_at"] = _now_iso()
            conn.execute(
                "UPDATE transactions SET metadata = ? WHERE payment_id = ?",
                (json.dumps(stored), payment_id),
            )
            conn.commit()
            metadata.update(stored)
            return True
    except (sqlite3.Error, ValueError, TypeError, KeyError, OverflowError):
        logger.exception("Failed to persist global paid entitlement")
        return False


def recover_stale_processing_transactions(
    older_than_minutes: int = 15,
) -> int:
    """Return interrupted provider-confirmed fulfillments to the retry queue.

    Payment fulfillment persists an absolute target before touching a panel, so
    global and single-host XUI/MTG purchases can all be resumed safely.
    """
    # Flag acquisition/release uses this same owner-lock -> SQLite order.
    # Keep the active-owner decision and CAS transition in one critical section.
    # This protects workers already registered here; existing durable attempt
    # fencing remains responsible for a late worker which has not registered yet.
    with _pending_payment_owners_lock:
        return _recover_stale_processing_transactions_locked(older_than_minutes)


def _processing_user_active_locked(row) -> bool:
    try:
        user_id = int(row["user_id"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    # Another live order for this user is also a reason to postpone recovery.
    # Membership matters: None is a real legacy owner, not an absent record.
    return user_id in _pending_payment_owners


def _processing_started_at(metadata, row):
    # Diagnostic metadata is untrusted: do not send a malformed date or payload
    # into the general date parser, which logs its input on parsing failures.
    for value in (metadata.get("processing_started_at"), row["created_date"]):
        if not isinstance(value, str):
            continue
        try:
            started = datetime.fromisoformat(value)
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            return time_utils.to_msk(started)
        except (ValueError, TypeError, OverflowError):
            continue
    return None


def _valid_recovery_target(metadata) -> bool:
    target = metadata.get("fulfillment_target_expiry_ms")
    if isinstance(target, bool):
        return False
    # The writer saves integer milliseconds. Digit-only historical strings are
    # safe without coercing floats, booleans, exponents or malformed targets.
    if not (isinstance(target, int) or (
            isinstance(target, str) and target.isascii() and target.isdigit())):
        return False
    try:
        return 0 < int(target) <= 253402300799999
    except (ValueError, TypeError, OverflowError):
        return False


def get_expired_vpn_order_dates(
    user_ids: list[int], now: datetime
) -> dict[int, datetime]:
    """Read display dates from the latest completed VPN orders for a user page."""
    if not user_ids:
        return {}
    placeholders = ",".join("?" for _ in user_ids)
    try:
        with sqlite3.connect(DB_FILE) as conn:
            orders = conn.execute(
                f"""
                SELECT user_id, metadata, created_date
                FROM transactions
                WHERE user_id IN ({placeholders})
                  AND status = 'paid' AND amount_rub > 0
                ORDER BY user_id, julianday(COALESCE(paid_date, created_date)) DESC,
                         transaction_id DESC
                """,
                user_ids,
            ).fetchall()
    except sqlite3.Error:
        logger.exception("Failed to read VPN order expiry dates")
        return {}

    dates = {}
    seen_vpn_orders = set()
    now_ms = time_utils.get_timestamp_ms(now)
    for user_id, payload, created_date in orders:
        if user_id in seen_vpn_orders:
            continue
        try:
            metadata = json.loads(payload or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(metadata, dict):
            continue
        service = metadata.get("service_type")
        if service != "xui" and not (service is None and metadata.get("host_name") == "ALL"):
            continue
        seen_vpn_orders.add(user_id)
        if not _valid_recovery_target(metadata):
            continue
        created = time_utils.parse_iso_to_msk(created_date)
        expiry_ms = int(metadata["fulfillment_target_expiry_ms"])
        if created and time_utils.get_timestamp_ms(created) <= expiry_ms <= now_ms:
            dates[user_id] = time_utils.from_timestamp_ms(expiry_ms)
    return dates


def _recover_stale_processing_transactions_locked(older_than_minutes: int) -> int:
    cutoff = time_utils.get_msk_now() - timedelta(
        minutes=max(5, int(older_than_minutes))
    )
    recovered = 0
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT payment_id, user_id, metadata, created_date
                FROM transactions
                WHERE status = 'processing'
                  AND metadata IS NOT NULL
                  AND metadata != ''
                """
            )
            for row in cursor.fetchall():
                try:
                    metadata = json.loads(row["metadata"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(metadata, dict):
                    continue
                if not metadata.get("provider_payment_id"):
                    continue
                if not _valid_recovery_target(metadata):
                    continue
                if _processing_user_active_locked(row):
                    continue

                started_at = _processing_started_at(metadata, row)
                if not started_at or started_at > cutoff:
                    continue

                metadata["recovered_from_interrupted_processing_at"] = (
                    time_utils.get_msk_now().isoformat()
                )
                cursor.execute(
                    """
                    UPDATE transactions
                    SET status = 'pending', metadata = ?
                    WHERE payment_id = ? AND status = 'processing'
                      AND metadata = ?
                    """,
                    (json.dumps(metadata), row["payment_id"], row["metadata"]),
                )
                recovered += cursor.rowcount
            conn.commit()
        return recovered
    except sqlite3.Error as e:
        logging.error("Failed to recover stale processing transactions: %s", e)
        return 0


def get_payment_recovery_diagnostics(older_than_minutes: int = 15) -> dict:
    """Read-only operational counts, never identities or authorization to retry.

    A recoverable count means the existing stale-recovery shape is present, not
    that payment confirmation/fulfillment gates can be skipped. Malformed and
    pre-target orders remain untouched for manual/provider reconciliation.
    """
    counts = {"stale_active": 0, "stale_recoverable": 0,
              "stale_manual_review": 0, "invalid_processing_state": 0,
              "stale_confirmed_yookassa": 0, "oldest_confirmed_yookassa_seconds": 0}
    now = time_utils.get_msk_now()
    cutoff = now - timedelta(minutes=max(5, int(older_than_minutes)))
    try:
        # Keep the same lock order as recovery and user-flag acquisition.
        with _pending_payment_owners_lock:
            with sqlite3.connect(Path(DB_FILE).resolve().as_uri() + "?mode=ro", uri=True) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute("SELECT user_id, metadata, created_date FROM transactions WHERE status='processing'").fetchall()
                confirmed = conn.execute(
                    """SELECT payment_id, payment_method, amount_rub, amount_currency,
                              currency_name, metadata
                       FROM transactions
                       WHERE status='pending' AND payment_method='YooKassa'
                         AND metadata LIKE '%"fulfillment_yookassa_confirmed_at"%'"""
                ).fetchall()
            for row in rows:
                try:
                    metadata = json.loads(row["metadata"] or "{}")
                except (TypeError, ValueError):
                    metadata = None
                if not isinstance(metadata, dict):
                    counts["invalid_processing_state"] += 1
                    continue
                started = _processing_started_at(metadata, row)
                if not started:
                    counts["invalid_processing_state"] += 1
                    continue
                if started > cutoff:
                    continue
                if _processing_user_active_locked(row):
                    counts["stale_active"] += 1
                elif metadata.get("provider_payment_id") and _valid_recovery_target(metadata):
                    counts["stale_recoverable"] += 1
                else:
                    counts["stale_manual_review"] += 1
        for row in confirmed:
            try:
                metadata = json.loads(row["metadata"])
            except (TypeError, ValueError):
                continue
            if not isinstance(metadata, dict) or not _paid_retry_is_confirmed(dict(row), metadata):
                continue
            verified_at = time_utils.parse_iso_to_msk(metadata["fulfillment_yookassa_confirmed_at"])
            if verified_at is None:
                continue
            age = int((now - verified_at).total_seconds())
            counts["oldest_confirmed_yookassa_seconds"] = max(
                age, counts["oldest_confirmed_yookassa_seconds"]
            )
            if verified_at < cutoff:
                counts["stale_confirmed_yookassa"] += 1
        return counts
    except sqlite3.Error:
        logger.error("Payment recovery diagnostics unavailable")
        return {**counts, "unavailable": True}


def recover_pre_fulfillment_yookassa_on_startup() -> int:
    """Recover new YooKassa orders before starting any payment workers.

    Only call at single-process application startup after the previous process
    has stopped. A different instance id alone is not proof that it has stopped.
    Legacy orders without an original protocol marker remain untouched.
    """
    recovered = 0
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT payment_id, metadata
                FROM transactions
                WHERE status = 'processing' AND payment_method = 'YooKassa'
                """
            )
            for row in cursor.fetchall():
                try:
                    metadata = json.loads(row["metadata"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(metadata, dict):
                    continue
                version = metadata.get("fulfillment_protocol_version")
                owner = metadata.get("processing_instance_id")
                if (
                    type(version) is not int
                    or version != 1
                    or not isinstance(owner, str)
                    or len(owner) != 32
                    or any(ch not in "0123456789abcdef" for ch in owner)
                    or owner == _PAYMENT_PROCESS_INSTANCE_ID
                    or metadata.get("payment_method") != "YooKassa"
                    or metadata.get("provider_payment_id") != row["payment_id"]
                    or metadata.get("service_type") not in ("xui", "mtg")
                    or "fulfillment_target_expiry_ms" in metadata
                    or metadata.get("accounting_applied")
                ):
                    continue
                # Only the protocol marker and a Telegram status notification
                # are possible before the target is durably saved.
                if any(
                    key.startswith("fulfillment_")
                    and key not in {
                        "fulfillment_protocol_version",
                        "fulfillment_status_message_sent_at",
                    }
                    for key in metadata
                ):
                    continue
                metadata["recovered_from_interrupted_processing_at"] = _now_iso()
                cursor.execute(
                    """
                    UPDATE transactions SET status = 'pending', metadata = ?
                    WHERE payment_id = ? AND status = 'processing'
                      AND metadata = ?
                    """,
                    (json.dumps(metadata), row["payment_id"], row["metadata"]),
                )
                recovered += cursor.rowcount
            conn.commit()
        return recovered
    except sqlite3.Error as e:
        logger.error("Failed to recover early YooKassa orders at startup: %s", e)
        return 0


def recover_stale_global_processing_transactions(
    older_than_minutes: int = 15,
) -> int:
    """Backward-compatible alias for the generalized recovery routine."""
    return recover_stale_processing_transactions(older_than_minutes)


def apply_payment_accounting_once(
    payment_id: str,
    user_id: int,
    amount_rub: float,
    months: int,
    referrer_id: int | None,
    referral_reward: float,
    metadata: dict,
) -> bool | None:
    """True: applied now; False: already applied; None: caller cannot proceed."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            stored_metadata = _owned_processing_metadata(
                conn, payment_id, metadata.get("processing_attempt_id")
            )
            if stored_metadata is None:
                conn.rollback()
                return None
            if not _processing_fulfillment_is_allowed(conn, payment_id, stored_metadata):
                return None
            if stored_metadata.get("accounting_applied"):
                metadata["accounting_applied"] = True
                conn.rollback()
                return False

            cursor.execute(
                """
                UPDATE users
                SET total_spent = total_spent + ?,
                    total_months = total_months + ?
                WHERE telegram_id = ?
                """,
                (float(amount_rub), int(months), int(user_id)),
            )
            if referrer_id and float(referral_reward) > 0:
                cursor.execute(
                    """
                    UPDATE users
                    SET referral_balance = referral_balance + ?,
                        referral_balance_all = referral_balance_all + ?
                    WHERE telegram_id = ?
                    """,
                    (
                        float(referral_reward),
                        float(referral_reward),
                        int(referrer_id),
                    ),
                )

            metadata["accounting_applied"] = True
            if "payment_confirmation_verified" in stored_metadata:
                metadata["payment_confirmation_verified"] = stored_metadata[
                    "payment_confirmation_verified"
                ]
            else:
                metadata.pop("payment_confirmation_verified", None)
            _preserve_cryptobot_binding(stored_metadata, metadata)
            stored_metadata.update(metadata)
            cursor.execute(
                """
                UPDATE transactions
                SET metadata = ?
                WHERE payment_id = ? AND status = 'processing'
                """,
                (json.dumps(stored_metadata), payment_id),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return None
            conn.commit()
            return True
    except sqlite3.Error as e:
        logging.error(
            "Failed to apply accounting for payment %s: %s", payment_id, e
        )
        return None


def finalize_reserved_transaction(
    payment_id: str,
    *,
    success: bool,
    metadata: dict | None = None,
    payment_method: str | None = None,
    amount_currency: float | int | None = None,
    currency_name: str | None = None,
    expected_attempt_id: str | None = None,
) -> bool:
    """
    Complete a reserved transaction.
    success=True  -> processing -> paid
    success=False -> processing -> pending
    """
    target_status = "paid" if success else "pending"
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if metadata is not None:
                metadata_attempt_id = metadata.get("processing_attempt_id")
                if (
                    expected_attempt_id is not None
                    and expected_attempt_id != metadata_attempt_id
                ):
                    return False
                expected_attempt_id = metadata_attempt_id
            stored = _owned_processing_metadata(conn, payment_id, expected_attempt_id)
            if stored is None:
                return False
            if success and not _processing_fulfillment_is_allowed(conn, payment_id, stored):
                return False
            metadata_to_store = None
            if metadata is not None:
                metadata_to_store = dict(metadata)
                _preserve_cryptobot_binding(stored, metadata_to_store)
                if "payment_confirmation_verified" not in stored:
                    metadata_to_store.pop("payment_confirmation_verified", None)
                for key, value in stored.items():
                    if key.startswith("fulfillment_") or key in {
                        "accounting_applied",
                        "payment_confirmation_verified",
                    }:
                        metadata_to_store[key] = value
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE transactions
                SET status = ?,
                    metadata = COALESCE(?, metadata),
                    payment_method = COALESCE(?, payment_method),
                    amount_currency = COALESCE(?, amount_currency),
                    currency_name = COALESCE(?, currency_name),
                    paid_date = CASE
                        WHEN ? = 'paid' THEN COALESCE(paid_date, ?)
                        ELSE paid_date
                    END
                WHERE payment_id = ? AND status = 'processing'
                """,
                (
                    target_status,
                    json.dumps(metadata_to_store) if metadata_to_store is not None else None,
                    payment_method,
                    amount_currency,
                    currency_name,
                    target_status,
                    time_utils.get_msk_now(),
                    payment_id,
                ),
            )
            conn.commit()
            return cursor.rowcount == 1
    except sqlite3.Error as e:
        logging.error(
            "Failed to finalize reserved transaction %s with status %s: %s",
            payment_id,
            target_status,
            e,
        )
        return False


def mark_pending_transaction_status(
    payment_id: str,
    status: str,
    *,
    metadata: dict | None = None,
    payment_method: str | None = None,
    amount_currency: float | int | None = None,
    currency_name: str | None = None,
) -> bool:
    """Move a still-pending transaction to a terminal provider-confirmed status."""
    if status not in {"canceled", "failed", "expired"}:
        logging.error(
            "Refusing to mark pending transaction %s as %s", payment_id, status
        )
        return False
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE transactions
                SET status = ?,
                    metadata = COALESCE(?, metadata),
                    payment_method = COALESCE(?, payment_method),
                    amount_currency = COALESCE(?, amount_currency),
                    currency_name = COALESCE(?, currency_name)
                WHERE payment_id = ? AND status = 'pending'
                """,
                (
                    status,
                    json.dumps(metadata) if metadata is not None else None,
                    payment_method,
                    amount_currency,
                    currency_name,
                    payment_id,
                ),
            )
            conn.commit()
            return cursor.rowcount == 1
    except sqlite3.Error as e:
        logging.error(
            "Failed to mark pending transaction %s as %s: %s",
            payment_id,
            status,
            e,
        )
        return False


def get_cryptobot_expiration_candidates(limit: int = 20) -> dict[int, str]:
    """Return previously bound discounted invoices after their normal lifetime."""
    cutoff = _local_datetime_text(time_utils.get_msk_now() - timedelta(hours=1))
    try:
        with sqlite3.connect(DB_FILE) as conn:
            rows = conn.execute(
                """
                SELECT payment_id, metadata FROM transactions
                WHERE status = 'pending' AND substr(created_date, 1, 19) <= ?
                  AND CASE WHEN json_valid(metadata)
                    THEN lower(json_extract(metadata, '$.payment_method')) = 'cryptobot'
                      AND json_extract(metadata, '$.referral_discount_applied') = 1
                    ELSE 0 END
                ORDER BY transaction_id
                """,
                (cutoff,),
            )
            candidates = {}
            for payment_id, raw in rows:
                metadata = json.loads(raw)
                identity = _cryptobot_identity(metadata.get("cryptobot_invoice_id"))
                if (
                    identity and identity.isascii() and identity.isdecimal()
                    and metadata.get("cryptobot_binding_state") == "bound"
                    and not metadata.get("payment_confirmation_verified")
                    and not _valid_recovery_target(metadata)
                ):
                    candidates[int(identity)] = payment_id
                    if len(candidates) >= limit:
                        break
            return candidates
    except (sqlite3.Error, ValueError, TypeError):
        logger.exception("Could not load discounted CryptoBot invoices")
        return {}


def expire_confirmed_cryptobot_invoice(payment_id: str, invoice_id: int) -> bool:
    """Only release an invoice that is still bound, unpaid and unclaimed."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM transactions WHERE payment_id = ? AND status = 'pending'",
                (payment_id,),
            ).fetchone()
            if row is None:
                return False
            metadata = json.loads(row["metadata"] or "{}")
            if (
                not isinstance(metadata, dict)
                or _cryptobot_identity(metadata.get("cryptobot_invoice_id")) != str(invoice_id)
                or _cryptobot_binding_state(row, metadata, invoice_id) != "match"
                or _cryptobot_invoice_used_elsewhere(conn, payment_id, invoice_id)
                or metadata.get("payment_confirmation_verified")
                or _valid_recovery_target(metadata)
            ):
                return False
            metadata["cryptobot_expiration_confirmed"] = True
            cursor = conn.execute(
                "UPDATE transactions SET status = 'expired', metadata = ? WHERE payment_id = ?",
                (json.dumps(metadata), payment_id),
            )
            return cursor.rowcount == 1
    except (sqlite3.Error, ValueError, TypeError):
        logger.exception("Could not record confirmed CryptoBot expiry")
        return False


def expire_stale_unpaid_stars_transactions(older_than_hours: int = 48) -> int:
    """Mark old unpaid Telegram Stars invoices as expired while preserving history."""
    try:
        cutoff = time_utils.get_msk_now() - timedelta(hours=max(1, older_than_hours))
        expired_count = 0

        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT payment_id, metadata, created_date
                FROM transactions
                WHERE status = 'pending'
                  AND metadata IS NOT NULL
                  AND metadata != ''
                  AND (
                    payment_method = 'Telegram Stars'
                    OR metadata LIKE '%"payment_method": "Telegram Stars"%'
                    OR metadata LIKE '%"payment_method":"Telegram Stars"%'
                  )
                ORDER BY created_date ASC
                """
            )
            candidates = cursor.fetchall()

            for row in candidates:
                try:
                    metadata = json.loads(row["metadata"] or "{}")
                except json.JSONDecodeError:
                    continue

                if (
                    str(metadata.get("payment_method") or "").lower()
                    != "telegram stars"
                ):
                    continue
                if metadata.get("provider_payment_id") or metadata.get(
                    "telegram_payment_charge_id"
                ):
                    continue

                created_at = time_utils.parse_iso_to_msk(row["created_date"])
                if not created_at or created_at > cutoff:
                    continue

                metadata["expired_reason"] = "unpaid_telegram_stars_invoice"
                metadata["expired_at"] = time_utils.get_msk_now().isoformat()
                cursor.execute(
                    """
                    UPDATE transactions
                    SET status = 'expired',
                        payment_method = COALESCE(payment_method, 'Telegram Stars'),
                        metadata = ?
                    WHERE payment_id = ? AND status = 'pending'
                    """,
                    (json.dumps(metadata), row["payment_id"]),
                )
                expired_count += cursor.rowcount

            conn.commit()
            return expired_count
    except sqlite3.Error as e:
        logging.error(
            "Failed to expire stale unpaid Telegram Stars transactions: %s", e
        )
        return 0


def get_pending_yookassa_transactions(
    limit: int = 100, *, after: tuple[str, str] | None = None,
) -> list[dict]:
    transactions: list[dict] = []
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT *
                FROM transactions
                WHERE status = 'pending'
                  AND metadata IS NOT NULL
                  AND metadata != ''
                  AND (
                    payment_method = 'YooKassa'
                    OR metadata LIKE '%"payment_method": "YooKassa"%'
                    OR metadata LIKE '%"payment_method":"YooKassa"%'
                  )
                  AND (? IS NULL OR (COALESCE(created_date, ''), payment_id) > (?, ?))
                ORDER BY COALESCE(created_date, ''), payment_id
                """,
                (after[0], *after) if after is not None else (None, None, None),
            )
            for row in cursor:
                item = dict(row)
                try:
                    metadata = json.loads(item.get("metadata") or "{}")
                except json.JSONDecodeError:
                    continue
                if not isinstance(metadata, dict) or str(metadata.get("payment_method") or item.get("payment_method") or "").lower() != "yookassa":
                    continue
                item["metadata_dict"] = metadata
                item["confirmation_verified"] = _paid_retry_is_confirmed(item, metadata)
                transactions.append(item)
                if len(transactions) >= limit:
                    break
    except sqlite3.Error as e:
        logging.error(f"Failed to get pending YooKassa transactions: {e}")
    return transactions


def get_pending_paid_retry_transactions(limit: int = 100) -> list[dict]:
    """Return paid provider transactions that are pending only because fulfillment failed."""
    transactions: list[dict] = []
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT *
                FROM transactions
                WHERE status = 'pending'
                  AND metadata IS NOT NULL
                  AND metadata != ''
                  AND (
                    metadata LIKE '%"provider_payment_id":%'
                    OR metadata LIKE '%"provider_payment_id"%'
                  )
                ORDER BY created_date DESC
                """,
            )
            for row in cursor.fetchall():
                item = dict(row)
                try:
                    metadata = json.loads(item.get("metadata") or "{}")
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(metadata, dict):
                    continue
                method = str(metadata.get("payment_method") or "").lower()
                if method not in {"telegram stars", "cryptobot"}:
                    continue
                if not metadata.get("provider_payment_id"):
                    continue
                if not _paid_retry_is_confirmed(item, metadata):
                    continue
                if (method == "cryptobot" and metadata.get("cryptobot_invoice_id")
                        and _cryptobot_invoice_used_elsewhere(conn, item["payment_id"], metadata["cryptobot_invoice_id"])):
                    continue
                item["metadata_dict"] = metadata
                transactions.append(item)
                if len(transactions) >= limit:
                    break
    except sqlite3.Error as e:
        logging.error(f"Failed to get pending paid retry transactions: {e}")
    return transactions


def set_webhook_processed(provider: str, external_id: str) -> None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT OR IGNORE INTO processed_webhooks (provider, external_id)
                VALUES (?, ?)
                """,
                (provider, external_id),
            )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(
            f"Failed to set processed webhook marker for {provider}:{external_id}: {e}"
        )


def log_transaction(
    username: str,
    transaction_id: str | None,
    payment_id: str | None,
    user_id: int,
    status: str,
    amount_rub: float,
    amount_currency: float | None,
    currency_name: str | None,
    payment_method: str,
    metadata: str,
):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """INSERT INTO transactions
                   (username, transaction_id, payment_id, user_id, status, amount_rub, amount_currency, currency_name, payment_method, metadata, created_date, paid_date)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    username,
                    transaction_id,
                    payment_id,
                    user_id,
                    status,
                    amount_rub,
                    amount_currency,
                    currency_name,
                    payment_method,
                    metadata,
                    time_utils.get_msk_now(),
                    time_utils.get_msk_now() if status == "paid" else None,
                ),
            )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(f"Failed to log transaction for user {user_id}: {e}")


def get_paginated_transactions(
    page: int = 1, per_page: int = 15
) -> tuple[list[dict], int]:
    offset = (page - 1) * per_page
    transactions = []
    total = 0
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            cursor.execute("SELECT COUNT(*) FROM transactions")
            total = cursor.fetchone()[0]

            query = (
                "SELECT * FROM transactions "
                "ORDER BY COALESCE(paid_date, created_date) DESC LIMIT ? OFFSET ?"
            )
            cursor.execute(query, (per_page, offset))

            for row in cursor.fetchall():
                transaction_dict = dict(row)

                metadata_str = transaction_dict.get("metadata")
                if metadata_str:
                    try:
                        metadata = json.loads(metadata_str)
                        transaction_dict["host_name"] = metadata.get("host_name", "N/A")
                        transaction_dict["plan_name"] = metadata.get("plan_name", "N/A")
                    except json.JSONDecodeError:
                        transaction_dict["host_name"] = "Error"
                        transaction_dict["plan_name"] = "Error"
                else:
                    transaction_dict["host_name"] = "N/A"
                    transaction_dict["plan_name"] = "N/A"

                try:
                    expiry_query = (
                        "SELECT MAX(expiry_date) FROM vpn_keys WHERE user_id = ?"
                    )
                    expiry_params = [transaction_dict.get("user_id")]
                    host_name = transaction_dict.get("host_name")
                    if host_name and host_name not in ("N/A", "Error"):
                        expiry_query += " AND host_name = ?"
                        expiry_params.append(host_name)

                    cursor.execute(expiry_query, tuple(expiry_params))
                    transaction_dict["subscription_expires_at"] = cursor.fetchone()[0]
                except sqlite3.Error:
                    transaction_dict["subscription_expires_at"] = None

                transactions.append(transaction_dict)

    except sqlite3.Error as e:
        logging.error(f"Failed to get paginated transactions: {e}")

    return transactions, total


def set_trial_used(telegram_id: int):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET trial_used = 1 WHERE telegram_id = ?", (telegram_id,)
            )
            conn.commit()
            logging.info(f"Trial period marked as used for user {telegram_id}.")
    except sqlite3.Error as e:
        logging.error(f"Failed to set trial used for user {telegram_id}: {e}")


def claim_trial_if_unused(telegram_id: int) -> bool:
    """Atomically mark a user's trial as used if it has not been used yet."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE users
                SET trial_used = 1
                WHERE telegram_id = ?
                  AND COALESCE(trial_used, 0) = 0
                """,
                (telegram_id,),
            )
            conn.commit()
            return cursor.rowcount == 1
    except sqlite3.Error as e:
        logging.error(f"Failed to claim trial for user {telegram_id}: {e}")
        return False


def release_trial_claim(telegram_id: int) -> bool:
    """Undo a trial claim when provisioning failed before any access was issued."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET trial_used = 0 WHERE telegram_id = ?",
                (telegram_id,),
            )
            conn.commit()
            return cursor.rowcount == 1
    except sqlite3.Error as e:
        logging.error(f"Failed to release trial claim for user {telegram_id}: {e}")
        return False


def add_new_key(
    user_id: int,
    host_name: str,
    xui_client_uuid: str,
    key_email: str,
    expiry_timestamp_ms: int,
    connection_string: str = None,
    plan_id: int = 0,
    service_type: str = "xui",
):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            expiry_date = time_utils.from_timestamp_ms(expiry_timestamp_ms)
            created_date = time_utils.get_msk_now()
            cursor.execute(
                "INSERT INTO vpn_keys (user_id, host_name, xui_client_uuid, key_email, expiry_date, created_date, connection_string, plan_id, service_type) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    user_id,
                    host_name,
                    xui_client_uuid,
                    key_email,
                    expiry_date,
                    created_date,
                    connection_string,
                    plan_id,
                    service_type,
                ),
            )
            new_key_id = cursor.lastrowid

            # Ensure key is removed from missing list if it was there
            cursor.execute(
                "DELETE FROM vpn_keys_missing WHERE key_email = ?", (key_email,)
            )

            conn.commit()
            return new_key_id
    except sqlite3.IntegrityError as e:
        message = str(e)
        if "UNIQUE constraint failed: vpn_keys.key_email" in message:
            existing_key = get_key_by_email(key_email)
            if existing_key:
                # Key already exists: update it instead of failing
                updated = merge_provisioned_key_by_email(
                    key_email=key_email,
                    host_name=host_name,
                    xui_client_uuid=xui_client_uuid,
                    expiry_timestamp_ms=expiry_timestamp_ms,
                    connection_string=connection_string,
                    plan_id=plan_id,
                )
                if updated:
                    return existing_key.get("key_id")
            logging.warning(
                f"Key '{key_email}' already exists but could not be updated."
            )
            return None
        if (
            "idx_vpn_keys_user_host_paid_unique" in message
            or "UNIQUE constraint failed: vpn_keys.user_id, vpn_keys.service_type, vpn_keys.host_name"
            in message
        ):
            try:
                with sqlite3.connect(DB_FILE) as conn:
                    conn.row_factory = sqlite3.Row
                    cursor = conn.cursor()
                    cursor.execute(
                        "SELECT key_id, key_email FROM vpn_keys WHERE user_id = ? AND service_type = ? AND host_name = ? AND plan_id > 0 ORDER BY key_id DESC LIMIT 1",
                        (user_id, service_type, host_name),
                    )
                    existing = cursor.fetchone()
                if existing:
                    updated = merge_provisioned_key_by_email(
                        key_email=existing["key_email"],
                        host_name=host_name,
                        xui_client_uuid=xui_client_uuid,
                        expiry_timestamp_ms=expiry_timestamp_ms,
                        connection_string=connection_string,
                        plan_id=plan_id,
                    )
                    if updated:
                        logging.warning(
                            "Paid key duplicate prevented by unique index for user=%s host=%s. "
                            "Updated existing key_id=%s instead.",
                            user_id,
                            host_name,
                            existing["key_id"],
                        )
                        return existing["key_id"]
            except sqlite3.Error as inner_error:
                logging.error(
                    f"Failed to recover from paid-key duplicate for user {user_id}: {inner_error}"
                )
            return None
        logging.error(f"Failed to add new key for user {user_id}: {e}")
        return None
    except sqlite3.Error as e:
        logging.error(f"Failed to add new key for user {user_id}: {e}")
        return None


def merge_provisioned_key_by_email(
    key_email: str,
    host_name: str,
    xui_client_uuid: str,
    expiry_timestamp_ms: int,
    connection_string: str | None = None,
    plan_id: int = 0,
):
    """Persist an insert race without undoing a newer grant or client identity.

    Explicit admin shortening uses update_key_info, not this insert/repair path.
    Read and merge under one SQLite write transaction, including trial markers.
    """
    try:
        with sqlite3.connect(DB_FILE, timeout=30) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute(
                "SELECT * FROM vpn_keys WHERE key_email = ?", (key_email,)
            ).fetchone()
            if not old:
                return False
            if (
                old["host_name"] != host_name
                or old["xui_client_uuid"] != xui_client_uuid
            ):
                logging.error(
                    "Provisioning conflict has a different identity; existing key retained."
                )
                return False
            old_expiry = time_utils.parse_iso_to_msk(old["expiry_date"])
            if not old_expiry:
                return False
            old_ms = time_utils.get_timestamp_ms(old_expiry)
            target_ms = max(old_ms, int(expiry_timestamp_ms))
            old_plan = int(old["plan_id"] or 0)
            incoming_plan = int(plan_id or 0)
            # A late trial must never demote an already assigned tariff.
            target_plan = old_plan if old_plan > 0 else incoming_plan
            if target_ms != old_ms or target_plan != old_plan:
                conn.execute(
                    "UPDATE vpn_keys SET expiry_date = ?, plan_id = ? WHERE key_id = ?",
                    (
                        time_utils.from_timestamp_ms(target_ms),
                        target_plan,
                        old["key_id"],
                    ),
                )
            conn.execute(
                "DELETE FROM vpn_keys_missing WHERE key_email = ?", (key_email,)
            )
            conn.commit()
            return True
    except (sqlite3.Error, TypeError, ValueError) as e:
        logging.error("Failed to merge provisioned key: %s", e)
        return False


def update_key_by_email(
    key_email: str,
    host_name: str,
    xui_client_uuid: str,
    expiry_timestamp_ms: int,
    connection_string: str | None = None,
    plan_id: int = 0,
):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            expiry_date = time_utils.from_timestamp_ms(expiry_timestamp_ms)
            if connection_string:
                cursor.execute(
                    "UPDATE vpn_keys SET host_name = ?, xui_client_uuid = ?, expiry_date = ?, connection_string = ?, plan_id = ? WHERE key_email = ?",
                    (
                        host_name,
                        xui_client_uuid,
                        expiry_date,
                        connection_string,
                        plan_id,
                        key_email,
                    ),
                )
            else:
                cursor.execute(
                    "UPDATE vpn_keys SET host_name = ?, xui_client_uuid = ?, expiry_date = ?, plan_id = ? WHERE key_email = ?",
                    (host_name, xui_client_uuid, expiry_date, plan_id, key_email),
                )
            updated_count = cursor.rowcount
            if updated_count != 1:
                return False
            cursor.execute(
                "DELETE FROM vpn_keys_missing WHERE key_email = ?", (key_email,)
            )
            conn.commit()
            return updated_count == 1
    except sqlite3.Error as e:
        logging.error(f"Failed to update key by email {key_email}: {e}")
        return False


def mark_key_missing(key_email: str, first_seen: str, host_name: str | None = None):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR IGNORE INTO vpn_keys_missing (key_email, host_name, first_seen) VALUES (?, ?, ?)",
                (key_email, host_name, first_seen),
            )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(f"Failed to mark key missing {key_email}: {e}")


def get_missing_keys():
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM vpn_keys_missing")
            return [dict(r) for r in cursor.fetchall()]
    except sqlite3.Error as e:
        logging.error(f"Failed to get missing keys: {e}")
        return []


def purge_missing_key(key_email: str):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM vpn_keys_missing WHERE key_email = ?", (key_email,)
            )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(f"Failed to purge missing key {key_email}: {e}")


def get_user_keys(user_id: int):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM vpn_keys WHERE user_id = ? ORDER BY key_id", (user_id,)
            )
            keys = cursor.fetchall()
            return [dict(key) for key in keys]
    except sqlite3.Error as e:
        logging.error(f"Failed to get keys for user {user_id}: {e}")
        return []


def get_key_by_id(key_id: int):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM vpn_keys WHERE key_id = ?", (key_id,))
            key_data = cursor.fetchone()
            return dict(key_data) if key_data else None
    except sqlite3.Error as e:
        logging.error(f"Failed to get key by ID {key_id}: {e}")
        return None


def get_key_by_email(key_email: str, *, host_name: str | None = None):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            if host_name is None:
                cursor.execute("SELECT * FROM vpn_keys WHERE key_email = ?", (key_email,))
            else:
                cursor.execute(
                    "SELECT * FROM vpn_keys WHERE host_name = ? AND key_email = ?",
                    (host_name, key_email),
                )
            key_data = cursor.fetchone()
            return dict(key_data) if key_data else None
    except sqlite3.Error as e:
        logging.error(f"Failed to get key by email {key_email}: {e}")
        return None


def get_user_paid_keys(user_id: int):
    """Get only paid keys for user (plan_id > 0)"""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM vpn_keys WHERE user_id = ? AND plan_id > 0 ORDER BY key_id",
                (user_id,),
            )
            keys = cursor.fetchall()
            return [dict(key) for key in keys]
    except sqlite3.Error as e:
        logging.error(f"Failed to get paid keys for user {user_id}: {e}")
        return []


def get_user_trial_keys(user_id: int):
    """Get only trial keys for user (plan_id = 0)"""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM vpn_keys WHERE user_id = ? AND plan_id = 0 ORDER BY key_id",
                (user_id,),
            )
            keys = cursor.fetchall()
            return [dict(key) for key in keys]
    except sqlite3.Error as e:
        logging.error(f"Failed to get trial keys for user {user_id}: {e}")
        return []


def set_xui_keys_expiry(user_id: int, key_ids: list[int], expiry_ms: int) -> bool:
    """Persist one exact deadline for keys bound to the same VPN operation."""
    if not key_ids:
        return True
    try:
        expiry = time_utils.from_timestamp_ms(expiry_ms)
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.executemany(
                """UPDATE vpn_keys SET expiry_date = ?
                WHERE key_id = ? AND user_id = ? AND service_type = 'xui'""",
                [(expiry, key_id, user_id) for key_id in key_ids],
            )
            if cursor.rowcount != len(key_ids):
                conn.rollback()
                return False
            return True
    except (sqlite3.Error, ValueError, OverflowError) as error:
        logger.error("Could not save common VPN expiry (%s).", type(error).__name__)
        return False


def update_key_info(
    key_id: int,
    expiry_date: datetime,
    connection_string: str | None = None,
    xui_client_uuid: str | None = None,
) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            fields = ["expiry_date = ?"]
            values: list = [expiry_date]
            if connection_string:
                fields.append("connection_string = ?")
                values.append(connection_string)
            if xui_client_uuid:
                fields.append("xui_client_uuid = ?")
                values.append(xui_client_uuid)
            values.append(key_id)
            cursor.execute(
                f"UPDATE vpn_keys SET {', '.join(fields)} WHERE key_id = ?",
                tuple(values),
            )
            conn.commit()
            return cursor.rowcount == 1
    except sqlite3.Error as e:
        logging.error(f"Failed to update key {key_id}: {e}")
        return False


_UNCONDITIONAL_CONFIG_UPDATE = object()


def update_key_connection_string(
    key_id: int, connection_string: str, expected: str | None | object = _UNCONDITIONAL_CONFIG_UPDATE
) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            query = "UPDATE vpn_keys SET connection_string = ? WHERE key_id = ?"
            params = (connection_string, key_id)
            if expected is not _UNCONDITIONAL_CONFIG_UPDATE:
                query += " AND connection_string IS ?"
                params += (expected,)
            cursor.execute(query, params)
            return cursor.rowcount == 1
    except sqlite3.Error as e:
        logging.error(f"Failed to update connection string for key {key_id}: {e}")
        return False


def update_key_plan_id(key_id: int, plan_id: int) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE vpn_keys SET plan_id = ? WHERE key_id = ?",
                (int(plan_id), int(key_id)),
            )
            conn.commit()
            return cursor.rowcount == 1
    except sqlite3.Error as e:
        logging.error(f"Failed to update plan_id for key {key_id}: {e}")
        return False


import re


def get_next_key_number(user_id: int) -> int:
    """
    Safely determine the next key number for a user to avoid collisions.
    Handles both xui format (user123-key5-ru) and MTG format (user123key5mtg).
    """
    keys = get_user_keys(user_id)
    max_num = 0
    # xui keys: user{id}-key{N}-{host}
    xui_pattern = re.compile(rf"user{user_id}-key(\d+)-")
    # MTG keys: user{id}key{N}mtg
    mtg_pattern = re.compile(rf"user{user_id}key(\d+)mtg")

    for key in keys:
        email = key.get("key_email", "")
        for pattern in (xui_pattern, mtg_pattern):
            match = pattern.search(email)
            if match:
                try:
                    num = int(match.group(1))
                    if num > max_num:
                        max_num = num
                except ValueError:
                    pass
                break

    return max_num + 1


def get_keys_for_host(host_name: str) -> list[dict]:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM vpn_keys WHERE host_name = ?", (host_name,))
            keys = cursor.fetchall()
            return [dict(key) for key in keys]
    except sqlite3.Error as e:
        logging.error(f"Failed to get keys for host '{host_name}': {e}")
        return []


def get_all_vpn_users():
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT DISTINCT user_id FROM vpn_keys")
            users = cursor.fetchall()
            return [dict(user) for user in users]
    except sqlite3.Error as e:
        logging.error(f"Failed to get all vpn users: {e}")
        return []


def update_key_status_from_server(key_email: str, xui_client_data):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            if xui_client_data:
                expiry_date = time_utils.from_timestamp_ms(xui_client_data.expiry_time)
                cursor.execute(
                    "UPDATE vpn_keys SET xui_client_uuid = ?, expiry_date = ? WHERE key_email = ?",
                    (xui_client_data.id, expiry_date, key_email),
                )

                # Key found, remove from missing
                cursor.execute(
                    "DELETE FROM vpn_keys_missing WHERE key_email = ?", (key_email,)
                )
            else:
                cursor.execute(
                    """
                    DELETE FROM xui_ip_limit_events
                    WHERE key_id IN (
                        SELECT key_id FROM vpn_keys WHERE key_email = ?
                    )
                    """,
                    (key_email,),
                )
                cursor.execute("DELETE FROM vpn_keys WHERE key_email = ?", (key_email,))
            conn.commit()
    except sqlite3.Error as e:
        logging.error(f"Failed to update key status for {key_email}: {e}")


def get_daily_stats_for_charts(days: int = 30) -> dict:
    stats = {"users": {}, "keys": {}}
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            query_users = """
                SELECT date(registration_date) as day, COUNT(*)
                FROM users
                WHERE registration_date >= date('now', ?)
                GROUP BY day
                ORDER BY day;
            """
            cursor.execute(query_users, (f"-{days} days",))
            for row in cursor.fetchall():
                stats["users"][row[0]] = row[1]

            query_keys = """
                SELECT date(created_date) as day, COUNT(*)
                FROM vpn_keys
                WHERE created_date >= date('now', ?)
                GROUP BY day
                ORDER BY day;
            """
            cursor.execute(query_keys, (f"-{days} days",))
            for row in cursor.fetchall():
                stats["keys"][row[0]] = row[1]
    except sqlite3.Error as e:
        logging.error(f"Failed to get daily stats for charts: {e}")
    return stats


def get_recent_transactions(limit: int = 15) -> list[dict]:
    transactions = []
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            query = """
                SELECT
                    t.transaction_id,
                    t.payment_id,
                    t.user_id,
                    t.username,
                    t.status,
                    t.amount_rub,
                    t.payment_method,
                    t.metadata,
                    t.created_date,
                    t.paid_date
                FROM transactions t
                ORDER BY COALESCE(t.paid_date, t.created_date) DESC
                LIMIT ?;
            """
            cursor.execute(query, (limit,))
            transactions = [dict(row) for row in cursor.fetchall()]
    except sqlite3.Error as e:
        logging.error(f"Failed to get recent transactions: {e}")
    return transactions


def add_support_thread(user_id: int, thread_id: int):
    if thread_id is None:
        logger.warning(f"Attempted to add None thread_id for user {user_id}. Ignoring.")
        return
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR REPLACE INTO support_threads (user_id, thread_id) VALUES (?, ?)",
                (user_id, thread_id),
            )
            now = _now_iso()
            cursor.execute(
                """
                INSERT INTO support_tickets (
                    user_id, status, current_thread_id, created_at, updated_at
                )
                VALUES (?, 'open', ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    status = 'open',
                    current_thread_id = excluded.current_thread_id,
                    updated_at = excluded.updated_at,
                    closed_at = NULL,
                    last_delivery_error = NULL
                """,
                (user_id, thread_id, now, now),
            )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(f"Failed to add support thread for user {user_id}: {e}")


def delete_support_thread(user_id: int):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM support_threads WHERE user_id = ?", (user_id,))
            cursor.execute(
                """
                UPDATE support_tickets
                SET current_thread_id = NULL,
                    status = CASE
                        WHEN status = 'closed' THEN 'closed'
                        ELSE 'waiting_reopen'
                    END,
                    updated_at = ?
                WHERE user_id = ?
                """,
                (_now_iso(), user_id),
            )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(f"Failed to delete support thread for user {user_id}: {e}")


def get_support_thread_id(user_id: int) -> int | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT COALESCE(
                    (SELECT current_thread_id FROM support_tickets WHERE user_id = ?),
                    (SELECT thread_id FROM support_threads WHERE user_id = ?)
                )
                """,
                (user_id, user_id),
            )
            result = cursor.fetchone()
            return result[0] if result else None
    except sqlite3.Error as e:
        logging.error(f"Failed to get support thread_id for user {user_id}: {e}")
        return None


def get_user_id_by_thread(thread_id: int) -> int | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT COALESCE(
                    (SELECT user_id FROM support_tickets WHERE current_thread_id = ?),
                    (SELECT user_id FROM support_threads WHERE thread_id = ?)
                )
                """,
                (thread_id, thread_id),
            )
            result = cursor.fetchone()
            return result[0] if result else None
    except sqlite3.Error as e:
        logging.error(f"Failed to get user_id for thread {thread_id}: {e}")
        return None


def get_support_ticket(user_id: int) -> dict | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM support_tickets WHERE user_id = ?", (user_id,)
            )
            row = cursor.fetchone()
            return dict(row) if row else None
    except sqlite3.Error as e:
        logging.error(f"Failed to get support ticket for user {user_id}: {e}")
        return None


def get_support_ticket_by_id(ticket_id: int) -> dict | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM support_tickets WHERE ticket_id = ?", (ticket_id,)
            )
            row = cursor.fetchone()
            return dict(row) if row else None
    except sqlite3.Error as e:
        logging.error(f"Failed to get support ticket {ticket_id}: {e}")
        return None


def get_support_ticket_by_thread(thread_id: int) -> dict | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM support_tickets WHERE current_thread_id = ?",
                (thread_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None
    except sqlite3.Error as e:
        logging.error(f"Failed to get support ticket by thread {thread_id}: {e}")
        return None


def ensure_support_ticket(
    user_id: int,
    username: str | None = None,
    thread_id: int | None = None,
) -> dict | None:
    now = _now_iso()
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO support_tickets (
                    user_id, username, status, current_thread_id, created_at, updated_at
                )
                VALUES (?, ?, 'open', ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = COALESCE(excluded.username, support_tickets.username),
                    updated_at = excluded.updated_at
                """,
                (user_id, username, thread_id, now, now),
            )
            if thread_id is not None:
                cursor.execute(
                    "INSERT OR REPLACE INTO support_threads (user_id, thread_id) VALUES (?, ?)",
                    (user_id, thread_id),
                )
                cursor.execute(
                    """
                    UPDATE support_tickets
                    SET current_thread_id = ?, status = 'open', closed_at = NULL
                    WHERE user_id = ?
                    """,
                    (thread_id, user_id),
                )
            conn.commit()
            cursor.execute(
                "SELECT * FROM support_tickets WHERE user_id = ?", (user_id,)
            )
            row = cursor.fetchone()
            return dict(row) if row else None
    except sqlite3.Error as e:
        logging.error(f"Failed to ensure support ticket for user {user_id}: {e}")
        return None


def bind_support_thread(
    user_id: int,
    thread_id: int,
    username: str | None = None,
    reopened: bool = False,
):
    now = _now_iso()
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO support_tickets (
                    user_id, username, status, current_thread_id, created_at, updated_at
                )
                VALUES (?, ?, 'open', ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = COALESCE(excluded.username, support_tickets.username),
                    status = 'open',
                    current_thread_id = excluded.current_thread_id,
                    updated_at = excluded.updated_at,
                    closed_at = NULL,
                    reopen_count = support_tickets.reopen_count + ?,
                    last_delivery_error = NULL
                """,
                (user_id, username, thread_id, now, now, 1 if reopened else 0),
            )
            cursor.execute(
                "INSERT OR REPLACE INTO support_threads (user_id, thread_id) VALUES (?, ?)",
                (user_id, thread_id),
            )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(
            f"Failed to bind support thread {thread_id} for user {user_id}: {e}"
        )


def mark_support_ticket_closed(user_id: int, error_text: str | None = None):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE support_tickets
                SET status = 'closed',
                    closed_at = ?,
                    updated_at = ?,
                    last_delivery_error = COALESCE(?, last_delivery_error)
                WHERE user_id = ?
                """,
                (_now_iso(), _now_iso(), error_text, user_id),
            )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(f"Failed to mark support ticket closed for user {user_id}: {e}")


def mark_support_ticket_waiting_reopen(user_id: int, error_text: str | None = None):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM support_threads WHERE user_id = ?", (user_id,))
            cursor.execute(
                """
                UPDATE support_tickets
                SET status = 'waiting_reopen',
                    current_thread_id = NULL,
                    updated_at = ?,
                    last_delivery_error = COALESCE(?, last_delivery_error)
                WHERE user_id = ?
                """,
                (_now_iso(), error_text, user_id),
            )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(
            f"Failed to mark support ticket waiting_reopen for user {user_id}: {e}"
        )


def log_support_message(
    ticket_id: int,
    user_id: int,
    direction: str,
    sender_telegram_id: int | None = None,
    sender_name: str | None = None,
    message_type: str = "text",
    text: str | None = None,
    source_chat_id: int | None = None,
    source_message_id: int | None = None,
    source_thread_id: int | None = None,
    delivery_status: str = "pending",
    delivery_error: str | None = None,
) -> int | None:
    now = _now_iso()
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO support_messages (
                    ticket_id, user_id, direction, sender_telegram_id, sender_name,
                    message_type, text, created_at, source_chat_id, source_message_id,
                    source_thread_id, delivery_status, delivery_error
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket_id,
                    user_id,
                    direction,
                    sender_telegram_id,
                    sender_name,
                    message_type,
                    text,
                    now,
                    source_chat_id,
                    source_message_id,
                    source_thread_id,
                    delivery_status,
                    delivery_error,
                ),
            )
            if direction == "user_to_support":
                cursor.execute(
                    """
                    UPDATE support_tickets
                    SET last_message_at = ?, last_user_message_at = ?, updated_at = ?
                    WHERE ticket_id = ?
                    """,
                    (now, now, now, ticket_id),
                )
            else:
                cursor.execute(
                    """
                    UPDATE support_tickets
                    SET last_message_at = ?, last_admin_message_at = ?, updated_at = ?
                    WHERE ticket_id = ?
                    """,
                    (now, now, now, ticket_id),
                )
            conn.commit()
            return cursor.lastrowid
    except sqlite3.Error as e:
        logging.error(f"Failed to log support message for ticket {ticket_id}: {e}")
        return None


def update_support_message_delivery(
    message_log_id: int, status: str, error_text: str | None = None
):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE support_messages
                SET delivery_status = ?, delivery_error = ?
                WHERE id = ?
                """,
                (status, error_text, message_log_id),
            )
            if error_text is not None:
                cursor.execute(
                    """
                    UPDATE support_tickets
                    SET updated_at = ?, last_delivery_error = ?
                    WHERE ticket_id = (SELECT ticket_id FROM support_messages WHERE id = ?)
                    """,
                    (_now_iso(), error_text, message_log_id),
                )
            elif status == "delivered":
                cursor.execute(
                    """
                    UPDATE support_tickets
                    SET updated_at = ?, last_delivery_error = NULL
                    WHERE ticket_id = (SELECT ticket_id FROM support_messages WHERE id = ?)
                    """,
                    (_now_iso(), message_log_id),
                )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(
            f"Failed to update support message delivery {message_log_id}: {e}"
        )


def get_support_tickets(limit: int = 200) -> list[dict]:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT
                    t.*,
                    u.username AS db_username,
                    (
                        SELECT COUNT(*)
                        FROM support_messages m
                        WHERE m.ticket_id = t.ticket_id
                    ) AS message_count
                FROM support_tickets t
                LEFT JOIN users u ON u.telegram_id = t.user_id
                ORDER BY
                    CASE t.status
                        WHEN 'open' THEN 0
                        WHEN 'waiting_reopen' THEN 1
                        ELSE 2
                    END,
                    COALESCE(t.last_message_at, t.updated_at, t.created_at) DESC
                LIMIT ?
                """,
                (limit,),
            )
            return [dict(row) for row in cursor.fetchall()]
    except sqlite3.Error as e:
        logging.error(f"Failed to get support tickets: {e}")
        return []


def get_support_messages(ticket_id: int, limit: int = 300) -> list[dict]:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT *
                FROM support_messages
                WHERE ticket_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (ticket_id, limit),
            )
            rows = [dict(row) for row in cursor.fetchall()]
            rows.reverse()
            return rows
    except sqlite3.Error as e:
        logging.error(f"Failed to get support messages for ticket {ticket_id}: {e}")
        return []


def get_latest_transaction(user_id: int) -> dict | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM transactions WHERE user_id = ? "
                "ORDER BY COALESCE(paid_date, created_date) DESC LIMIT 1",
                (user_id,),
            )
            transaction = cursor.fetchone()
            return dict(transaction) if transaction else None
    except sqlite3.Error as e:
        logging.error(f"Failed to get latest transaction for user {user_id}: {e}")
        return None


def get_latest_paid_transaction(user_id: int) -> dict | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT *
                FROM transactions
                WHERE user_id = ?
                  AND status = 'paid'
                  AND amount_rub > 0
                ORDER BY COALESCE(paid_date, created_date) DESC
                LIMIT 1
                """,
                (user_id,),
            )
            transaction = cursor.fetchone()
            return dict(transaction) if transaction else None
    except sqlite3.Error as e:
        logging.error(f"Failed to get latest paid transaction for user {user_id}: {e}")
        return None


def get_all_users() -> list[dict]:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("""
                SELECT
                    u.*,
                    (
                        SELECT COUNT(*)
                        FROM transactions t
                        WHERE t.user_id = u.telegram_id
                    ) AS transaction_count,
                    (
                        SELECT COUNT(*)
                        FROM transactions t
                        WHERE t.user_id = u.telegram_id
                          AND t.status = 'pending'
                    ) AS pending_transaction_count,
                    (
                        SELECT COUNT(*)
                        FROM transactions t
                        WHERE t.user_id = u.telegram_id
                          AND t.status = 'paid'
                          AND COALESCE(t.amount_rub, 0) > 0
                    ) AS paid_transaction_count,
                    (
                        SELECT COUNT(*)
                        FROM transactions t
                        WHERE t.user_id = u.telegram_id
                          AND t.status = 'paid'
                          AND COALESCE(t.amount_rub, 0) = 0
                    ) AS free_transaction_count,
                    (
                        SELECT COUNT(*)
                        FROM support_tickets st
                        WHERE st.user_id = u.telegram_id
                    ) AS support_ticket_count,
                    (
                        SELECT COUNT(*)
                        FROM support_messages sm
                        WHERE sm.user_id = u.telegram_id
                    ) AS support_message_count
                FROM users u
                ORDER BY u.registration_date DESC
            """)
            return [dict(row) for row in cursor.fetchall()]
    except sqlite3.Error as e:
        logging.error(f"Failed to get all users: {e}")
        return []


def get_idle_onboarding_users(
    min_age_hours: int,
    max_age_hours: int,
    limit: int = 100,
    *,
    exclude_notification_type: str | None = None,
) -> list[dict]:
    """Return users who registered but never started any subscription flow."""
    now = time_utils.get_msk_now()
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT u.telegram_id, u.username, u.registration_date
                FROM users u
                WHERE COALESCE(u.is_banned, 0) = 0
                  AND COALESCE(u.agreed_to_terms, 0) = 1
                  AND COALESCE(u.trial_used, 0) = 0
                  AND COALESCE(u.pending_payment, 0) = 0
                  AND julianday(u.registration_date) > julianday(?)
                  AND julianday(u.registration_date) <= julianday(?)
                  AND NOT EXISTS (
                      SELECT 1 FROM vpn_keys k WHERE k.user_id = u.telegram_id
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM transactions t WHERE t.user_id = u.telegram_id
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM p2p_requests p
                      WHERE p.user_id = u.telegram_id AND p.submitted = 1
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM sent_notifications n
                      WHERE n.user_id = u.telegram_id AND n.key_id IS NULL
                        AND n.notification_type = ? AND n.hours_mark = ?
                  )
                ORDER BY julianday(u.registration_date), u.telegram_id
                LIMIT ?
                """,
                (
                    (now - timedelta(hours=max_age_hours)).isoformat(),
                    (now - timedelta(hours=min_age_hours)).isoformat(),
                    exclude_notification_type,
                    min_age_hours,
                    limit,
                ),
            )
            return [dict(row) for row in cursor.fetchall()]
    except sqlite3.Error as e:
        logging.error(f"Failed to get idle onboarding users: {e}")
        return []


def ban_user(telegram_id: int) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET is_banned = 1 WHERE telegram_id = ?", (telegram_id,)
            )
            updated = cursor.rowcount > 0
            conn.commit()
            return updated
    except sqlite3.Error as e:
        logging.error(f"Failed to ban user {telegram_id}: {e}")
        return False


def unban_user(telegram_id: int) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET is_banned = 0 WHERE telegram_id = ?", (telegram_id,)
            )
            updated = cursor.rowcount > 0
            conn.commit()
            return updated
    except sqlite3.Error as e:
        logging.error(f"Failed to unban user {telegram_id}: {e}")
        return False


def delete_user_keys(user_id: int) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM xui_ip_limit_events WHERE user_id = ?", (user_id,)
            )
            cursor.execute(
                "DELETE FROM xui_ip_limit_user_events WHERE user_id = ?", (user_id,)
            )
            cursor.execute("DELETE FROM vpn_keys WHERE user_id = ?", (user_id,))
            conn.commit()
            return True
    except sqlite3.Error as e:
        logging.error(f"Failed to delete keys for user {user_id}: {e}")
        return False


def delete_keys_by_ids(key_ids: list[int]) -> int:
    if not key_ids:
        return 0

    placeholders = ",".join("?" for _ in key_ids)
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"DELETE FROM xui_ip_limit_events WHERE key_id IN ({placeholders})",
                tuple(key_ids),
            )
            cursor.execute(
                f"DELETE FROM vpn_keys WHERE key_id IN ({placeholders})",
                tuple(key_ids),
            )
            conn.commit()
            return cursor.rowcount or 0
    except sqlite3.Error as e:
        logging.error(f"Failed to delete keys by ids {key_ids}: {e}")
        return 0


def delete_user_everywhere(user_id: int) -> bool:
    """Delete an operational user profile while preserving the payment ledger."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()

            cursor.execute(
                "UPDATE users SET referred_by = NULL WHERE referred_by = ?", (user_id,)
            )
            cursor.execute("DELETE FROM support_threads WHERE user_id = ?", (user_id,))
            # Transactions are accounting records. Removing them would rewrite
            # historical revenue and invalidate closed profit distributions.
            cursor.execute(
                "DELETE FROM xui_ip_limit_events WHERE user_id = ?", (user_id,)
            )
            cursor.execute(
                "DELETE FROM xui_ip_limit_user_events WHERE user_id = ?", (user_id,)
            )
            cursor.execute("DELETE FROM vpn_keys WHERE user_id = ?", (user_id,))
            cursor.execute(
                "DELETE FROM sent_notifications WHERE user_id = ?", (user_id,)
            )
            cursor.execute("DELETE FROM p2p_requests WHERE user_id = ?", (user_id,))
            cursor.execute("DELETE FROM support_messages WHERE user_id = ?", (user_id,))
            cursor.execute("DELETE FROM support_tickets WHERE user_id = ?", (user_id,))
            cursor.execute(
                "UPDATE referral_withdrawals SET status = 'declined', decided_at = ? "
                "WHERE user_id = ? AND status = 'pending'",
                (_now_iso(), user_id),
            )
            cursor.execute("DELETE FROM users WHERE telegram_id = ?", (user_id,))

            conn.commit()
            return True
    except sqlite3.Error as e:
        logging.error(f"Failed to delete user {user_id} everywhere: {e}")
        return False


def is_notification_sent(
    user_id: int, key_id: int | None, notification_type: str, hours_mark: int | None
) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            if key_id is not None:
                cursor.execute(
                    "SELECT 1 FROM sent_notifications WHERE user_id = ? AND key_id = ? AND notification_type = ? AND hours_mark = ?",
                    (user_id, key_id, notification_type, hours_mark),
                )
            else:
                cursor.execute(
                    "SELECT 1 FROM sent_notifications WHERE user_id = ? AND key_id IS NULL AND notification_type = ? AND hours_mark = ?",
                    (user_id, notification_type, hours_mark),
                )
            return cursor.fetchone() is not None
    except Exception as e:
        logger.error(f"Error checking sent notification: {e}")
        return False


def mark_notification_sent(
    user_id: int, key_id: int | None, notification_type: str, hours_mark: int | None
):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR IGNORE INTO sent_notifications (user_id, key_id, notification_type, hours_mark) VALUES (?, ?, ?, ?)",
                (user_id, key_id, notification_type, hours_mark),
            )
            conn.commit()
    except Exception as e:
        logger.error(f"Error marking notification sent: {e}")


def is_legacy_notification_sent_for_expiry_window(
    user_id: int,
    key_id: int | None,
    notification_type: str,
    hours_mark: int,
    expiry_date: datetime,
) -> bool:
    """
    Backward-compatible check for pre-cycle notification rows.

    Older rows did not include the expiry timestamp in notification_type. Treat
    them as sent only when their sent_at falls into the same reminder window for
    the current expiry date. This prevents duplicate sends after deployment
    without suppressing reminders after a later renewal.
    """
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            if key_id is not None:
                cursor.execute(
                    """
                    SELECT sent_at FROM sent_notifications
                    WHERE user_id = ? AND key_id = ?
                      AND notification_type = ? AND hours_mark = ?
                    """,
                    (user_id, key_id, notification_type, hours_mark),
                )
            else:
                cursor.execute(
                    """
                    SELECT sent_at FROM sent_notifications
                    WHERE user_id = ? AND key_id IS NULL
                      AND notification_type = ? AND hours_mark = ?
                    """,
                    (user_id, notification_type, hours_mark),
                )

            for row in cursor.fetchall():
                sent_at = time_utils.parse_iso_to_msk(row["sent_at"])
                if not sent_at:
                    continue
                hours_left_at_send = math.ceil(
                    (expiry_date - sent_at).total_seconds() / 3600
                )
                if hours_mark - 1 < hours_left_at_send <= hours_mark:
                    return True
    except Exception as e:
        logger.error(f"Error checking legacy sent notification: {e}")
    return False


def cleanup_notifications(days_to_keep: int = 30):
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute("PRAGMA table_info(sent_notifications)")
            columns = [row[1] for row in cursor.fetchall()]

            # Historical schema used "sent_at". Some old DBs may have "created_at".
            date_column = None
            if "sent_at" in columns:
                date_column = "sent_at"
            elif "created_at" in columns:
                date_column = "created_at"
            else:
                # Keep compatibility with legacy DBs by adding a timestamp column once.
                cursor.execute(
                    "ALTER TABLE sent_notifications ADD COLUMN sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP"
                )
                conn.commit()
                date_column = "sent_at"

            cursor.execute(
                f"DELETE FROM sent_notifications WHERE {date_column} < datetime('now', ?)",
                (f"-{days_to_keep} days",),
            )
            conn.commit()
            deleted = cursor.rowcount
            if deleted > 0:
                logging.info(f"Cleaned up {deleted} old notification records.")
    except Exception as e:
        logger.error(f"Error cleaning up notifications: {e}")


# ============================================================================
# Race Condition Protection Functions
# ============================================================================


def set_pending_payment(
    user_id: int, is_pending: bool, *, owner: str | None = None
) -> bool:
    """Acquire or release the user's flag without releasing another owner.

    Ownership is process-local under the supported single-process deployment.
    Startup clears abandoned database flags before workers are started.
    """
    with _pending_payment_owners_lock:
        if not is_pending and _pending_payment_owners.get(user_id) != owner:
            return False
        return _set_pending_payment_locked(user_id, is_pending, owner)


def _set_pending_payment_locked(
    user_id: int, is_pending: bool, owner: str | None
) -> bool:
    """
    Set or clear pending payment flag to prevent race conditions when multiple
    payment webhooks arrive simultaneously for the same user.
    Returns True if successful, False otherwise.
    """
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            if is_pending:
                cursor.execute(
                    """
                    UPDATE users
                    SET pending_payment = 1
                    WHERE telegram_id = ?
                      AND COALESCE(pending_payment, 0) = 0
                    """,
                    (user_id,),
                )
            else:
                cursor.execute(
                    "UPDATE users SET pending_payment = 0 WHERE telegram_id = ?",
                    (user_id,),
                )
            conn.commit()
            if cursor.rowcount > 0:
                if is_pending:
                    _pending_payment_owners[user_id] = owner
                else:
                    _pending_payment_owners.pop(user_id, None)
                logging.info(
                    f"Pending payment flag for user {user_id} set to {is_pending}"
                )
                return True
            else:
                if is_pending:
                    logging.warning(
                        f"Pending payment flag for user {user_id} was not set. "
                        "User may be missing or payment is already being processed."
                    )
                else:
                    logging.warning(
                        f"User {user_id} not found when clearing pending payment flag"
                    )
                return False
    except sqlite3.Error as e:
        logging.error(f"Failed to set pending payment flag for user {user_id}: {e}")
        return False


def get_pending_payment_status(user_id: int) -> bool:
    """
    Check if user has a pending payment in progress.
    Returns True if there's a pending payment, False otherwise.
    """
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT pending_payment FROM users WHERE telegram_id = ?", (user_id,)
            )
            result = cursor.fetchone()
            if result:
                return bool(result[0])
            else:
                logging.warning(
                    f"User {user_id} not found when checking pending payment status"
                )
                return False
    except sqlite3.Error as e:
        logging.error(f"Failed to get pending payment status for user {user_id}: {e}")
        return False


def clear_all_pending_payments() -> int:
    """Reset abandoned flags and local owners before starting any workers."""
    with _pending_payment_owners_lock:
        return _clear_all_pending_payments_locked()


def _clear_all_pending_payments_locked() -> int:
    """
    Clear pending payment flags for all users.
    Used on startup to ensure no stale flags remain.
    Returns count of affected users.
    """
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET pending_payment = 0 WHERE pending_payment = 1"
            )
            conn.commit()
            _pending_payment_owners.clear()
            affected = cursor.rowcount
            if affected > 0:
                logging.info(
                    f"Cleared {affected} stale pending payment flags on startup"
                )
            return affected
    except sqlite3.Error as e:
        logging.error(f"Failed to clear pending payments: {e}")
        return 0


# ---------------------------------------------------------------------------
# Payment method rules — per-context overrides
# context_key examples: 'global', 'xui:Сервер Riga', 'mtg:finland', 'plan:42'
# method: 'yookassa' | 'stars' | 'p2p' | 'cryptobot'
# ---------------------------------------------------------------------------

ALL_PAYMENT_METHODS = ["yookassa", "stars", "p2p", "cryptobot"]


def get_payment_rules_for_context(context_key: str) -> dict[str, bool] | None:
    """Return {method: bool} dict for the given context, or None if no rules defined."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT method, is_enabled FROM payment_method_rules WHERE context_key = ?",
                (context_key,),
            )
            rows = cursor.fetchall()
            if not rows:
                return None
            return {row[0]: bool(row[1]) for row in rows}
    except sqlite3.Error as e:
        logging.error(f"Failed to get payment rules for {context_key}: {e}")
        return None


def set_payment_rule(context_key: str, method: str, is_enabled: bool) -> None:
    """Insert or update a single payment method rule."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR REPLACE INTO payment_method_rules (context_key, method, is_enabled) VALUES (?, ?, ?)",
                (context_key, method, int(is_enabled)),
            )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(f"Failed to set payment rule {context_key}/{method}: {e}")


def delete_payment_rules_for_context(context_key: str) -> None:
    """Remove all rules for a context (resets to global defaults)."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM payment_method_rules WHERE context_key = ?", (context_key,)
            )
            conn.commit()
    except sqlite3.Error as e:
        logging.error(f"Failed to delete payment rules for {context_key}: {e}")


def get_all_payment_rules() -> dict[str, dict[str, bool]]:
    """Return all rules grouped by context_key: {context_key: {method: bool}}."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT context_key, method, is_enabled FROM payment_method_rules ORDER BY context_key, method"
            )
            result: dict[str, dict[str, bool]] = {}
            for context_key, method, is_enabled in cursor.fetchall():
                if context_key not in result:
                    result[context_key] = {}
                result[context_key][method] = bool(is_enabled)
            return result
    except sqlite3.Error as e:
        logging.error(f"Failed to get all payment rules: {e}")
        return {}


# --- Promo codes ---


def normalize_promo_code(code: str | None) -> str:
    return (code or "").strip().upper()


def create_promo_code(
    code: str, duration_days: int, max_uses: int, expires_at: str | None
) -> tuple[bool, str]:
    normalized = normalize_promo_code(code)
    if not normalized:
        return False, "Промокод не может быть пустым."
    if duration_days <= 0:
        return False, "Количество дней подписки должно быть больше 0."
    if max_uses <= 0:
        return False, "Лимит применений должен быть больше 0."

    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute(
                """
                INSERT INTO promo_codes (code, duration_days, max_uses, is_active, expires_at, created_at)
                VALUES (?, ?, ?, 1, ?, ?)
                """,
                (
                    normalized,
                    int(duration_days),
                    int(max_uses),
                    expires_at,
                    _now_iso(),
                ),
            )
            conn.commit()
            return True, f"Промокод {normalized} создан."
    except sqlite3.IntegrityError:
        return False, f"Промокод {normalized} уже существует."
    except sqlite3.Error as e:
        logging.error(f"Failed to create promo code {normalized}: {e}")
        return False, "Ошибка базы данных при создании промокода."


def get_all_promo_codes() -> list[dict]:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT p.*,
                       COALESCE(SUM(CASE WHEN r.status IN ('reserved', 'applied') THEN 1 ELSE 0 END), 0) AS used_count
                FROM promo_codes p
                LEFT JOIN promo_code_redemptions r ON r.promo_id = p.promo_id
                GROUP BY p.promo_id
                ORDER BY p.created_at DESC
                """
            )
            return [dict(row) for row in cursor.fetchall()]
    except sqlite3.Error as e:
        logging.error(f"Failed to get promo codes: {e}")
        return []


def update_promo_code(
    promo_id: int,
    code: str,
    duration_days: int,
    max_uses: int,
    expires_at: str | None,
    is_active: bool,
) -> tuple[bool, str]:
    normalized = normalize_promo_code(code)
    if not normalized:
        return False, "Промокод не может быть пустым."
    if duration_days <= 0:
        return False, "Количество дней подписки должно быть больше 0."
    if max_uses <= 0:
        return False, "Лимит применений должен быть больше 0."

    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE promo_codes
                SET code = ?, duration_days = ?, max_uses = ?, expires_at = ?, is_active = ?
                WHERE promo_id = ?
                """,
                (
                    normalized,
                    int(duration_days),
                    int(max_uses),
                    expires_at,
                    1 if is_active else 0,
                    int(promo_id),
                ),
            )
            conn.commit()
            if cursor.rowcount == 1:
                return True, f"Промокод {normalized} обновлён."
            return False, "Промокод не найден."
    except sqlite3.IntegrityError:
        return False, f"Промокод {normalized} уже существует."
    except sqlite3.Error as e:
        logging.error(f"Failed to update promo code {promo_id}: {e}")
        return False, "Ошибка базы данных при обновлении промокода."


def set_promo_code_active(promo_id: int, is_active: bool) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE promo_codes SET is_active = ? WHERE promo_id = ?",
                (1 if is_active else 0, int(promo_id)),
            )
            conn.commit()
            return cursor.rowcount == 1
    except sqlite3.Error as e:
        logging.error(f"Failed to set promo code active={is_active} {promo_id}: {e}")
        return False


def delete_promo_code(promo_id: int) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM promo_code_redemptions WHERE promo_id = ?",
                (int(promo_id),),
            )
            cursor.execute("DELETE FROM promo_codes WHERE promo_id = ?", (int(promo_id),))
            conn.commit()
            return cursor.rowcount == 1
    except sqlite3.Error as e:
        logging.error(f"Failed to delete promo code {promo_id}: {e}")
        return False


def claim_promo_code(code: str, user_id: int) -> tuple[str, dict | None]:
    """Reserve a promo for a user.

    Statuses: ok, not_found, inactive, already_used, exhausted, error.
    Reserved redemptions must be marked applied or released by the caller.
    """
    normalized = normalize_promo_code(code)
    if not normalized:
        return "not_found", None

    try:
        with sqlite3.connect(DB_FILE, timeout=30) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute("SELECT * FROM promo_codes WHERE code = ?", (normalized,))
            promo_row = cursor.fetchone()
            if not promo_row:
                conn.rollback()
                return "not_found", None

            promo = dict(promo_row)
            cursor.execute(
                """
                SELECT status, fulfillment_target_expiry_ms
                FROM promo_code_redemptions
                WHERE promo_id = ? AND user_id = ?
                """,
                (promo["promo_id"], int(user_id)),
            )
            existing_redemption = cursor.fetchone()
            if existing_redemption:
                if existing_redemption["status"] == "applied":
                    conn.rollback()
                    return "already_used", promo
                if existing_redemption["status"] == "reserved":
                    promo["fulfillment_target_expiry_ms"] = existing_redemption[
                        "fulfillment_target_expiry_ms"
                    ]
                    conn.commit()
                    return "ok", promo

            if not bool(promo.get("is_active")):
                conn.rollback()
                return "inactive", promo

            expires_at = time_utils.parse_iso_to_msk(promo.get("expires_at"))
            if expires_at and expires_at < time_utils.get_msk_now():
                conn.rollback()
                return "expired", promo

            cursor.execute(
                """
                SELECT COUNT(*)
                FROM promo_code_redemptions
                WHERE promo_id = ? AND status IN ('reserved', 'applied')
                """,
                (promo["promo_id"],),
            )
            used_count = int(cursor.fetchone()[0] or 0)
            if used_count >= int(promo["max_uses"]):
                conn.rollback()
                return "exhausted", promo

            cursor.execute(
                """
                INSERT INTO promo_code_redemptions (promo_id, user_id, redeemed_at, status)
                VALUES (?, ?, ?, 'reserved')
                """,
                (promo["promo_id"], int(user_id), _now_iso()),
            )
            conn.commit()
            promo["used_count"] = used_count + 1
            return "ok", promo
    except sqlite3.IntegrityError:
        return "already_used", None
    except sqlite3.Error as e:
        logging.error(f"Failed to claim promo code {normalized}: {e}")
        return "error", None


def set_promo_fulfillment_target(
    promo_id: int, user_id: int, target_expiry_ms: int
) -> int | None:
    """Persist and return the stable expiry for a reserved promo fulfillment."""
    try:
        with sqlite3.connect(DB_FILE, timeout=30) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute(
                """
                SELECT fulfillment_target_expiry_ms
                FROM promo_code_redemptions
                WHERE promo_id = ? AND user_id = ? AND status = 'reserved'
                """,
                (int(promo_id), int(user_id)),
            )
            row = cursor.fetchone()
            if not row:
                conn.rollback()
                return None

            existing_target = row["fulfillment_target_expiry_ms"]
            if existing_target:
                conn.commit()
                return int(existing_target)

            cursor.execute(
                """
                UPDATE promo_code_redemptions
                SET fulfillment_target_expiry_ms = ?
                WHERE promo_id = ? AND user_id = ? AND status = 'reserved'
                  AND fulfillment_target_expiry_ms IS NULL
                """,
                (int(target_expiry_ms), int(promo_id), int(user_id)),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return None
            conn.commit()
            return int(target_expiry_ms)
    except sqlite3.Error as e:
        logging.error(
            "Failed to persist promo fulfillment target %s/%s: %s",
            promo_id,
            user_id,
            e,
        )
        return None


def mark_promo_code_applied(promo_id: int, user_id: int) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE promo_code_redemptions
                SET status = 'applied'
                WHERE promo_id = ? AND user_id = ? AND status = 'reserved'
                """,
                (int(promo_id), int(user_id)),
            )
            conn.commit()
            return cursor.rowcount == 1
    except sqlite3.Error as e:
        logging.error(f"Failed to mark promo applied {promo_id}/{user_id}: {e}")
        return False


def release_promo_code_claim(promo_id: int, user_id: int) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                DELETE FROM promo_code_redemptions
                WHERE promo_id = ? AND user_id = ? AND status = 'reserved'
                """,
                (int(promo_id), int(user_id)),
            )
            conn.commit()
            return cursor.rowcount == 1
    except sqlite3.Error as e:
        logging.error(f"Failed to release promo claim {promo_id}/{user_id}: {e}")
        return False


# --- P2P requests (persistent) ---


def create_p2p_request(request_id: str, data: dict) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if data.get("referral_discount_applied"):
                # A not-yet-submitted card request is only a draft. Replace an
                # older draft so it cannot reserve the one-time discount forever.
                conn.execute(
                    """
                    DELETE FROM p2p_requests
                    WHERE user_id = ? AND submitted = 0
                      AND referral_discount_applied = 1
                      AND request_id != ?
                    """,
                    (int(data["user_id"]), request_id),
                )
                row = conn.execute(
                    """
                    SELECT metadata FROM transactions
                    WHERE user_id = ? AND status IN ('pending', 'processing', 'paid')
                    """,
                    (int(data["user_id"]),),
                ).fetchall()
                for transaction_row in row:
                    try:
                        transaction_metadata = json.loads(transaction_row[0] or "{}")
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if transaction_metadata.get("referral_discount_applied"):
                        conn.rollback()
                        return False
                existing = conn.execute(
                    """
                    SELECT 1 FROM p2p_requests
                    WHERE user_id = ? AND referral_discount_applied = 1
                      AND request_id != ? LIMIT 1
                    """,
                    (int(data["user_id"]), request_id),
                ).fetchone()
                if existing:
                    conn.rollback()
                    return False
            conn.execute(
                """INSERT OR REPLACE INTO p2p_requests
                   (request_id, user_id, plan_id, months, price, action, key_id,
                    host_name, customer_email, service_type, plan_name,
                    referral_discount_applied, submitted, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    request_id,
                    data["user_id"],
                    data.get("plan_id"),
                    data.get("months"),
                    data.get("price"),
                    data.get("action"),
                    data.get("key_id"),
                    data.get("host_name"),
                    data.get("customer_email"),
                    data.get("service_type"),
                    data.get("plan_name"),
                    int(bool(data.get("referral_discount_applied"))),
                    int(data.get("submitted", False)),
                    time_utils.get_msk_now().isoformat(),
                ),
            )
            conn.commit()
            return True
    except sqlite3.Error as e:
        logging.error(f"Failed to create p2p_request {request_id}: {e}")
        return False


def get_p2p_request(request_id: str) -> dict | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM p2p_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row:
                d = dict(row)
                d["submitted"] = bool(d["submitted"])
                d["payment_method"] = "P2P"
                return d
            return None
    except sqlite3.Error as e:
        logging.error(f"Failed to get p2p_request {request_id}: {e}")
        return None


def get_active_p2p_request_for_user(user_id: int) -> dict | None:
    """Return a submitted-but-not-yet-resolved request for user, if any."""
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM p2p_requests WHERE user_id = ? AND submitted = 1 ORDER BY created_at DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            if row:
                d = dict(row)
                d["submitted"] = bool(d["submitted"])
                d["payment_method"] = "P2P"
                return d
            return None
    except sqlite3.Error as e:
        logging.error(f"Failed to get active p2p_request for user {user_id}: {e}")
        return None


def mark_p2p_request_submitted(request_id: str) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE p2p_requests
                SET submitted = 1
                WHERE request_id = ?
                  AND submitted = 0
                  AND NOT EXISTS (
                      SELECT 1
                      FROM p2p_requests active
                      WHERE active.user_id = p2p_requests.user_id
                        AND active.submitted = 1
                        AND active.request_id != p2p_requests.request_id
                  )
                """,
                (request_id,),
            )
            conn.commit()
            return cursor.rowcount == 1
    except sqlite3.Error as e:
        logging.error(f"Failed to mark p2p_request submitted {request_id}: {e}")
        return False


def delete_p2p_request(request_id: str) -> bool:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.execute(
                "DELETE FROM p2p_requests WHERE request_id = ?", (request_id,)
            )
            conn.commit()
            return cursor.rowcount == 1
    except sqlite3.Error as e:
        logging.error(f"Failed to delete p2p_request {request_id}: {e}")
        return False
