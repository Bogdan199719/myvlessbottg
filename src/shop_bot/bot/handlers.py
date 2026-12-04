from shop_bot.modules.subscription_operations import serialize_user_operation
import logging
import uuid
import qrcode
import aiohttp
import re
import json
import asyncio
import sqlite3

from functools import wraps
from shop_bot.modules.yookassa_api import Payment
from io import BytesIO
from datetime import timedelta
from aiosend import CryptoPay
from decimal import Decimal, ROUND_HALF_UP, ROUND_CEILING, InvalidOperation
from typing import Dict
from shop_bot.utils import time_utils
from shop_bot.utils.admin_ids import is_admin_telegram_id, parse_admin_telegram_ids
from aiogram import Bot, Router, F, types, html
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.types import BufferedInputFile
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.enums import ChatMemberStatus
from aiogram.utils.keyboard import InlineKeyboardBuilder

from shop_bot.bot import keyboards
from shop_bot.modules import xui_api
from shop_bot.modules.panel_jobs import run_panel_jobs
from shop_bot.modules import mtg_api
from shop_bot.data_manager.database import (
    get_user,
    add_new_key,
    get_user_keys,
    update_user_stats,
    register_user_if_not_exists,
    get_next_key_number,
    get_key_by_id,
    update_key_info,
    update_key_plan_id,
    claim_trial_if_unused,
    release_trial_claim,
    set_terms_agreed,
    get_setting,
    get_all_hosts,
    get_enabled_xui_host_names,
    get_all_xui_host_health,
    get_plans_for_host,
    get_plan_by_id,
    log_transaction,
    get_referral_count,
    add_to_referral_balance,
    create_pending_transaction,
    bind_cryptobot_invoice,
    reserve_pending_transaction,
    update_reserved_transaction_metadata,
    commit_global_payment_entitlement,
    is_reserved_transaction_fulfillment_allowed,
    apply_payment_accounting_once,
    finalize_reserved_transaction,
    mark_pending_transaction_status,
    get_all_users,
    open_referral_withdrawal,
    resolve_referral_withdrawal,
    DB_FILE,
    get_user_paid_keys,
    get_user_trial_keys,
    has_paid_vpn_transaction,
    set_pending_payment,
    get_or_create_subscription_token,
    get_all_mtg_hosts,
    get_payment_rules_for_context,
    create_p2p_request,
    get_p2p_request,
    get_active_p2p_request_for_user,
    mark_p2p_request_submitted,
    delete_p2p_request,
    update_user_receipt_email,
    get_global_plan_ids,
    is_global_xui_key,
    claim_promo_code,
    set_promo_fulfillment_target,
    mark_promo_code_applied,
    release_promo_code_claim,
    normalize_promo_code,
)

from shop_bot.config import (
    CHOOSE_PAYMENT_METHOD_MESSAGE,
    get_purchase_success_text,
    get_proxy_purchase_success_text,
    get_proxy_info_text,
    CHOOSE_PROXY_HOST_MESSAGE,
)

TELEGRAM_BOT_USERNAME = None
ADMIN_ID = None


def _get_admin_ids() -> tuple[int, ...]:
    return parse_admin_telegram_ids(get_setting("admin_telegram_id"))


def _is_admin(user_id: object) -> bool:
    return is_admin_telegram_id(user_id, get_setting("admin_telegram_id"))


async def _send_to_admins(bot: Bot, text: str, **kwargs) -> int:
    sent_count = 0
    for admin_id in _get_admin_ids():
        try:
            await bot.send_message(admin_id, text, **kwargs)
            sent_count += 1
        except Exception:
            logger.exception("Failed to send a Telegram message to an administrator.")
    return sent_count


async def _notify_p2p_declined(bot: Bot, user_id: int) -> str:
    try:
        await bot.send_message(
            user_id,
            "❌ Оплата не подтверждена. Свяжитесь с поддержкой для уточнения причин.",
        )
    except Exception as error:
        logger.warning("P2P decline notification failed (%s).", type(error).__name__)
        return "Заявка отклонена. Уведомление пользователю не доставлено."
    return "Заявка отклонена. Уведомление отправлено пользователю."


class _BestEffortProcessingMessage:
    """Keep fulfillment independent from optional Telegram status messages."""

    async def edit_text(self, *_args, **_kwargs):
        return None

    async def delete(self):
        return None


def _is_payment_fulfillment_retry(metadata: dict | None) -> bool:
    """Return whether user-visible fulfillment processing already started."""
    if (metadata or {}).get("fulfillment_status_message_sent_at"):
        return True
    try:
        return int((metadata or {}).get("fulfillment_target_expiry_ms") or 0) > 0
    except (TypeError, ValueError):
        return False


def _payment_attempt_is_current(metadata: dict | None) -> bool:
    provider_payment_id = (metadata or {}).get("provider_payment_id")
    if (
        not provider_payment_id
        and (
            "processing_attempt_id" in (metadata or {})
            or str((metadata or {}).get("payment_method") or "").lower() == "cryptobot"
        )
    ):
        return False
    return not provider_payment_id or is_reserved_transaction_fulfillment_allowed(
        str(provider_payment_id), metadata
    )


def _build_subscription_link(domain: str | None, token: str | None) -> str | None:
    domain_value = (domain or "").strip()
    token_value = (token or "").strip()
    if not domain_value or not token_value:
        return None
    if not domain_value.startswith(("http://", "https://")):
        domain_value = f"https://{domain_value}"
    return f"{domain_value.rstrip('/')}/sub/{token_value}"


def _subscription_clients_hint() -> str:
    return (
        "<blockquote>Одна ссылка для обоих приложений.\n"
        "Выберите приложение кнопкой ниже — подписка откроется в нём автоматически."
        "</blockquote>"
    )


def _device_subscription_guide(title: str, install_text: str) -> str:
    return (
        f"<b>{title}</b>\n\n"
        f"<b>1. Установите приложение</b>\n{install_text}\n\n"
        "<b>2. Выберите способ подключения</b>\n"
        "• Нажмите <b>🔌 Happ</b> — приложение откроется и предложит добавить подписку.\n"
        "• Нажмите <b>📲 Incy</b> — приложение откроется сразу на импорте подписки.\n\n"
        "<b>3. Подтвердите импорт</b>\n"
        "Разрешите открыть выбранное приложение и подтвердите добавление подписки.\n\n"
        "<b>4. Подключитесь</b>\n"
        "Дождитесь появления списка серверов, выберите сервер и включите VPN. "
        "Если список не появился, обновите подписку внутри приложения.\n\n"
        "<b>Если приложение не открылось:</b> зайдите в «Мой профиль» → "
        "«Показать ссылку», скопируйте URL и добавьте его в приложении вручную "
        "как подписку."
    )


def _active_subscription_token(user_id: int) -> str | None:
    paid_keys = get_active_paid_keys(user_id)
    trial_keys = get_active_trial_keys(user_id)
    if not has_active_global_access(paid_keys, trial_keys):
        return None
    return get_or_create_subscription_token(user_id)


def _build_payment_context(
    service_type: str | None, host_name: str | None
) -> str | None:
    """Build context_key string for payment rule lookup."""
    if not service_type or not host_name:
        return None
    if service_type == "mtg":
        return f"mtg:{host_name}"
    if host_name == "ALL":
        return "global"
    return f"xui:{host_name}"


def _is_placeholder_receipt_email(email: str | None) -> bool:
    return (email or "").strip().lower() in {
        "",
        "example@example.com",
        "test@example.com",
    }


def _get_valid_receipt_email() -> str | None:
    email = (get_setting("receipt_email") or "").strip()
    if not is_valid_email(email) or _is_placeholder_receipt_email(email):
        return None
    return email


def _get_valid_user_receipt_email(user_id: int) -> str | None:
    user_data = get_user(user_id) or {}
    email = (user_data.get("receipt_email") or "").strip()
    if not is_valid_email(email) or _is_placeholder_receipt_email(email):
        return None
    return email


def _is_payment_method_configured(method: str) -> bool:
    if get_setting(f"{method}_enabled") != "true":
        return False
    if method == "yookassa":
        has_credentials = bool(
            get_setting("yookassa_shop_id") and get_setting("yookassa_secret_key")
        )
        can_collect_receipt_email = (
            str(get_setting("email_prompt_enabled")).lower() == "true"
            or _get_valid_receipt_email() is not None
        )
        return has_credentials and can_collect_receipt_email
    if method == "cryptobot":
        return bool(get_setting("cryptobot_token"))
    if method == "stars":
        try:
            return Decimal(str(get_setting("stars_rub_per_star") or "0")) > 0
        except Exception:
            return False
    if method == "p2p":
        return True
    return False


def _get_vpn_purchase_plans() -> list[dict]:
    plans_for_display: list[dict] = []

    enable_global = get_setting("enable_global_plans")
    is_global_enabled = True if not enable_global or enable_global == "true" else False

    if is_global_enabled:
        for plan in get_plans_for_host("ALL", service_type="xui"):
            plan_copy = dict(plan)
            plan_copy["host_name"] = "ALL"
            plan_copy["display_name"] = (
                f"🌍 {plan_copy['plan_name']} · Все серверы — {plan_copy['price']:.0f} ₽"
            )
            plans_for_display.append(plan_copy)

    plans_for_display.sort(
        key=lambda item: (
            int(item.get("months") or 0),
            str(item.get("plan_name") or ""),
        )
    )
    return plans_for_display


def _is_subscription_reminder_message(message: types.Message | None) -> bool:
    if not message:
        return False
    text = message.text or message.caption or ""
    return (
        "глобальной подписки" in text
        or "Ваша глобальная подписка истекла" in text
        or "Дата окончания:" in text
    )


async def _show_vpn_purchase_plans(
    callback: types.CallbackQuery, action: str = "new", key_id: int = 0
):
    plans = _get_vpn_purchase_plans()
    if not plans:
        await callback.message.edit_text(
            "❌ В данный момент нет доступных тарифов для покупки."
        )
        return

    await callback.message.edit_text(
        "Выберите тариф:",
        reply_markup=keyboards.create_plans_keyboard(
            plans=plans, action=action, host_name="", key_id=key_id
        ),
    )


async def _show_global_purchase_plans(
    callback: types.CallbackQuery,
    *,
    keep_source_message: bool = False,
):
    plans = get_plans_for_host("ALL", service_type="xui")
    if not plans:
        text = "❌ Для глобальной подписки сейчас не настроены тарифы."
        if keep_source_message:
            await callback.message.answer(text)
        else:
            await callback.message.edit_text(text)
        return

    text = "🌍 Выберите тариф единой VPN подписки:"
    reply_markup = keyboards.create_plans_keyboard(
        plans, action="new", host_name="ALL", key_id=0
    )
    if keep_source_message:
        await callback.message.answer(text, reply_markup=reply_markup)
    else:
        await callback.message.edit_text(text, reply_markup=reply_markup)


logger = logging.getLogger(__name__)
admin_router = Router()
user_router = Router()
_LAST_MAIN_MENU_MESSAGE_ID: dict[int, int] = {}


class KeyPurchase(StatesGroup):
    waiting_for_host_selection = State()
    waiting_for_plan_selection = State()


class Onboarding(StatesGroup):
    waiting_for_subscription_and_agreement = State()


class PaymentProcess(StatesGroup):
    waiting_for_email = State()
    waiting_for_payment_method = State()


class PromoCodeProcess(StatesGroup):
    waiting_for_code = State()


def get_active_payment_methods(
    context_key: str | None = None, plan_id: int | None = None
) -> Dict[str, bool]:
    """
    Return active payment methods, optionally filtered by context rules.
    Priority (highest wins): plan rule > context (host/product) rule > global setting.
    context_key examples: 'global', 'xui:Сервер Riga', 'mtg:finland'
    """
    methods: Dict[str, bool] = {}

    # --- Global settings (base layer) ---
    if _is_payment_method_configured("yookassa"):
        methods["yookassa"] = True
    if _is_payment_method_configured("stars"):
        methods["stars"] = True
    if _is_payment_method_configured("cryptobot"):
        methods["cryptobot"] = True
    if _is_payment_method_configured("p2p"):
        methods["p2p"] = True

    # --- Context rules (host/product layer) ---
    if context_key:
        ctx_rules = get_payment_rules_for_context(context_key)
        if ctx_rules is not None:
            for method, enabled in ctx_rules.items():
                if not enabled:
                    methods.pop(method, None)
                elif enabled and _is_payment_method_configured(method):
                    methods[method] = True

    # --- Plan rules (most specific, highest priority) ---
    if plan_id:
        plan_rules = get_payment_rules_for_context(f"plan:{plan_id}")
        if plan_rules is not None:
            for method, enabled in plan_rules.items():
                if not enabled:
                    methods.pop(method, None)
                elif enabled and _is_payment_method_configured(method):
                    methods[method] = True

    return methods


def has_active_global_subscription(active_paid_keys: list[dict]) -> bool:
    """Detect active global subscription based on global plan ids and non-expired keys."""
    try:
        global_plan_ids = get_global_plan_ids()
    except Exception as e:
        logger.warning(f"Error getting global plan IDs: {e}")
        global_plan_ids = set()

    enabled_xui_hosts = get_enabled_xui_host_names()
    for key in active_paid_keys:
        if key.get("host_name") in enabled_xui_hosts and is_global_xui_key(
            key, global_plan_ids
        ):
            return True
    return False


def get_active_trial_keys(user_id: int) -> list[dict]:
    now = time_utils.get_msk_now()
    enabled_xui_hosts = get_enabled_xui_host_names()
    active_keys: list[dict] = []
    for key in get_user_trial_keys(user_id):
        if (
            key.get("service_type", "xui") != "xui"
            or key.get("host_name") not in enabled_xui_hosts
        ):
            continue
        expiry_dt = time_utils.parse_iso_to_msk(key.get("expiry_date"))
        if expiry_dt and expiry_dt > now:
            active_keys.append(key)
    return _dedupe_paid_keys_by_host(active_keys)


def has_active_global_trial(active_trial_keys: list[dict]) -> bool:
    return bool(active_trial_keys)


def has_active_global_access(
    active_paid_keys: list[dict], active_trial_keys: list[dict] | None = None
) -> bool:
    return has_active_global_subscription(active_paid_keys) or has_active_global_trial(
        active_trial_keys or []
    )


def _find_existing_xui_key_for_host(user_id: int, host_name: str) -> dict | None:
    paid_match = None
    trial_match = None
    for key in get_user_keys(user_id):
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


def _dedupe_paid_keys_by_host(keys: list[dict]) -> list[dict]:
    """Keep a single paid key per host (the one with the latest expiry)."""
    best_by_host: dict[str, dict] = {}

    def _expiry_ts(raw_value) -> float:
        dt = time_utils.parse_iso_to_msk(raw_value)
        return dt.timestamp() if dt else 0.0

    for key in keys:
        host_name = key.get("host_name")
        if not host_name:
            continue
        prev = best_by_host.get(host_name)
        if not prev or _expiry_ts(key.get("expiry_date")) >= _expiry_ts(
            prev.get("expiry_date")
        ):
            best_by_host[host_name] = key

    return list(best_by_host.values())


def get_active_paid_keys(user_id: int) -> list[dict]:
    now = time_utils.get_msk_now()
    active_keys: list[dict] = []
    for key in get_user_paid_keys(user_id):
        expiry_dt = time_utils.parse_iso_to_msk(key.get("expiry_date"))
        if expiry_dt and expiry_dt > now:
            active_keys.append(key)
    return _dedupe_paid_keys_by_host(active_keys)


def get_active_global_paid_keys(user_id: int) -> list[dict]:
    try:
        global_plan_ids = get_global_plan_ids()
    except Exception as e:
        logger.warning(f"Error getting global plan IDs: {e}")
        global_plan_ids = set()

    enabled_xui_hosts = get_enabled_xui_host_names()
    return [
        key
        for key in get_active_paid_keys(user_id)
        if key.get("host_name") in enabled_xui_hosts
        and is_global_xui_key(key, global_plan_ids)
    ]


def has_ever_purchased_vpn_subscription(user_id: int) -> bool:
    """Trial is only for users who have never bought VPN access."""
    # Aggregate spend/months include MTG proxy purchases.  They must not make
    # an otherwise eligible user lose the VPN trial.
    for key in get_user_paid_keys(user_id):
        if key.get("service_type", "xui") != "mtg":
            return True
    return has_paid_vpn_transaction(user_id)


def _plan_snapshot(plan: dict) -> dict:
    """Fields required to fulfil an invoice even if the plan later changes."""
    return {
        "months": int(plan["months"]),
        "service_type": str(plan.get("service_type") or "xui"),
        "plan_name": str(plan.get("plan_name") or f"{plan['months']} мес."),
    }


def _calculate_plan_quote(plan: dict, user_data: dict | None) -> tuple[Decimal, bool]:
    """Return an authoritative server-side RUB quote for a payment method."""
    base_price = Decimal(str(plan["price"]))
    final_price = base_price
    user_data = user_data or {}
    if user_data.get("referred_by") and user_data.get("total_spent", 0) == 0:
        try:
            discount_percentage = Decimal(
                str(get_setting("referral_discount") or "0")
            )
        except (InvalidOperation, TypeError, ValueError):
            discount_percentage = Decimal("0")
        if Decimal("0") < discount_percentage < Decimal("100"):
            discount_amount = (
                base_price * discount_percentage / Decimal("100")
            ).quantize(Decimal("0.01"))
            final_price = base_price - discount_amount
    return final_price, final_price < base_price


def _validate_plan_selection(
    plan: dict | None,
    *,
    host_name: str,
    action: str,
    key_id: int,
    user_id: int,
) -> tuple[bool, str]:
    """Validate callback fields against authoritative plan/key records."""
    if not plan:
        return False, "Тариф не найден. Откройте список тарифов заново."
    if action not in {"new", "extend"}:
        return False, "Некорректное действие с тарифом."

    plan_host = str(plan.get("host_name") or "")
    service_type = str(plan.get("service_type") or "xui")
    if service_type == "xui":
        if host_name != "ALL" or plan_host != "ALL":
            return False, "Этот VPN-тариф не относится к единой подписке."
    elif service_type == "mtg":
        if not host_name or host_name != plan_host:
            return False, "Тариф не относится к выбранному прокси-серверу."
    else:
        return False, "Неизвестный тип услуги."

    if action == "new":
        if key_id != 0:
            return False, "Некорректный идентификатор нового подключения."
        return True, ""

    key = get_key_by_id(key_id)
    if not key or int(key.get("user_id") or 0) != int(user_id):
        return False, "Ключ для продления не найден или принадлежит другому пользователю."
    if str(key.get("service_type") or "xui") != service_type:
        return False, "Тип ключа не совпадает с выбранным тарифом."
    if service_type == "mtg" and str(key.get("host_name") or "") != host_name:
        return False, "Ключ и тариф относятся к разным прокси-серверам."
    return True, ""


def _validate_payment_state_plan(
    plan: dict | None, data: dict, user_id: int
) -> tuple[bool, str]:
    """Revalidate persisted FSM fields immediately before invoice creation."""
    try:
        return _validate_plan_selection(
            plan,
            host_name=str(data.get("host_name") or ""),
            action=str(data.get("action") or ""),
            key_id=int(data.get("key_id") or 0),
            user_id=user_id,
        )
    except (TypeError, ValueError):
        return False, "Некорректные параметры покупки."


def _get_stars_transaction(payment_id: str) -> dict | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT payment_id, user_id, status, metadata
                FROM transactions
                WHERE payment_id = ?
                """,
                (payment_id,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            transaction = dict(row)
            try:
                transaction["metadata_dict"] = json.loads(
                    transaction.get("metadata") or "{}"
                )
            except json.JSONDecodeError:
                transaction["metadata_dict"] = {}
            return transaction
    except sqlite3.Error as e:
        logger.error(f"Stars: Failed to load transaction {payment_id}: {e}")
        return None


def _get_transaction_status(payment_id: str) -> str | None:
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT status FROM transactions WHERE payment_id = ?", (payment_id,)
            )
            row = cursor.fetchone()
            return row[0] if row else None
    except sqlite3.Error as e:
        logger.error(f"Failed to get transaction status for {payment_id}: {e}")
        return None


def _cryptobot_build_payload(payment_id: str) -> str:
    return json.dumps({"tx_id": payment_id}, separators=(",", ":"), ensure_ascii=True)


def _stars_complete_transaction(
    payment_id: str,
    paid_stars: int,
    telegram_payment_charge_id: str | None,
    payer_user_id: int,
) -> dict | None:
    try:
        if paid_stars <= 0:
            logger.error(
                f"Stars: Invalid paid_stars={paid_stars} for payment {payment_id}"
            )
            return None

        metadata = reserve_pending_transaction(
            payment_id,
            payment_method="Telegram Stars",
            amount_currency=int(paid_stars),
            currency_name="XTR",
            allowed_statuses=("pending", "expired"),
        )
        if metadata is None:
            return None
        expected_stars = metadata.get("expected_stars_amount")
        try:
            if expected_stars is not None and int(expected_stars) != int(paid_stars):
                logger.error(
                    "Stars: Amount mismatch for %s: paid=%s expected=%s",
                    payment_id,
                    paid_stars,
                    expected_stars,
                )
                finalize_reserved_transaction(
                    payment_id,
                    success=False,
                    metadata=metadata,
                    payment_method="Telegram Stars",
                    amount_currency=int(paid_stars),
                    currency_name="XTR",
                )
                return None
        except (TypeError, ValueError):
            logger.error(
                "Stars: Invalid expected_stars_amount=%r for payment %s",
                expected_stars,
                payment_id,
            )
            finalize_reserved_transaction(
                payment_id,
                success=False,
                metadata=metadata,
                payment_method="Telegram Stars",
                amount_currency=int(paid_stars),
                currency_name="XTR",
            )
            return None

        if int(metadata.get("user_id") or 0) != int(payer_user_id):
            logger.error(
                "Stars: Payer mismatch for %s: payer=%s owner=%s",
                payment_id,
                payer_user_id,
                metadata.get("user_id"),
            )
            finalize_reserved_transaction(
                payment_id,
                success=False,
                metadata=metadata,
                payment_method="Telegram Stars",
                amount_currency=int(paid_stars),
                currency_name="XTR",
            )
            return None

        if telegram_payment_charge_id:
            metadata["telegram_payment_charge_id"] = telegram_payment_charge_id
        metadata["paid_stars"] = int(paid_stars)
        metadata["payment_method"] = "Telegram Stars"
        metadata["provider_payment_id"] = payment_id
        if not update_reserved_transaction_metadata(payment_id, metadata):
            finalize_reserved_transaction(
                payment_id,
                success=False,
                metadata=metadata,
                payment_method="Telegram Stars",
                amount_currency=int(paid_stars),
                currency_name="XTR",
            )
            return None
        return metadata
    except Exception as e:
        logger.error(f"Stars: Failed to complete transaction {payment_id}: {e}")
        return None


class Broadcast(StatesGroup):
    waiting_for_message = State()
    waiting_for_button_option = State()
    waiting_for_button_text = State()
    waiting_for_button_url = State()
    waiting_for_confirmation = State()


class WithdrawStates(StatesGroup):
    waiting_for_details = State()


def is_valid_email(email: str) -> bool:
    pattern = r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$"
    return re.match(pattern, email) is not None


async def show_main_menu(message: types.Message, edit_message: bool = False):
    user_id = message.chat.id
    user_db_data = get_user(user_id)
    user_keys = get_user_keys(user_id)

    trial_available = not (
        user_db_data and user_db_data.get("trial_used")
    ) and not has_ever_purchased_vpn_subscription(user_id)
    is_admin = _is_admin(user_id)

    text = "🏠 <b>Главное меню</b>"
    keyboard = keyboards.create_main_menu_keyboard(user_keys, trial_available, is_admin)

    if edit_message:
        try:
            await message.edit_text(text, reply_markup=keyboard)
            _LAST_MAIN_MENU_MESSAGE_ID[user_id] = message.message_id
        except TelegramBadRequest:
            pass
    else:
        prev_menu_msg_id = _LAST_MAIN_MENU_MESSAGE_ID.get(user_id)
        if prev_menu_msg_id:
            try:
                await message.bot.delete_message(
                    chat_id=user_id, message_id=prev_menu_msg_id
                )
            except Exception:
                # Old menu message may already be deleted or not editable anymore.
                pass

        sent = await message.answer(text, reply_markup=keyboard)
        _LAST_MAIN_MENU_MESSAGE_ID[user_id] = sent.message_id


def registration_required(f):
    @wraps(f)
    async def decorated_function(event: types.Update, *args, **kwargs):
        user_id = event.from_user.id
        user_data = get_user(user_id)
        if user_data:
            try:
                return await f(event, *args, **kwargs)
            except TelegramBadRequest as e:
                if "message is not modified" in str(e).lower():
                    return
                raise
        else:
            message_text = (
                "Пожалуйста, для начала работы со мной, отправьте команду /start"
            )
            if isinstance(event, types.CallbackQuery):
                await event.answer(message_text, show_alert=True)
            else:
                await event.answer(message_text)

    return decorated_function


def get_user_router() -> Router:
    user_router = Router()

    @user_router.message(CommandStart())
    async def start_handler(
        message: types.Message, state: FSMContext, bot: Bot, command: CommandObject
    ):
        user_id = message.from_user.id
        username = message.from_user.username or message.from_user.full_name
        referrer_id = None

        if command.args and command.args.startswith("ref_"):
            try:
                potential_referrer_id = int(command.args.split("_")[1])
                if potential_referrer_id != user_id:
                    referrer_id = potential_referrer_id
                    logger.info(f"New user {user_id} was referred by {referrer_id}")
            except (IndexError, ValueError):
                logger.warning(f"Invalid referral code received: {command.args}")

        register_user_if_not_exists(user_id, username, referrer_id)
        user_id = message.from_user.id
        username = message.from_user.username or message.from_user.full_name
        user_data = get_user(user_id)

        if user_data and user_data.get("agreed_to_terms"):
            if command.args == "renew":
                plans = get_plans_for_host("ALL", service_type="xui")
                if not plans:
                    await message.answer(
                        "❌ Для глобальной подписки сейчас не настроены тарифы.",
                        reply_markup=keyboards.main_reply_keyboard,
                    )
                    return
                await message.answer(
                    "🌍 Выберите тариф для продления VPN-подписки:",
                    reply_markup=keyboards.create_plans_keyboard(
                        plans, action="new", host_name="ALL", key_id=0
                    ),
                )
                return
            await message.answer(
                "Привет, солнышко ☀️",
                reply_markup=keyboards.main_reply_keyboard,
            )
            await show_main_menu(message)
            return

        terms_url = get_setting("terms_url")
        privacy_url = get_setting("privacy_url")
        channel_url = get_setting("channel_url")

        is_subscription_forced = get_setting("force_subscription") == "true"

        show_welcome_screen = (is_subscription_forced and channel_url) or (
            terms_url or privacy_url
        )

        if not show_welcome_screen:
            set_terms_agreed(user_id)
            await show_main_menu(message)
            return

        welcome_parts = ["<b>Добро пожаловать!</b>\n"]

        if is_subscription_forced and channel_url:
            welcome_parts.append(
                "Для доступа ко всем функциям, пожалуйста, подпишитесь на наш канал.\n"
            )

        if terms_url and privacy_url:
            welcome_parts.append(
                "Также необходимо ознакомиться с нашими Условиями использования и Политикой конфиденциальности."
            )
        elif terms_url:
            welcome_parts.append(
                "Также необходимо ознакомиться и принять наши Условия использования."
            )
        elif privacy_url:
            welcome_parts.append(
                "Также необходимо ознакомиться с нашей Политикой конфиденциальности."
            )

        welcome_parts.append("\nПосле этого нажмите кнопку ниже.")
        final_text = "\n".join(welcome_parts)

        await message.answer(
            final_text,
            reply_markup=keyboards.create_welcome_keyboard(
                channel_url=channel_url,
                is_subscription_forced=is_subscription_forced,
                terms_url=terms_url,
                privacy_url=privacy_url,
            ),
            disable_web_page_preview=True,
        )
        await state.set_state(Onboarding.waiting_for_subscription_and_agreement)

    @user_router.callback_query(
        Onboarding.waiting_for_subscription_and_agreement,
        F.data == "check_subscription_and_agree",
    )
    async def check_subscription_handler(
        callback: types.CallbackQuery, state: FSMContext, bot: Bot
    ):
        user_id = callback.from_user.id
        channel_url = get_setting("channel_url")
        is_subscription_forced = get_setting("force_subscription") == "true"

        if not is_subscription_forced or not channel_url:
            await process_successful_onboarding(callback, state)
            return

        try:
            if "@" not in channel_url and "t.me/" not in channel_url:
                logger.error(
                    f"Неверный формат URL канала для обязательной подписки: {channel_url}."
                )
                await callback.answer(
                    "Проверка подписки временно недоступна из-за ошибки настройки канала. Обратитесь в поддержку.",
                    show_alert=True,
                )
                return

            channel_id = (
                "@" + channel_url.split("/")[-1]
                if "t.me/" in channel_url
                else channel_url
            )
            member = await bot.get_chat_member(chat_id=channel_id, user_id=user_id)

            if member.status in [
                ChatMemberStatus.MEMBER,
                ChatMemberStatus.ADMINISTRATOR,
                ChatMemberStatus.CREATOR,
            ]:
                await process_successful_onboarding(callback, state)
            else:
                await callback.answer(
                    "Вы еще не подписались на канал. Пожалуйста, подпишитесь и попробуйте снова.",
                    show_alert=True,
                )

        except Exception as e:
            logger.error(
                f"Ошибка при проверке подписки для user_id {user_id} на канал {channel_url}: {e}"
            )
            await callback.answer(
                "Не удалось проверить подписку. Убедитесь, что бот является администратором канала. Попробуйте позже.",
                show_alert=True,
            )

    @user_router.message(Onboarding.waiting_for_subscription_and_agreement)
    async def onboarding_fallback_handler(message: types.Message):
        await message.answer(
            "Пожалуйста, выполните требуемые действия и нажмите на кнопку в сообщении выше."
        )

    @user_router.message(F.text == "🏠 Главное меню")
    @registration_required
    async def main_menu_handler(message: types.Message, state: FSMContext):
        await state.clear()
        try:
            await message.delete()
        except Exception:
            pass
        await show_main_menu(message)

    @user_router.callback_query(F.data.startswith("global_qr_"))
    async def show_qr_token_handler(callback: types.CallbackQuery, bot: Bot):
        token = callback.data[len("global_qr_") :]
        domain = get_setting("domain")
        user_id = callback.from_user.id
        expected_token = get_or_create_subscription_token(user_id)
        active_paid_keys = get_active_paid_keys(user_id)
        active_trial_keys = get_active_trial_keys(user_id)

        if not domain:
            await callback.answer("Домен не настроен", show_alert=True)
            return

        if not has_active_global_access(active_paid_keys, active_trial_keys):
            await callback.answer("У вас нет активной подписки.", show_alert=True)
            return

        if not expected_token or token != expected_token:
            await callback.answer(
                "Ссылка подписки недействительна. Откройте профиль и получите новую.",
                show_alert=True,
            )
            return

        if not domain.startswith("http"):
            sub_link = f"https://{domain}/sub/{token}"
        else:
            sub_link = f"{domain}/sub/{token}"

        img = qrcode.make(sub_link)
        bio = BytesIO()
        img.save(bio, "PNG")
        bio.seek(0)

        await bot.send_photo(
            chat_id=callback.from_user.id,
            photo=types.BufferedInputFile(bio.getvalue(), filename="qrcode.png"),
            caption="📱 <b>QR-код для подписки</b>",
        )
        await callback.answer()

    @user_router.callback_query(F.data.startswith("global_link_"))
    async def show_link_token_handler(callback: types.CallbackQuery):
        token = callback.data[len("global_link_") :]
        domain = get_setting("domain")
        user_id = callback.from_user.id
        expected_token = get_or_create_subscription_token(user_id)
        active_paid_keys = get_active_paid_keys(user_id)
        active_trial_keys = get_active_trial_keys(user_id)

        if not domain:
            await callback.answer("Домен не настроен", show_alert=True)
            return

        if not has_active_global_access(active_paid_keys, active_trial_keys):
            await callback.answer("У вас нет активной подписки.", show_alert=True)
            return

        if not expected_token or token != expected_token:
            await callback.answer(
                "Ссылка подписки недействительна. Откройте профиль и получите новую.",
                show_alert=True,
            )
            return

        sub_link = _build_subscription_link(domain, token)
        if not sub_link:
            await callback.answer(
                "Не удалось сформировать ссылку подписки.", show_alert=True
            )
            return

        await callback.message.answer(
            "🔗 <b>Ссылка-подписка:</b>\n"
            f"<code>{sub_link}</code>\n\n"
            f"{_subscription_clients_hint()}",
            reply_markup=keyboards.create_global_link_keyboard(sub_link, token),
            disable_web_page_preview=True,
        )
        await callback.answer()

    @user_router.callback_query(F.data == "global_howto")
    async def howto_vless_global_handler(callback: types.CallbackQuery):
        await callback.message.edit_text(
            "<b>🌍 Что такое глобальная подписка</b>\n\n"
            "Это одна ссылка вида <code>https://.../sub/...</code>, в которой уже собраны все ваши серверы.\n"
            "Она одинаково подходит для <a href='https://www.happ.su/main/ru'>Happ</a> и <a href='https://incy.cc'>Incy</a>.\n\n"
            "Нажмите <b>🔌 Happ</b> или <b>📲 Incy</b> — выбранное приложение сразу откроет добавление подписки.\n\n"
            "После импорта выберите любой сервер и подключитесь.\n\n"
            "<b>Важно:</b> обычный ключ <code>vless://</code> добавляет один сервер,\n"
            "а ссылка <code>https://.../sub/...</code> добавляет сразу всю подписку целиком.",
            reply_markup=keyboards.create_howto_vless_keyboard(
                _active_subscription_token(callback.from_user.id)
            ),
        )

    @user_router.callback_query(F.data == "back_to_main_menu")
    @registration_required
    async def back_to_main_menu_handler(
        callback: types.CallbackQuery, state: FSMContext
    ):
        await callback.answer()
        await state.clear()
        await show_main_menu(callback.message, edit_message=True)

    @user_router.callback_query(F.data == "show_profile")
    @registration_required
    async def profile_handler_callback(callback: types.CallbackQuery):
        await callback.answer()
        user_id = callback.from_user.id
        user_db_data = get_user(user_id)
        all_keys = get_user_keys(user_id)
        paid_keys = get_user_paid_keys(user_id)
        trial_keys = get_user_trial_keys(user_id)
        if not user_db_data:
            await callback.answer(
                "Не удалось получить данные профиля.", show_alert=True
            )
            return
        username = html.bold(user_db_data.get("username", "Пользователь"))
        total_spent = user_db_data.get("total_spent", 0)
        now = time_utils.get_msk_now()

        # Separate xui VPN keys and MTG proxy keys
        xui_paid_keys = [k for k in paid_keys if k.get("service_type", "xui") == "xui"]
        mtg_keys = [k for k in all_keys if k.get("service_type") == "mtg"]

        active_paid_keys = []
        for key in xui_paid_keys:
            dt = time_utils.parse_iso_to_msk(key.get("expiry_date"))
            if dt and dt > now:
                active_paid_keys.append(key)
        active_paid_keys = _dedupe_paid_keys_by_host(active_paid_keys)
        active_global_paid_keys = get_active_global_paid_keys(user_id)

        active_trial_keys = get_active_trial_keys(user_id)

        # VPN status only from xui keys
        active_xui_keys = []
        for key in xui_paid_keys + trial_keys:
            dt = time_utils.parse_iso_to_msk(key.get("expiry_date"))
            if dt and dt > now:
                active_xui_keys.append(key)

        active_mtg_keys = []
        for key in mtg_keys:
            dt = time_utils.parse_iso_to_msk(key.get("expiry_date"))
            if dt and dt > now:
                active_mtg_keys.append(key)

        is_global_active = has_active_global_access(active_paid_keys, active_trial_keys)
        profile_vpn_link = None
        profile_link_label = None

        subscription_token = user_db_data.get("subscription_token")
        if not subscription_token:
            subscription_token = get_or_create_subscription_token(user_id)
        domain = get_setting("domain")

        if is_global_active:
            profile_vpn_link = _build_subscription_link(domain, subscription_token)
            if profile_vpn_link:
                profile_link_label = "Ссылка подписки"

        # ── Build profile card with blockquote sections ───────────────────────
        parts = [f"👤 <b>{username}</b>\n"]

        # VPN card
        if active_global_paid_keys:
            min_exp = min(
                time_utils.parse_iso_to_msk(k["expiry_date"])
                for k in active_global_paid_keys
                if k.get("expiry_date")
            )
            time_left = min_exp - now
            exp_str = time_utils.format_msk(min_exp, "%d.%m.%Y")
            parts.append(
                f"<blockquote>🔒 <b>Подписка</b>  ✅ активна\n"
                f"до {exp_str}  ·  осталось {time_left.days} дн.</blockquote>"
            )
        elif active_trial_keys:
            best_trial = max(
                active_trial_keys,
                key=lambda k: time_utils.parse_iso_to_msk(k["expiry_date"]),
            )
            exp_dt = time_utils.parse_iso_to_msk(best_trial["expiry_date"])
            exp_str = time_utils.format_msk(exp_dt, "%d.%m.%Y")
            time_left = exp_dt - now
            parts.append(
                f"<blockquote>🔒 <b>Подписка</b>  🎁 пробный\n"
                f"до {exp_str}  ·  осталось {time_left.days} дн.</blockquote>"
            )
        elif xui_paid_keys or trial_keys:
            parts.append("<blockquote>🔒 <b>Подписка</b>  ❌ истёкла</blockquote>")
        else:
            parts.append(
                "<blockquote>🔒 <b>Подписка</b>  — не приобретена</blockquote>"
            )

        # Proxy card
        if active_mtg_keys:
            best_proxy = max(
                active_mtg_keys,
                key=lambda k: time_utils.parse_iso_to_msk(k["expiry_date"]),
            )
            exp_dt = time_utils.parse_iso_to_msk(best_proxy["expiry_date"])
            exp_str = time_utils.format_msk(exp_dt, "%d.%m.%Y")
            time_left = exp_dt - now
            parts.append(
                f"<blockquote>📡 <b>Telegram Proxy</b>  ✅ активен\n"
                f"до {exp_str}  ·  осталось {time_left.days} дн.</blockquote>"
            )
        elif mtg_keys:
            parts.append("<blockquote>📡 <b>Telegram Proxy</b>  ❌ истёк</blockquote>")

        parts.append(
            f"\n💰 Потрачено: <b>{total_spent:,.0f} ₽</b>".replace(",", "\u202f")
        )
        if profile_vpn_link and profile_link_label:
            parts.append(
                f"\n🔗 <b>{profile_link_label}:</b>\n<code>{profile_vpn_link}</code>"
            )
            parts.append("\n🔌 <b>Подключить:</b>")

        final_text = "\n".join(parts)

        # ── Keyboard: context-aware, minimal ─────────────────────────────────
        profile_kb = InlineKeyboardBuilder()

        if is_global_active and subscription_token:
            client_buttons = []
            happ_url = keyboards.build_happ_redirect_url(subscription_token)
            if happ_url:
                client_buttons.append(
                    types.InlineKeyboardButton(text="🔌 Happ", url=happ_url)
                )
            incy_url = keyboards.build_incy_redirect_url(subscription_token)
            if incy_url:
                client_buttons.append(
                    types.InlineKeyboardButton(text="📲 Incy", url=incy_url)
                )
            if client_buttons:
                profile_kb.row(*client_buttons)
            profile_kb.row(
                types.InlineKeyboardButton(
                    text="🔗 Показать ссылку",
                    callback_data=f"global_link_{subscription_token}",
                )
            )
        if active_paid_keys or active_trial_keys or xui_paid_keys or trial_keys:
            profile_kb.row(
                types.InlineKeyboardButton(
                    text="📦 Мои подписки", callback_data="manage_keys"
                )
            )
        if mtg_keys:
            label = "📡 Мой Proxy" if active_mtg_keys else "📡 Продлить Proxy"
            profile_kb.row(
                types.InlineKeyboardButton(
                    text=label, callback_data="show_proxy_keys"
                )
            )
        profile_kb.row(
            types.InlineKeyboardButton(
                text="🏠 В меню", callback_data="back_to_main_menu"
            )
        )
        await callback.message.edit_text(
            final_text, reply_markup=profile_kb.as_markup()
        )

    @user_router.callback_query(F.data == "start_broadcast")
    @registration_required
    async def start_broadcast_handler(callback: types.CallbackQuery, state: FSMContext):
        if not _is_admin(callback.from_user.id):
            await callback.answer("У вас нет прав.", show_alert=True)
            return

        await callback.answer()
        await callback.message.edit_text(
            "Пришлите сообщение, которое вы хотите разослать всем пользователям.\n"
            "Вы можете использовать форматирование (<b>жирный</b>, <i>курсив</i>).\n"
            "Также поддерживаются фото, видео и документы.\n",
            reply_markup=keyboards.create_broadcast_cancel_keyboard(),
        )
        await state.set_state(Broadcast.waiting_for_message)

    @user_router.message(Broadcast.waiting_for_message)
    async def broadcast_message_received_handler(
        message: types.Message, state: FSMContext
    ):
        message_dict = message.model_dump(mode="json", exclude_unset=True)
        await state.update_data(message_to_send=json.dumps(message_dict))

        await message.answer(
            "Сообщение получено. Хотите добавить к нему кнопку со ссылкой?",
            reply_markup=keyboards.create_broadcast_options_keyboard(),
        )
        await state.set_state(Broadcast.waiting_for_button_option)

    @user_router.callback_query(
        Broadcast.waiting_for_button_option, F.data == "broadcast_add_button"
    )
    async def add_button_prompt_handler(
        callback: types.CallbackQuery, state: FSMContext
    ):
        await callback.answer()
        await callback.message.edit_text(
            "Хорошо. Теперь отправьте мне текст для кнопки.",
            reply_markup=keyboards.create_broadcast_cancel_keyboard(),
        )
        await state.set_state(Broadcast.waiting_for_button_text)

    @user_router.message(Broadcast.waiting_for_button_text)
    async def button_text_received_handler(message: types.Message, state: FSMContext):
        await state.update_data(button_text=message.text)
        await message.answer(
            "Текст кнопки получен. Теперь отправьте ссылку (URL), куда она будет вести.",
            reply_markup=keyboards.create_broadcast_cancel_keyboard(),
        )
        await state.set_state(Broadcast.waiting_for_button_url)

    @user_router.message(Broadcast.waiting_for_button_url)
    async def button_url_received_handler(
        message: types.Message, state: FSMContext, bot: Bot
    ):
        url_to_check = message.text

        is_valid = await is_url_reachable(url_to_check)

        if not is_valid:
            await message.answer(
                "❌ **Ссылка не прошла проверку.**\n\n"
                "Пожалуйста, убедитесь, что:\n"
                "1. Ссылка начинается с `http://` или `https://`.\n"
                "2. Доменное имя корректно (например, `example.com`).\n"
                "3. Сайт доступен в данный момент.\n\n"
                "Попробуйте еще раз."
            )
            return

        await state.update_data(button_url=url_to_check)
        await show_broadcast_preview(message, state, bot)

    @user_router.callback_query(
        Broadcast.waiting_for_button_option, F.data == "broadcast_skip_button"
    )
    async def skip_button_handler(
        callback: types.CallbackQuery, state: FSMContext, bot: Bot
    ):
        await callback.answer()
        await state.update_data(button_text=None, button_url=None)
        await show_broadcast_preview(callback.message, state, bot)

    async def show_broadcast_preview(
        message: types.Message, state: FSMContext, bot: Bot
    ):
        data = await state.get_data()
        message_json = data.get("message_to_send")
        original_message = types.Message.model_validate_json(message_json)

        button_text = data.get("button_text")
        button_url = data.get("button_url")

        preview_keyboard = None
        if button_text and button_url:
            builder = InlineKeyboardBuilder()
            builder.button(text=button_text, url=button_url)
            preview_keyboard = builder.as_markup()

        await message.answer(
            "Вот так будет выглядеть ваше сообщение. Отправляем?",
            reply_markup=keyboards.create_broadcast_confirmation_keyboard(),
        )

        await bot.copy_message(
            chat_id=message.chat.id,
            from_chat_id=original_message.chat.id,
            message_id=original_message.message_id,
            reply_markup=preview_keyboard,
        )

        await state.set_state(Broadcast.waiting_for_confirmation)

    @user_router.callback_query(
        Broadcast.waiting_for_confirmation, F.data == "confirm_broadcast"
    )
    async def confirm_broadcast_handler(
        callback: types.CallbackQuery, state: FSMContext, bot: Bot
    ):
        if not _is_admin(callback.from_user.id):
            await callback.answer("У вас нет прав.", show_alert=True)
            return
        await callback.message.edit_text(
            "⏳ Начинаю рассылку... Это может занять некоторое время."
        )

        data = await state.get_data()
        message_json = data.get("message_to_send")
        original_message = types.Message.model_validate_json(message_json)

        button_text = data.get("button_text")
        button_url = data.get("button_url")

        final_keyboard = None
        if button_text and button_url:
            builder = InlineKeyboardBuilder()
            builder.button(text=button_text, url=button_url)
            final_keyboard = builder.as_markup()

        await state.clear()

        users = await asyncio.to_thread(get_all_users)
        logger.info(f"Broadcast: Starting to iterate over {len(users)} users.")

        sent_count = 0
        failed_count = 0
        banned_count = 0

        for user in users:
            user_id = user["telegram_id"]
            if user.get("is_banned"):
                banned_count += 1
                continue

            try:
                request = dict(
                    chat_id=user_id,
                    from_chat_id=original_message.chat.id,
                    message_id=original_message.message_id,
                    reply_markup=final_keyboard,
                )
                try:
                    await bot.copy_message(**request)
                except TelegramRetryAfter as error:
                    await asyncio.sleep(error.retry_after)
                    await bot.copy_message(**request)

                sent_count += 1
                await asyncio.sleep(0.1)
            except Exception as e:
                failed_count += 1
                logger.warning(
                    f"Failed to send broadcast message to user {user_id}: {e}"
                )

        await callback.message.answer(
            f"✅ Рассылка завершена!\n\n"
            f"👍 Отправлено: {sent_count}\n"
            f"👎 Не удалось отправить: {failed_count}\n"
            f"🚫 Пропущено (забанены): {banned_count}"
        )
        await show_main_menu(callback.message)

    @user_router.callback_query(StateFilter(Broadcast), F.data == "cancel_broadcast")
    async def cancel_broadcast_handler(
        callback: types.CallbackQuery, state: FSMContext
    ):
        await callback.answer("Рассылка отменена.")
        await state.clear()
        await show_main_menu(callback.message, edit_message=True)

    @user_router.callback_query(F.data == "show_referral_program")
    @registration_required
    async def referral_program_handler(callback: types.CallbackQuery):
        await callback.answer()

        # Проверяем включена ли реферальная система
        if get_setting("enable_referrals") != "true":
            await callback.message.edit_text(
                "❌ Реферальная программа временно недоступна.",
                reply_markup=keyboards.create_back_to_menu_keyboard(),
            )
            return

        user_id = callback.from_user.id
        user_data = get_user(user_id)
        bot_username = (await callback.bot.get_me()).username

        referral_link = f"https://t.me/{bot_username}?start=ref_{user_id}"
        referral_count = get_referral_count(user_id)
        balance = user_data.get("referral_balance", 0)

        text = (
            "🤝 <b>Реферальная программа</b>\n\n"
            "Приглашайте друзей и получайте вознаграждение с <b>каждой</b> их покупки!\n\n"
            f"<b>Ваша реферальная ссылка:</b>\n<code>{referral_link}</code>\n\n"
            f"<b>Приглашено пользователей:</b> {referral_count}\n"
            f"<b>Ваш баланс:</b> {balance:.2f} RUB"
        )

        builder = InlineKeyboardBuilder()
        if balance >= 100:
            builder.button(
                text="💸 Оставить заявку на вывод", callback_data="withdraw_request"
            )
        builder.button(text="🏠 В меню", callback_data="back_to_main_menu")
        await callback.message.edit_text(text, reply_markup=builder.as_markup())

    @user_router.callback_query(F.data == "withdraw_request")
    @registration_required
    async def withdraw_request_handler(
        callback: types.CallbackQuery, state: FSMContext
    ):
        await callback.answer()
        await callback.message.edit_text(
            "Пожалуйста, отправьте ваши реквизиты для вывода (номер карты или номер телефона и банк):",
            reply_markup=keyboards.create_back_to_menu_keyboard(),
        )
        await state.set_state(WithdrawStates.waiting_for_details)

    @user_router.message(WithdrawStates.waiting_for_details)
    @registration_required
    async def process_withdraw_details(message: types.Message, state: FSMContext):
        user_id = message.from_user.id
        details = (message.text or "").strip()
        if not details:
            await message.answer("❌ Отправьте реквизиты текстовым сообщением.")
            return
        admin_ids = _get_admin_ids()
        if not admin_ids:
            await message.answer(
                "❌ Ошибка: Администратор не настроен. Обратитесь в поддержку."
            )
            await state.clear()
            return
        status, withdrawal = await asyncio.to_thread(open_referral_withdrawal, user_id)
        if status == "insufficient":
            await message.answer("❌ Ваш баланс менее 100 руб. Вывод недоступен.")
            await state.clear()
            return
        if withdrawal is None:
            await message.answer("❌ Не удалось сохранить заявку. Повторите отправку реквизитов.")
            return
        request_id = withdrawal["request_id"]
        amount = withdrawal["amount_kopecks"] / 100
        user = get_user(user_id) or {}
        text = (
            f"💸 <b>Заявка №{request_id} на вывод реферальных средств</b>\n"
            f"👤 Пользователь: @{html.quote(str(user.get('username') or 'N/A'))} "
            f"(ID: <code>{user_id}</code>)\n"
            f"💰 Сумма: <b>{amount:.2f} RUB</b>\n"
            f"📄 Реквизиты: <code>{html.quote(details)}</code>\n\n"
            f"/withdraw_yes_{request_id} /withdraw_no_{request_id}"
        )
        sent_count = await _send_to_admins(message.bot, text, parse_mode="HTML")
        if sent_count:
            await message.answer(
                "Ваша заявка отправлена администратору. Ожидайте ответа."
            )
        else:
            await message.answer(
                "❌ Заявка сохранена, но уведомление администратору не подтверждено. "
                "Отправьте реквизиты ещё раз: сумма и номер заявки сохранятся."
            )
            return
        await state.clear()

    @user_router.message(F.text.regexp(r"^/withdraw_(?:yes|no)_[0-9]{1,18}(?:@\w+)?$"))
    async def decide_withdrawal_handler(message: types.Message):
        if not _is_admin(message.from_user.id):
            return
        _, decision, request_number = message.text.split("@", 1)[0].split("_")
        request_id = int(request_number)
        status, withdrawal = await asyncio.to_thread(
            resolve_referral_withdrawal, request_id, decision == "yes"
        )
        if withdrawal is None:
            replies = {
                "missing": "Заявка не найдена.",
                "decided": "Заявка уже обработана.",
                "insufficient": "На балансе недостаточно средств для этой заявки.",
                "error": "Не удалось обработать заявку. Попробуйте снова.",
            }
            await message.answer(replies[status])
            return
        user_id = withdrawal["user_id"]
        amount = withdrawal["amount_kopecks"] / 100
        if status == "approved":
            await message.answer(f"✅ Заявка №{request_id} на {amount:.2f} RUB одобрена.")
            reply = f"✅ Ваша заявка на вывод {amount:.2f} RUB одобрена. Деньги будут переведены в ближайшее время."
        else:
            await message.answer(f"❌ Заявка №{request_id} отклонена.")
            reply = "❌ Ваша заявка на вывод отклонена. Проверьте реквизиты и попробуйте снова."
        try:
            await message.bot.send_message(user_id, reply)
        except Exception:
            logger.warning("Could not notify the user about withdrawal %s", request_id)
            await message.answer("Решение сохранено, но отправить уведомление пользователю не удалось.")

    @user_router.message(F.text.regexp(r"^/(?:approve|decline)_withdraw_\d+(?:@\w+)?$"))
    async def legacy_withdrawal_command(message: types.Message):
        if _is_admin(message.from_user.id):
            await message.answer(
                "У этой старой заявки нет сохранённой суммы. Сверьте её вручную "
                "или попросите пользователя создать новую заявку."
            )

    @user_router.callback_query(F.data == "show_about")
    @registration_required
    async def about_handler(callback: types.CallbackQuery):
        await callback.answer()

        about_text = get_setting("about_text")
        terms_url = get_setting("terms_url")
        privacy_url = get_setting("privacy_url")
        channel_url = get_setting("channel_url")

        final_text = about_text if about_text else "Информация о проекте не добавлена."

        keyboard = keyboards.create_about_keyboard(channel_url, terms_url, privacy_url)

        await callback.message.edit_text(
            final_text, reply_markup=keyboard, disable_web_page_preview=True
        )

    @user_router.callback_query(F.data == "show_help")
    @registration_required
    async def help_handler(callback: types.CallbackQuery):
        await callback.answer()

        support_user = get_setting("support_user")
        support_text = get_setting("support_text")

        if not support_user and not support_text:
            await callback.message.edit_text(
                "Информация о поддержке не установлена. Установите её в админ-панели.",
                reply_markup=keyboards.create_back_to_menu_keyboard(),
            )
        elif not support_user:
            await callback.message.edit_text(
                support_text or "Обратитесь в поддержку.",
                reply_markup=keyboards.create_back_to_menu_keyboard(),
            )
        elif not support_text:
            await callback.message.edit_text(
                "Для связи с поддержкой используйте кнопку ниже.",
                reply_markup=keyboards.create_support_keyboard(support_user),
            )
        else:
            await callback.message.edit_text(
                support_text,
                reply_markup=keyboards.create_support_keyboard(support_user),
            )

    @user_router.callback_query(F.data == "manage_keys")
    @registration_required
    async def manage_keys_handler(callback: types.CallbackQuery):
        try:
            await callback.answer()
        except TelegramBadRequest as e:
            message = str(e).lower()
            if (
                "query is too old" not in message
                and "query id is invalid" not in message
                and "response timeout expired" not in message
            ):
                raise
        user_id = callback.from_user.id

        # Get PAID keys (for global subscription check) and TRIAL keys
        paid_keys = get_user_paid_keys(user_id)
        trial_keys = get_user_trial_keys(user_id)
        all_keys = get_user_keys(user_id)
        now = time_utils.get_msk_now()

        xui_paid_keys = [k for k in paid_keys if k.get("service_type", "xui") == "xui"]
        mtg_keys = [k for k in all_keys if k.get("service_type") == "mtg"]
        xui_all_keys = [k for k in all_keys if k.get("service_type", "xui") == "xui"]

        active_paid_keys = []
        for k in xui_paid_keys:
            dt = time_utils.parse_iso_to_msk(k.get("expiry_date"))
            if dt and dt > now:
                active_paid_keys.append(k)
        active_paid_keys = _dedupe_paid_keys_by_host(active_paid_keys)
        active_global_paid_keys = get_active_global_paid_keys(user_id)
        active_trial_keys = get_active_trial_keys(user_id)
        has_global = has_active_global_access(active_paid_keys, active_trial_keys)

        try:
            if has_global:
                description = (
                    "У вас активна глобальная подписка.\n"
                    "Вы можете управлять ими как единой подпиской. Продление действует сразу на все сервера."
                    if has_active_global_subscription(active_paid_keys)
                    else "У вас активен пробный глобальный доступ.\n"
                    "После окончания можно сразу продлить общую подписку, не добавляя её заново."
                )
                await callback.message.edit_text(
                    "📂 <b>Управление подписками</b>\n\n" + description,
                    reply_markup=keyboards.create_unified_keys_keyboard(
                        len(active_global_paid_keys) or len(active_trial_keys),
                        0,
                        len(mtg_keys),
                    ),
                )
            else:
                builder = InlineKeyboardBuilder()
                if xui_all_keys or trial_keys:
                    text = (
                        "📂 <b>Управление подписками</b>\n\n"
                        "Ваша VPN подписка сейчас не активна. Для восстановления доступа продлите единую подписку."
                    )
                    builder.button(
                        text="➕ Продлить VPN подписку",
                        callback_data="select_host_new_ALL",
                        style="success",
                    )
                    if mtg_keys:
                        builder.button(
                            text="📡 Мои Telegram Proxy",
                            callback_data="show_proxy_keys",
                            style="primary",
                        )
                elif mtg_keys:
                    text = (
                        "📂 <b>Управление подписками</b>\n\nУ вас есть Telegram Proxy."
                    )
                    builder.button(
                        text="📡 Мои Telegram Proxy",
                        callback_data="show_proxy_keys",
                        style="primary",
                    )
                else:
                    text = "У вас пока нет подписок."
                    builder.button(
                        text="💳 Купить VPN подписку",
                        callback_data="buy_subscription",
                        style="primary",
                    )
                builder.button(text="🏠 В меню", callback_data="back_to_main_menu")
                builder.adjust(1)
                await callback.message.edit_text(text, reply_markup=builder.as_markup())
        except Exception as e:
            if "message is not modified" in str(e):
                pass
            else:
                logger.error(f"Error in manage_keys_handler: {e}")

    @user_router.callback_query(F.data == "show_proxy_keys")
    @registration_required
    async def show_proxy_keys_handler(callback: types.CallbackQuery):
        await callback.answer()
        user_id = callback.from_user.id
        all_keys = get_user_keys(user_id)
        mtg_keys = [k for k in all_keys if k.get("service_type") == "mtg"]
        if not mtg_keys:
            await callback.message.edit_text(
                "📡 У вас пока нет Telegram Proxy.",
                reply_markup=keyboards.create_proxy_keys_keyboard([]),
            )
            return
        # Build text with full info for each proxy — no extra tap needed
        now = time_utils.get_msk_now()
        parts = ["📡 <b>Ваши Telegram Proxy:</b>\n"]
        for i, key in enumerate(mtg_keys, 1):
            proxy_link = key.get("connection_string", "")
            expiry_date = time_utils.parse_iso_to_msk(key.get("expiry_date"))
            created_date = time_utils.parse_iso_to_msk(key.get("created_date"))
            if expiry_date:
                expiry_fmt = time_utils.format_msk(expiry_date, "%d.%m.%Y в %H:%M")
                is_active = expiry_date > now
                status = "✅ активен" if is_active else "❌ истёк"
            else:
                expiry_fmt = "?"
                status = "❓"
            created_fmt = (
                time_utils.format_msk(created_date, "%d.%m.%Y") if created_date else "?"
            )
            parts.append(
                f"<blockquote>📡 <b>Telegram Proxy #{i}</b>  {status}\n"
                f"📅 до {expiry_fmt} (МСК)\n"
                f"🗓 Куплен {created_fmt}\n\n"
                f"<code>{proxy_link}</code></blockquote>"
            )
        await callback.message.edit_text(
            "\n".join(parts),
            reply_markup=keyboards.create_proxy_keys_keyboard(mtg_keys),
        )

    @user_router.callback_query(F.data == "show_keys_detailed")
    @registration_required
    async def show_keys_detailed_handler(callback: types.CallbackQuery):
        await show_global_info_handler(callback)

    @user_router.callback_query(F.data == "show_trial_keys")
    @registration_required
    async def show_trial_keys_handler(callback: types.CallbackQuery):
        await show_global_info_handler(callback)

    @user_router.callback_query(F.data == "show_global_info")
    @registration_required
    async def show_global_info_handler(callback: types.CallbackQuery):
        await callback.answer()
        user_id = callback.from_user.id
        global_paid_keys = get_active_global_paid_keys(user_id)
        trial_keys = get_active_trial_keys(user_id)
        is_paid_global = bool(global_paid_keys)
        user_keys = global_paid_keys if is_paid_global else trial_keys

        user_token = get_or_create_subscription_token(user_id)

        if not user_keys:
            await callback.message.edit_text(
                "У вас нет активной глобальной подписки.",
                reply_markup=keyboards.create_back_to_menu_keyboard(),
            )
            return

        # Calculate expiry (minimum of all keys to be safe)
        expiry_dates = []
        for k in user_keys:
            dt = time_utils.parse_iso_to_msk(k.get("expiry_date"))
            if dt:
                expiry_dates.append(dt)

        min_expiry = min(expiry_dates)
        days_left = (min_expiry - time_utils.get_msk_now()).days
        status_text = "Активна" if is_paid_global else "Пробный период"

        await callback.message.edit_text(
            f"🌍 <b>Глобальная подписка</b>\n\n"
            f"✅ <b>Статус:</b> {status_text}\n"
            f"📅 <b>Истекает:</b> {min_expiry.strftime('%d.%m.%Y')}\n"
            f"⏳ <b>Осталось дней:</b> {days_left}\n"
            f"🔗 <b>Доступно серверов:</b> {len(user_keys)}\n\n"
            "Продление действует сразу на все сервера в глобальной подписке.\n"
            "Используйте кнопки ниже для продления или подключения.",
            reply_markup=(
                keyboards.create_global_info_keyboard(user_token)
                if user_token
                else keyboards.create_back_to_menu_keyboard()
            ),
        )

    @user_router.callback_query(F.data == "get_trial")
    @registration_required
    @serialize_user_operation(lambda callback, state: callback.from_user.id)
    async def trial_period_handler(callback: types.CallbackQuery, state: FSMContext):
        user_id = callback.from_user.id
        user_db_data = get_user(user_id)
        if not user_db_data or not user_db_data.get("agreed_to_terms"):
            await callback.answer(
                "Сначала подтвердите согласие с условиями через /start.",
                show_alert=True,
            )
            return
        if get_setting("trial_enabled") != "true":
            await callback.answer("Пробный период сейчас недоступен.", show_alert=True)
            return
        if user_db_data and user_db_data.get("trial_used"):
            await callback.answer(
                "Вы уже использовали бесплатный пробный период.", show_alert=True
            )
            return
        if has_ever_purchased_vpn_subscription(user_id):
            await callback.answer(
                "Пробный период доступен только до первой покупки VPN подписки.",
                show_alert=True,
            )
            await show_main_menu(callback.message, edit_message=True)
            return

        hosts = get_all_hosts(only_enabled=True)
        if not hosts:
            await callback.message.edit_text(
                "❌ В данный момент нет доступных серверов для создания пробного ключа."
            )
            return

        chosen_host = hosts[0]

        # An expired Telegram callback must not consume the trial claim.
        await callback.answer()
        if not claim_trial_if_unused(user_id):
            await callback.answer(
                "Вы уже использовали бесплатный пробный период.", show_alert=True
            )
            return

        await process_trial_key_creation(callback.message, chosen_host["host_name"])

    async def process_trial_key_creation(message: types.Message, host_name: str):
        user_id = message.chat.id
        trial_days_raw = get_setting("trial_duration_days")
        try:
            trial_days = int(float(trial_days_raw)) if trial_days_raw else 1
        except (TypeError, ValueError):
            trial_days = 1

        if trial_days <= 0:
            trial_days = 1

        results: list[dict] = []
        panel_mutated = False
        try:
            await message.edit_text(
                f"Отлично! Создаю для вас бесплатный пробный доступ на {trial_days} дней для всей подписки..."
            )
            user_token = get_or_create_subscription_token(user_id)
            domain = get_setting("domain")
            hosts_to_process = get_all_hosts(only_enabled=True)
            trial_keys_by_host = {
                key.get("host_name"): key
                for key in get_user_trial_keys(user_id)
                if key.get("service_type", "xui") == "xui"
                and key.get("host_name")
            }
            target_expiry_ms = time_utils.get_timestamp_ms(
                time_utils.get_msk_now() + timedelta(days=int(trial_days))
            )

            for host in hosts_to_process:
                current_host_name = host["host_name"]
                existing_trial_key = trial_keys_by_host.get(current_host_name)

                email = (
                    existing_trial_key["key_email"]
                    if existing_trial_key
                    else f"user{user_id}-global-{current_host_name.replace(' ', '').lower()}"
                )
                result = await xui_api.create_or_update_key_on_host_absolute_expiry(
                    host_name=current_host_name,
                    email=email,
                    target_expiry_ms=target_expiry_ms,
                    telegram_id=str(user_id),
                    preserve_longer_expiry=False,
                )
                if not result:
                    continue
                panel_mutated = True
                if int(result["expiry_timestamp_ms"]) != target_expiry_ms:
                    continue

                expiry_datetime = time_utils.from_timestamp_ms(
                    result["expiry_timestamp_ms"]
                )
                if existing_trial_key:
                    updated = update_key_info(
                        existing_trial_key["key_id"],
                        expiry_datetime,
                        result["connection_string"],
                        xui_client_uuid=result.get("client_uuid"),
                    )
                    if not updated:
                        logger.error(
                            "Trial key was updated on host %s but DB update failed for key_id=%s.",
                            current_host_name,
                            existing_trial_key["key_id"],
                        )
                        continue
                else:
                    new_key_id = add_new_key(
                        user_id=user_id,
                        host_name=current_host_name,
                        xui_client_uuid=result["client_uuid"],
                        key_email=result["email"],
                        expiry_timestamp_ms=result["expiry_timestamp_ms"],
                        connection_string=result["connection_string"],
                        plan_id=0,
                    )
                    if new_key_id is None:
                        logger.error(
                            "Trial key was created on host %s but DB persistence failed.",
                            current_host_name,
                        )
                        continue
                results.append(result)

            if not results:
                if not panel_mutated:
                    release_trial_claim(user_id)
                else:
                    logger.error(
                        "Trial panel access changed for user %s but no local key was persisted; claim retained for safe reconciliation.",
                        user_id,
                    )
                await message.edit_text(
                    "❌ Не удалось создать пробный доступ. Ошибка на сервере."
                )
                return

            try:
                await message.delete()
            except Exception as e:
                logger.warning(
                    "Trial access was issued for user %s, but the processing message could not be deleted: %s",
                    user_id,
                    e,
                )
            new_expiry_date = min(
                time_utils.from_timestamp_ms(res["expiry_timestamp_ms"])
                for res in results
            )
            final_text = (
                f"🎁 <b>Пробный период активирован!</b>\n"
                f"<blockquote>📅 до {new_expiry_date.strftime('%d.%m.%Y')}\n"
                f"🔗 Доступно серверов: {len(results)}</blockquote>\n"
            )

            sub_link = _build_subscription_link(domain, user_token)
            if sub_link:
                final_text += (
                    f"\n🌍 <b>Ссылка-подписка:</b>\n<code>{sub_link}</code>\n\n"
                    f"{_subscription_clients_hint()}\n\n"
                    "После окончания пробного периода можно будет продлить эту же глобальную подписку."
                )
            else:
                final_text += "\n⚠️ Не удалось сформировать ссылку подписки. Проверьте настройку домена в админке."

            failed_hosts = [
                host["host_name"]
                for host in hosts_to_process
                if host["host_name"] not in [res["host_name"] for res in results]
            ]
            if failed_hosts:
                final_text += (
                    "\n\n⚠️ Часть серверов временно недоступна и будет "
                    "добавлена автоматически без изменения даты окончания:\n- "
                    + "\n- ".join(failed_hosts)
                )

            await message.answer(
                text=final_text,
                reply_markup=(
                    keyboards.create_global_info_keyboard(user_token)
                    if user_token
                    else keyboards.create_back_to_menu_keyboard()
                ),
            )

            await notify_admin_of_trial(message.bot, user_id, "ALL", trial_days)

        except Exception as e:
            if not results and not panel_mutated:
                release_trial_claim(user_id)
            logger.error(
                f"Error creating trial key for user {user_id} on host {host_name}: {e}",
                exc_info=True,
            )
            await message.edit_text("❌ Произошла ошибка при создании пробного ключа.")

    @user_router.callback_query(F.data == "enter_promo_code")
    @registration_required
    async def enter_promo_code_handler(
        callback: types.CallbackQuery, state: FSMContext
    ):
        user_data = get_user(callback.from_user.id)
        if not user_data or not user_data.get("agreed_to_terms"):
            await callback.answer(
                "Сначала подтвердите согласие с условиями через /start.",
                show_alert=True,
            )
            return
        if str(get_setting("enable_promo_codes") or "true").lower() != "true":
            await callback.answer("Промокоды сейчас недоступны.", show_alert=True)
            await show_main_menu(callback.message, edit_message=True)
            return
        await callback.answer()
        await state.set_state(PromoCodeProcess.waiting_for_code)
        await callback.message.edit_text(
            "🎟 <b>Введите промокод</b>\n\n"
            "Отправьте код одним сообщением, например: <code>STOPURBAN11</code>",
            reply_markup=keyboards.create_back_to_menu_keyboard(),
        )

    @user_router.message(PromoCodeProcess.waiting_for_code)
    @registration_required
    async def process_promo_code_handler(message: types.Message, state: FSMContext):
        code = normalize_promo_code(message.text)
        user_id = message.from_user.id

        if str(get_setting("enable_promo_codes") or "true").lower() != "true":
            await state.clear()
            await message.answer(
                "❌ Промокоды сейчас недоступны.",
                reply_markup=keyboards.create_back_to_menu_keyboard(),
            )
            return

        if not code:
            await message.answer("❌ Введите промокод текстом.")
            return

        await state.clear()

        if not set_pending_payment(user_id, True):
            await message.answer(
                "⏳ Сейчас уже обрабатывается ваша подписка. Попробуйте чуть позже.",
                reply_markup=keyboards.create_back_to_menu_keyboard(),
            )
            return

        promo = None
        promo_id = None
        promo_applied = False
        promo_fulfillment_started = False
        processing_message = None
        try:
            status, promo = claim_promo_code(code, user_id)
            if status == "not_found":
                await message.answer(
                    "❌ Промокод не найден или уже истёк.",
                    reply_markup=keyboards.create_back_to_menu_keyboard(),
                )
                return
            if status == "inactive":
                await message.answer(
                    "❌ Промокод больше не активен.",
                    reply_markup=keyboards.create_back_to_menu_keyboard(),
                )
                return
            if status == "expired":
                await message.answer(
                    "❌ Срок действия промокода истёк.",
                    reply_markup=keyboards.create_back_to_menu_keyboard(),
                )
                return
            if status == "already_used":
                await message.answer(
                    "❌ Вы уже применяли этот промокод.",
                    reply_markup=keyboards.create_back_to_menu_keyboard(),
                )
                return
            if status == "exhausted":
                await message.answer(
                    "❌ Промокод уже истёк: лимит применений закончился.",
                    reply_markup=keyboards.create_back_to_menu_keyboard(),
                )
                return
            if status != "ok" or not promo:
                await message.answer(
                    "❌ Не удалось применить промокод. Попробуйте позже.",
                    reply_markup=keyboards.create_back_to_menu_keyboard(),
                )
                return
            assert promo is not None
            promo_id = int(promo["promo_id"])
            promo_code = str(promo["code"])
            promo_duration_days = int(promo["duration_days"])

            global_plans = get_plans_for_host("ALL", service_type="xui")
            if not global_plans:
                release_promo_code_claim(promo_id, user_id)
                await message.answer(
                    "❌ Администратор ещё не настроил глобальные VPN-тарифы.",
                    reply_markup=keyboards.create_back_to_menu_keyboard(),
                )
                return

            plan = sorted(global_plans, key=lambda item: int(item.get("months") or 0))[
                0
            ]
            plan_id = int(plan["plan_id"])
            duration_days = promo_duration_days

            hosts = get_all_hosts(only_enabled=True)
            if not hosts:
                release_promo_code_claim(promo_id, user_id)
                await message.answer(
                    "❌ Сейчас нет доступных VPN-серверов.",
                    reply_markup=keyboards.create_back_to_menu_keyboard(),
                )
                return

            processing_message = await message.answer(
                f"🎟 Промокод принят. Активирую подписку на {duration_days} дн..."
            )

            action, key_number, hosts_to_process, prep_error = _build_hosts_for_payment(
                user_id=user_id, action="new", host_name="ALL", key_id=0
            )
            if prep_error:
                release_promo_code_claim(promo_id, user_id)
                await processing_message.edit_text(prep_error)
                return

            target_expiry_ms = promo.get("fulfillment_target_expiry_ms")
            if not target_expiry_ms:
                promo_metadata: dict = {}
                calculated_target = _target_expiry_ms_for_xui_payment(
                    user_id, duration_days, hosts_to_process, promo_metadata
                )
                target_expiry_ms = set_promo_fulfillment_target(
                    promo_id, user_id, calculated_target
                )
            if not target_expiry_ms:
                release_promo_code_claim(promo_id, user_id)
                await processing_message.edit_text(
                    "❌ Не удалось зафиксировать срок подписки по промокоду."
                )
                return

            promo_fulfillment_started = True
            results, _primary_key_id = await _execute_payment_for_hosts(
                user_id=user_id,
                purchase_host_name="ALL",
                action=action,
                plan_id=plan_id,
                days_to_add=duration_days,
                hosts_to_process=hosts_to_process,
                key_id=0,
                target_expiry_ms=target_expiry_ms,
            )

            if not results:
                await processing_message.edit_text(
                    "❌ Не удалось активировать подписку по промокоду. "
                    "Повторите ввод этого же кода позже."
                )
                return
            if len(results) != len(hosts_to_process):
                successful_hosts = {r.get("host_name") for r in results}
                failed_hosts = [
                    host
                    for host, _email in hosts_to_process
                    if host not in successful_hosts
                ]
                logger.error(
                    "Promo global fulfillment incomplete for user %s: %s/%s hosts, failed=%s",
                    user_id,
                    len(results),
                    len(hosts_to_process),
                    failed_hosts,
                )
                await processing_message.edit_text(
                    "❌ Не удалось активировать подписку на всех серверах. "
                    "Повторите ввод этого же кода позже: уже выданные дни повторно не начислятся."
                )
                return

            if not mark_promo_code_applied(promo_id, user_id):
                await processing_message.edit_text(
                    "❌ Доступ выдан, но применение промокода не зафиксировано. "
                    "Повторите ввод этого же кода позже."
                )
                return
            promo_applied = True
            update_user_stats(user_id, 0, 0)

            user_info = get_user(user_id)
            log_transaction(
                username=user_info.get("username", "N/A") if user_info else "N/A",
                transaction_id=None,
                payment_id=f"promo-{promo_id}-{user_id}-{uuid.uuid4()}",
                user_id=user_id,
                status="paid",
                amount_rub=0,
                amount_currency=None,
                currency_name=None,
                payment_method="Promo",
                metadata=json.dumps(
                    {
                        "promo_code": promo_code,
                        "duration_days": duration_days,
                        "plan_id": plan_id,
                        "plan_name": f"Промокод {promo_code} ({duration_days} дн.)",
                        "host_name": "ALL",
                    }
                ),
            )

            try:
                await processing_message.delete()
            except Exception as e:
                logger.warning("Could not delete promo processing message: %s", e)

            domain = get_setting("domain")
            user_token = get_or_create_subscription_token(user_id)
            new_expiry_date = min(
                time_utils.from_timestamp_ms(res["expiry_timestamp_ms"])
                for res in results
            )
            final_text = (
                f"🎉 <b>Промокод применён!</b>\n"
                f"<blockquote>🎟 {html.quote(promo_code)}\n"
                f"📅 Подписка активна до {new_expiry_date.strftime('%d.%m.%Y')}\n"
                f"🔗 Доступно серверов: {len(results)}</blockquote>\n"
            )

            sub_link = _build_subscription_link(domain, user_token)
            if sub_link:
                final_text += (
                    f"\n🌍 <b>Ссылка-подписка:</b>\n<code>{sub_link}</code>\n\n"
                    f"{_subscription_clients_hint()}"
                )
            else:
                final_text += "\n⚠️ Не удалось сформировать ссылку подписки. Проверьте настройку домена."

            failed_hosts = [
                h[0]
                for h in hosts_to_process
                if h[0] not in [res["host_name"] for res in results]
            ]
            if failed_hosts:
                final_text += (
                    "\n\n⚠️ Не удалось выдать доступ на серверы:\n- "
                    + "\n- ".join(failed_hosts)
                )

            try:
                await message.answer(
                    final_text,
                    reply_markup=(
                        keyboards.create_global_sub_keyboard(user_token)
                        if user_token
                        else keyboards.create_back_to_menu_keyboard()
                    ),
                )
            except Exception as e:
                logger.error(
                    "Promo VPN access was issued but success message failed for user %s: %s",
                    user_id,
                    e,
                    exc_info=True,
                )

            try:
                await notify_admin_of_purchase(
                    message.bot,
                    {
                        "user_id": user_id,
                        "months": 0,
                        "price": 0,
                        "host_name": "ALL",
                        "plan_id": plan_id,
                        "payment_method": f"Promo {promo_code}",
                    },
                )
            except Exception as e:
                logger.warning("Promo admin purchase notification failed: %s", e)

        except Exception as e:
            if promo and not promo_applied and not promo_fulfillment_started:
                release_promo_code_claim(promo_id, user_id)
            logger.error(
                f"Error applying promo code {code} for user {user_id}: {e}",
                exc_info=True,
            )
            if processing_message:
                await processing_message.edit_text(
                    "❌ Произошла ошибка при применении промокода."
                )
            else:
                await message.answer("❌ Произошла ошибка при применении промокода.")
        finally:
            set_pending_payment(user_id, False)

    @user_router.callback_query(F.data.startswith("show_key_"))
    @registration_required
    async def show_key_handler(callback: types.CallbackQuery):
        key_id_to_show = int(callback.data.split("_")[2])
        await callback.message.edit_text("Загружаю информацию о ключе...")
        user_id = callback.from_user.id
        key_data = get_key_by_id(key_id_to_show)

        if not key_data or key_data["user_id"] != user_id:
            await callback.message.edit_text("❌ Ошибка: ключ не найден.")
            return

        # MTG proxy key: use stored connection_string directly
        if key_data.get("service_type") == "mtg":
            try:
                proxy_link = key_data.get("connection_string", "")
                expiry_date = time_utils.parse_iso_to_msk(key_data["expiry_date"])
                created_date = time_utils.parse_iso_to_msk(key_data["created_date"])
                all_user_mtg_keys = [
                    k for k in get_user_keys(user_id) if k.get("service_type") == "mtg"
                ]
                key_number = next(
                    (
                        i + 1
                        for i, k in enumerate(all_user_mtg_keys)
                        if k["key_id"] == key_id_to_show
                    ),
                    1,
                )
                final_text = get_proxy_info_text(
                    key_number, expiry_date, created_date, proxy_link
                )
                await callback.message.edit_text(
                    text=final_text,
                    reply_markup=keyboards.create_proxy_info_keyboard(
                        key_id_to_show, proxy_link
                    ),
                )
            except Exception as e:
                logger.error(f"Error showing MTG key {key_id_to_show}: {e}")
                await callback.message.edit_text(
                    "❌ Произошла ошибка при получении данных прокси."
                )
            return

        await show_global_info_handler(callback)

    @user_router.callback_query(F.data.startswith("show_qr_"))
    @registration_required
    async def show_qr_handler(callback: types.CallbackQuery):
        await callback.answer("Генерирую QR-код...")
        key_id = int(callback.data.split("_")[2])
        key_data = get_key_by_id(key_id)
        if not key_data or key_data["user_id"] != callback.from_user.id:
            return

        if key_data.get("service_type", "xui") == "xui":
            await callback.answer(
                "Для VPN используйте QR-код ссылки подписки.", show_alert=True
            )
            return

        try:
            connection_string = key_data.get("connection_string")
            if not connection_string:
                await callback.answer(
                    "Ошибка: Не удалось сгенерировать QR-код.", show_alert=True
                )
                return

            qr_img = qrcode.make(connection_string)
            bio = BytesIO()
            qr_img.save(bio, "PNG")
            bio.seek(0)
            qr_code_file = BufferedInputFile(bio.read(), filename="qr.png")
            await callback.message.answer_photo(
                photo=qr_code_file, caption="📱 <b>QR-код для ключа</b>"
            )
        except Exception as e:
            logger.error(f"Error showing QR for key {key_id}: {e}")

    @user_router.callback_query(F.data.startswith("howto_vless_"))
    @registration_required
    async def show_instruction_handler(callback: types.CallbackQuery):
        await callback.answer()
        key_id = int(callback.data.split("_")[2])
        key_data = get_key_by_id(key_id)
        if key_data and key_data.get("service_type", "xui") == "xui":
            await howto_vless_global_handler(callback)
            return

        await callback.message.edit_text(
            "Выберите вашу платформу для инструкции по подключению VLESS:",
            reply_markup=keyboards.create_howto_vless_keyboard_key(key_id),
            disable_web_page_preview=True,
        )

    @user_router.callback_query(F.data == "howto_vless")
    @registration_required
    async def show_instruction_generic_handler(callback: types.CallbackQuery):
        await callback.answer()

        await callback.message.edit_text(
            "<b>📖 Инструкция по подключению</b>\n\n"
            "<b>Приложения:</b> <a href='https://www.happ.su/main/ru'>Happ</a> или <a href='https://incy.cc'>Incy</a>.\n\n"
            "<b>Что вы получаете в боте:</b>\n"
            "1. <code>vless://...</code> — один ключ доступа.\n"
            "2. <code>https://.../sub/...</code> — ссылка подписки со всеми серверами.\n\n"
            "<b>Подключение:</b>\n"
            "1. Установите Happ или Incy на ваше устройство.\n"
            "2. Откройте профиль в боте и нажмите <b>🔌 Happ</b> или <b>📲 Incy</b>.\n"
            "3. Подтвердите добавление подписки в приложении.\n"
            "4. Выберите сервер и включите подключение.\n\n"
            "Выберите платформу ниже:",
            reply_markup=keyboards.create_howto_vless_keyboard(
                _active_subscription_token(callback.from_user.id)
            ),
            disable_web_page_preview=True,
        )

    @user_router.callback_query(F.data == "howto_android")
    @registration_required
    async def howto_android_handler(callback: types.CallbackQuery):
        await callback.answer()
        await callback.message.edit_text(
            _device_subscription_guide(
                "📱 Подключение на Android",
                "<a href='https://play.google.com/store/apps/details?id=com.happproxy'>Скачать Happ из Google Play</a>\n"
                "<a href='https://play.google.com/store/apps/details?id=llc.itdev.incy'>Скачать Incy из Google Play</a>\n"
                "Если Google Play недоступен: <a href='https://github.com/INCY-DEV/incy-platforms/releases/latest/download/Incy.apk'>официальный APK Incy</a>.",
            ),
            reply_markup=keyboards.create_howto_vless_keyboard(
                _active_subscription_token(callback.from_user.id)
            ),
            disable_web_page_preview=True,
        )

    @user_router.callback_query(F.data == "howto_ios")
    @registration_required
    async def howto_ios_handler(callback: types.CallbackQuery):
        await callback.answer()
        await callback.message.edit_text(
            _device_subscription_guide(
                "📱 Подключение на iPhone/iPad",
                "<a href='https://apps.apple.com/ru/app/happ-proxy-utility/id6783623643'>Скачать Happ из App Store</a>\n"
                "<a href='https://apps.apple.com/ru/app/incy/id6756943388'>Скачать Incy из App Store</a>.",
            ),
            reply_markup=keyboards.create_howto_vless_keyboard(
                _active_subscription_token(callback.from_user.id)
            ),
            disable_web_page_preview=True,
        )

    @user_router.callback_query(F.data == "howto_macos")
    @registration_required
    async def howto_macos_handler(callback: types.CallbackQuery):
        await callback.answer()
        await callback.message.edit_text(
            _device_subscription_guide(
                "🍎 Подключение на macOS",
                "Happ: <a href='https://apps.apple.com/us/app/happ-proxy-utility/id6504287215'>App Store</a> или <a href='https://github.com/Happ-proxy/happ-desktop/releases/latest/download/Happ.macOS.universal.dmg'>DMG</a>\n"
                "Incy: <a href='https://apps.apple.com/ru/app/incy/id6756943388'>App Store</a> или <a href='https://github.com/INCY-DEV/incy-platforms/releases/latest'>официальный релиз</a>.",
            ),
            reply_markup=keyboards.create_howto_vless_keyboard(
                _active_subscription_token(callback.from_user.id)
            ),
            disable_web_page_preview=True,
        )

    @user_router.callback_query(F.data == "howto_windows")
    @registration_required
    async def howto_windows_handler(callback: types.CallbackQuery):
        await callback.answer()
        await callback.message.edit_text(
            _device_subscription_guide(
                "💻 Подключение на Windows",
                "<a href='https://github.com/Happ-proxy/happ-desktop/releases/latest/download/setup-Happ.x64.exe'>Скачать Happ для Windows</a>\n"
                "<a href='https://github.com/INCY-DEV/incy-platforms/releases/latest'>Скачать Incy из официальных релизов</a>.",
            ),
            reply_markup=keyboards.create_howto_vless_keyboard(
                _active_subscription_token(callback.from_user.id)
            ),
            disable_web_page_preview=True,
        )

    @user_router.callback_query(F.data == "howto_linux")
    @registration_required
    async def howto_linux_handler(callback: types.CallbackQuery):
        await callback.answer()
        await callback.message.edit_text(
            "<b>🐧 Подключение на Linux</b>\n\n"
            "<b>1. Установите Incy</b>\n"
            "Скачайте версию для Linux из <a href='https://github.com/INCY-DEV/incy-platforms/releases/latest'>официальных релизов Incy</a>.\n\n"
            "<b>2. Добавьте подписку</b>\n"
            "Нажмите <b>📲 Incy</b> ниже и разрешите браузеру открыть приложение.\n\n"
            "<b>3. Подтвердите импорт</b>\n"
            "В Incy подтвердите добавление подписки и дождитесь списка серверов.\n\n"
            "<b>4. Подключитесь</b>\n"
            "Выберите сервер и включите VPN. Если список не появился, обновите подписку в приложении.\n\n"
            "<b>Если Incy не открылся:</b> зайдите в «Мой профиль» → «Показать ссылку», "
            "скопируйте URL и добавьте его в Incy вручную как подписку.",
            reply_markup=keyboards.create_howto_vless_keyboard(
                _active_subscription_token(callback.from_user.id)
            ),
            disable_web_page_preview=True,
        )

    @user_router.callback_query(F.data.in_({"buy_new_key", "buy_subscription"}))
    @registration_required
    async def buy_new_key_handler(callback: types.CallbackQuery, state: FSMContext):
        try:
            await callback.answer()
            await state.update_data(purchase_back_callback="back_to_main_menu")
            await _show_global_purchase_plans(callback)
        except Exception as e:
            logger.error(f"Error in buy_new_key_handler: {e}", exc_info=True)
            await callback.message.edit_text("❌ Произошла ошибка. Попробуйте позже.")

    @user_router.callback_query(F.data == "back_to_host_selection")
    @registration_required
    async def back_to_host_selection_handler(
        callback: types.CallbackQuery, state: FSMContext
    ):
        await callback.answer()
        await _show_global_purchase_plans(callback)

    # ── MTG Proxy purchase flow ───────────────────────────────────────────────

    @user_router.callback_query(F.data == "buy_proxy")
    @registration_required
    async def buy_proxy_handler(callback: types.CallbackQuery, state: FSMContext):
        try:
            await callback.answer()
            mtg_hosts = get_all_mtg_hosts(only_enabled=True)
            if not mtg_hosts:
                await callback.answer(
                    "📡 Telegram Proxy временно недоступен.", show_alert=True
                )
                return
            await state.update_data(
                purchase_back_callback="back_to_main_menu", service_type="mtg"
            )
            await callback.message.edit_text(
                CHOOSE_PROXY_HOST_MESSAGE,
                reply_markup=keyboards.create_mtg_host_selection_keyboard(
                    mtg_hosts, back_callback="back_to_main_menu"
                ),
            )
        except Exception as e:
            logger.error(f"Error in buy_proxy_handler: {e}", exc_info=True)
            await callback.message.edit_text("❌ Произошла ошибка. Попробуйте позже.")

    @user_router.callback_query(F.data.startswith("select_mtg_host_"))
    @registration_required
    async def select_mtg_host_handler(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        host_name = callback.data[len("select_mtg_host_") :]
        user_id = callback.from_user.id

        # Check if user already has a proxy on this host
        all_keys = get_user_keys(user_id)
        existing = next(
            (
                k
                for k in all_keys
                if k.get("service_type") == "mtg" and k.get("host_name") == host_name
            ),
            None,
        )
        if existing:
            exp_dt = time_utils.parse_iso_to_msk(existing.get("expiry_date"))
            now = time_utils.get_msk_now()
            key_id = existing["key_id"]
            if exp_dt and exp_dt > now:
                exp_str = time_utils.format_msk(exp_dt)
                builder = InlineKeyboardBuilder()
                builder.button(
                    text="➕ Продлить прокси", callback_data=f"extend_key_{key_id}"
                )
                builder.button(text="← Назад", callback_data="buy_proxy")
                builder.adjust(1)
                await callback.message.edit_text(
                    f"📡 У вас уже есть активный Telegram Proxy на сервере <b>{host_name}</b>.\n"
                    f"📅 Действует до: {exp_str}\n\n"
                    "Вы можете продлить текущий прокси.",
                    reply_markup=builder.as_markup(),
                )
                return
            # Expired — offer to extend or buy new (but there's only one slot per host)
            builder = InlineKeyboardBuilder()
            builder.button(
                text="🔄 Продлить (активировать снова)",
                callback_data=f"extend_key_{key_id}",
            )
            builder.button(text="← Назад", callback_data="buy_proxy")
            builder.adjust(1)
            await callback.message.edit_text(
                f"📡 Ваш Telegram Proxy на сервере <b>{host_name}</b> истёк.\n\n"
                "Вы можете продлить его, чтобы активировать снова.",
                reply_markup=builder.as_markup(),
            )
            return

        plans = get_plans_for_host(host_name, service_type="mtg")
        if not plans:
            await callback.message.edit_text(
                f'❌ Для прокси-сервера "{host_name}" не настроены тарифы.'
            )
            return
        await state.update_data(host_name=host_name, service_type="mtg")
        await callback.message.edit_text(
            "Выберите тариф для Telegram Proxy:",
            reply_markup=keyboards.create_plans_keyboard(
                plans, action="new", host_name=host_name, key_id=0
            ),
        )

    @user_router.callback_query(F.data.startswith("select_host_new_"))
    @registration_required
    async def select_host_for_purchase_handler(callback: types.CallbackQuery):
        await callback.answer()
        await _show_global_purchase_plans(
            callback,
            keep_source_message=_is_subscription_reminder_message(callback.message),
        )

    @user_router.callback_query(F.data.startswith("extend_key_"))
    @registration_required
    async def extend_key_handler(callback: types.CallbackQuery):
        await callback.answer()

        try:
            key_id = int(callback.data.split("_")[2])
        except (IndexError, ValueError):
            await callback.message.edit_text(
                "❌ Произошла ошибка. Неверный формат ключа."
            )
            return

        key_data = get_key_by_id(key_id)

        if not key_data or key_data["user_id"] != callback.from_user.id:
            await callback.message.edit_text(
                "❌ Ошибка: Ключ не найден или не принадлежит вам."
            )
            return

        host_name = key_data.get("host_name")
        if not host_name:
            await callback.message.edit_text(
                "❌ Ошибка: У этого ключа не указан сервер. Обратитесь в поддержку."
            )
            return

        service_type = key_data.get("service_type", "xui")
        if service_type == "xui":
            await _show_global_purchase_plans(
                callback,
                keep_source_message=_is_subscription_reminder_message(callback.message),
            )
            return

        plans = get_plans_for_host(host_name, service_type=service_type)

        if not plans:
            await callback.message.edit_text(
                f'❌ Извините, для сервера "{host_name}" в данный момент не настроены тарифы для продления.'
            )
            return

        await callback.message.edit_text(
            f'Выберите тариф для продления ключа на сервере "{host_name}":',
            reply_markup=keyboards.create_plans_keyboard(
                plans=plans, action="extend", host_name=host_name, key_id=key_id
            ),
        )

    @user_router.callback_query(F.data.startswith("buy_"))
    @registration_required
    async def plan_selection_handler(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()

        user_data = get_user(callback.from_user.id)
        if not user_data or not user_data.get("agreed_to_terms"):
            await callback.message.edit_text(
                "❌ Сначала подтвердите согласие с условиями через /start."
            )
            await state.clear()
            return

        try:
            parts = callback.data.split("_")[1:]
            action = parts[-2]
            key_id = int(parts[-1])
            plan_id = int(parts[-3])
            host_name = "_".join(parts[:-3])
        except (IndexError, TypeError, ValueError):
            await callback.message.edit_text(
                "❌ Некорректный тариф. Откройте список тарифов заново."
            )
            await state.clear()
            return

        # Determine service_type from plan to route payment fulfillment correctly
        _plan = get_plan_by_id(plan_id)
        selection_valid, selection_error = _validate_plan_selection(
            _plan,
            host_name=host_name,
            action=action,
            key_id=key_id,
            user_id=callback.from_user.id,
        )
        if not selection_valid:
            logger.warning(
                "Rejected invalid plan selection user=%s plan_id=%s action=%s",
                callback.from_user.id,
                plan_id,
                action,
            )
            await callback.message.edit_text(f"❌ {selection_error}")
            await state.clear()
            return
        service_type = str(_plan.get("service_type") or "xui")

        await state.update_data(
            action=action,
            key_id=key_id,
            plan_id=plan_id,
            host_name=host_name,
            service_type=service_type,
        )

        # Check if user already has a paid key for this host (or global if host is ALL)
        existing_paid_key = None
        user_keys = get_user_keys(callback.from_user.id)

        for k in user_keys:
            # Check for specific host match OR if purchasing global (All)
            target_match = (k["host_name"] == host_name) or (host_name == "ALL")
            # Check if key is paid (plan_id > 0)
            is_paid = k.get("plan_id", 0) > 0

            if target_match and is_paid:
                existing_paid_key = k
                break

        message_text = CHOOSE_PAYMENT_METHOD_MESSAGE
        if existing_paid_key:
            message_text = (
                f"⚠️ <b>Внимание:</b> У вас уже есть активная подписка на "
                f"{'все серверы' if host_name == 'ALL' else f'сервере {host_name}'}.\n"
                "Новая покупка продлит текущую подписку.\n\n"
            ) + CHOOSE_PAYMENT_METHOD_MESSAGE

        payment_methods = get_active_payment_methods(
            context_key=_build_payment_context(service_type, host_name),
            plan_id=plan_id,
        )
        if not payment_methods:
            await callback.message.edit_text(
                "❌ Нет доступных способов оплаты для данного тарифа. Обратитесь в поддержку."
            )
            await state.clear()
            return

        await state.update_data(customer_email=None)
        await show_payment_options(callback.message, state, message_text)
        logger.info(
            f"User {callback.from_user.id}: State set to waiting_for_payment_method"
        )

    @user_router.callback_query(
        PaymentProcess.waiting_for_email, F.data == "back_to_plans"
    )
    @user_router.callback_query(F.data == "back_to_plans")
    async def back_to_plans_handler(callback: types.CallbackQuery, state: FSMContext):
        data = await state.get_data()
        purchase_back_callback = data.get("purchase_back_callback", "manage_keys")
        service_type = data.get("service_type", "xui")
        host_name = data.get("host_name")
        await state.clear()

        action = data.get("action")

        if action == "new":
            await callback.answer()
            await state.update_data(
                purchase_back_callback=purchase_back_callback,
                service_type=service_type,
                host_name=host_name,
            )
            if service_type == "mtg":
                if host_name:
                    plans = get_plans_for_host(host_name, service_type="mtg")
                    if not plans:
                        await callback.message.edit_text(
                            f'❌ Для прокси-сервера "{host_name}" не настроены тарифы.'
                        )
                        return
                    await callback.message.edit_text(
                        "Выберите тариф для Telegram Proxy:",
                        reply_markup=keyboards.create_plans_keyboard(
                            plans, action="new", host_name=host_name, key_id=0
                        ),
                    )
                else:
                    mtg_hosts = get_all_mtg_hosts(only_enabled=True)
                    await callback.message.edit_text(
                        CHOOSE_PROXY_HOST_MESSAGE,
                        reply_markup=keyboards.create_mtg_host_selection_keyboard(
                            mtg_hosts, back_callback="back_to_main_menu"
                        ),
                    )
            else:
                await _show_global_purchase_plans(callback)
        elif action == "extend":
            await extend_key_handler(callback)
        else:
            await back_to_main_menu_handler(callback, state)

    @user_router.message(PaymentProcess.waiting_for_email)
    async def process_email_handler(message: types.Message, state: FSMContext):
        email = (message.text or "").strip()
        if is_valid_email(email):
            update_user_receipt_email(message.chat.id, email)
            await state.update_data(customer_email=email)
            await message.answer(f"✅ Email принят: {email}")
            await _create_yookassa_payment(message, state)
        else:
            await message.answer("❌ Неверный формат email. Попробуйте еще раз.")

    @user_router.callback_query(
        PaymentProcess.waiting_for_email, F.data == "skip_email"
    )
    async def skip_email_handler(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        await state.update_data(customer_email=None)
        await _create_yookassa_payment(callback, state)

    async def show_payment_options(
        message: types.Message,
        state: FSMContext,
        base_message: str = CHOOSE_PAYMENT_METHOD_MESSAGE,
    ):
        data = await state.get_data()
        user_data = get_user(message.chat.id)
        plan = get_plan_by_id(data.get("plan_id"))

        if not plan:
            await message.edit_text("❌ Ошибка: Тариф не найден.")
            await state.clear()
            return

        price = Decimal(str(plan["price"]))
        final_price, referral_discount_applied = _calculate_plan_quote(
            plan, user_data
        )
        message_text = base_message

        if referral_discount_applied:
            discount_percentage_str = get_setting("referral_discount") or "0"
            message_text = (
                f"🎉 Как приглашенному пользователю, на вашу первую покупку предоставляется скидка {discount_percentage_str}%!\n"
                f"Старая цена: <s>{price:.2f} RUB</s>\n"
                f"<b>Новая цена: {final_price:.2f} RUB</b>\n\n"
            ) + base_message

        await state.update_data(
            final_price=float(final_price),
            referral_discount_applied=referral_discount_applied,
        )

        methods = get_active_payment_methods(
            context_key=_build_payment_context(
                data.get("service_type"), data.get("host_name")
            ),
            plan_id=data.get("plan_id"),
        )
        if not methods:
            await message.edit_text(
                "❌ Нет доступных способов оплаты для данного тарифа. Обратитесь в поддержку."
            )
            await state.clear()
            return

        await message.edit_text(
            message_text,
            reply_markup=keyboards.create_payment_method_keyboard(
                payment_methods=methods,
                action=data.get("action"),
                key_id=data.get("key_id"),
            ),
        )
        await state.set_state(PaymentProcess.waiting_for_payment_method)

    async def _render_payment_methods(
        target_message: types.Message,
        state: FSMContext,
        warning_text: str | None = None,
    ):
        data = await state.get_data()
        message_text = warning_text or CHOOSE_PAYMENT_METHOD_MESSAGE
        await target_message.edit_text(
            message_text,
            reply_markup=keyboards.create_payment_method_keyboard(
                payment_methods=get_active_payment_methods(
                    context_key=_build_payment_context(
                        data.get("service_type"), data.get("host_name")
                    ),
                    plan_id=data.get("plan_id"),
                ),
                action=data.get("action"),
                key_id=data.get("key_id"),
            ),
        )
        await state.set_state(PaymentProcess.waiting_for_payment_method)

    async def _create_yookassa_payment(
        source: types.Message | types.CallbackQuery, state: FSMContext
    ):
        if isinstance(source, types.CallbackQuery):
            callback = source
            message_obj = callback.message
            user_id = callback.from_user.id
        else:
            callback = None
            message_obj = source
            user_id = source.chat.id

        data = await state.get_data()
        user_data = get_user(user_id)

        plan_id = data.get("plan_id")
        plan = get_plan_by_id(plan_id)
        if not plan:
            if callback:
                await callback.message.answer("Произошла ошибка при выборе тарифа.")
            else:
                await message_obj.answer("Произошла ошибка при выборе тарифа.")
            await state.clear()
            return

        selection_valid, selection_error = _validate_payment_state_plan(
            plan, data, user_id
        )
        if not selection_valid:
            await message_obj.answer(f"❌ {selection_error}")
            await state.clear()
            return

        price_rub, referral_discount_applied = _calculate_plan_quote(
            plan, user_data
        )

        customer_email = data.get("customer_email")
        if not customer_email:
            customer_email = _get_valid_user_receipt_email(user_id)
        if not customer_email:
            customer_email = _get_valid_receipt_email()
        elif not is_valid_email(customer_email):
            customer_email = None

        if not customer_email:
            await state.update_data(customer_email=None)
            if callback:
                await callback.message.edit_text(
                    "📧 Для оплаты YooKassa нужен email для чека. Введите email или выберите другой способ оплаты.",
                    reply_markup=keyboards.create_email_required_keyboard(),
                )
            else:
                await message_obj.answer(
                    "📧 Для оплаты YooKassa нужен email для чека. Введите email или выберите другой способ оплаты.",
                    reply_markup=keyboards.create_email_required_keyboard(),
                )
            await state.set_state(PaymentProcess.waiting_for_email)
            return

        host_name = data.get("host_name")
        action = data.get("action")
        key_id = data.get("key_id")
        months = plan["months"]
        plan_snapshot = _plan_snapshot(plan)

        try:
            price_str_for_api = f"{price_rub:.2f}"
            price_float_for_metadata = float(price_rub)

            receipt = None
            if customer_email and is_valid_email(customer_email):
                receipt = {
                    "customer": {"email": customer_email},
                    "items": [
                        {
                            "description": f"Подписка на {months} мес.",
                            "quantity": "1.00",
                            "amount": {"value": price_str_for_api, "currency": "RUB"},
                            "vat_code": "1",
                            "payment_mode": "full_payment",
                            "payment_subject": "service",
                        }
                    ],
                }

            payment_payload = {
                "amount": {"value": price_str_for_api, "currency": "RUB"},
                "confirmation": {
                    "type": "redirect",
                    "return_url": f"https://t.me/{TELEGRAM_BOT_USERNAME}",
                },
                "capture": True,
                "description": f"Подписка на {months} мес.",
                "metadata": {
                    "user_id": user_id,
                    **plan_snapshot,
                    "price": price_float_for_metadata,
                    "action": action,
                    "key_id": key_id,
                    "host_name": host_name,
                    "plan_id": plan_id,
                    "customer_email": customer_email,
                    "payment_method": "YooKassa",
                    "referral_discount_applied": referral_discount_applied,
                },
            }
            if receipt:
                payment_payload["receipt"] = receipt

            payment = await asyncio.to_thread(
                Payment.create, payment_payload, uuid.uuid4()
            )
            payment_id = str(getattr(payment, "id", "") or "").strip()
            if not payment_id:
                raise RuntimeError("YooKassa payment id is missing in API response")

            pending_id = create_pending_transaction(
                payment_id, user_id, float(price_rub), payment_payload["metadata"]
            )
            if not pending_id:
                raise RuntimeError(
                    f"Could not persist pending YooKassa transaction {payment_id}"
                )

            await state.clear()

            if callback:
                await callback.message.edit_text(
                    "Нажмите на кнопку ниже для оплаты:",
                    reply_markup=keyboards.create_payment_keyboard(
                        payment.confirmation.confirmation_url
                    ),
                )
            else:
                await message_obj.answer(
                    "Нажмите на кнопку ниже для оплаты:",
                    reply_markup=keyboards.create_payment_keyboard(
                        payment.confirmation.confirmation_url
                    ),
                )
        except Exception as e:
            logger.error(f"Failed to create YooKassa payment: {e}", exc_info=True)
            if callback:
                await callback.message.answer("Не удалось создать ссылку на оплату.")
            else:
                await message_obj.answer("Не удалось создать ссылку на оплату.")
            await state.clear()

    @user_router.callback_query(F.data == "back_to_email_prompt")
    @user_router.callback_query(F.data == "back_to_payment_methods")
    async def back_to_payment_methods_handler(
        callback: types.CallbackQuery, state: FSMContext
    ):
        try:
            await callback.answer()
            await _render_payment_methods(callback.message, state)
        except Exception as e:
            if "message is not modified" in str(e):
                await callback.answer()
            else:
                logger.warning(f"Error in back_to_payment_methods (edit failed): {e}")
                try:
                    await callback.message.delete()
                except TelegramBadRequest as delete_error:
                    logger.debug(
                        f"Could not delete message before payment methods resend: {delete_error}"
                    )
                data = await state.get_data()
                await callback.message.answer(
                    CHOOSE_PAYMENT_METHOD_MESSAGE,
                    reply_markup=keyboards.create_payment_method_keyboard(
                        payment_methods=get_active_payment_methods(
                            context_key=_build_payment_context(
                                data.get("service_type"), data.get("host_name")
                            ),
                            plan_id=data.get("plan_id"),
                        ),
                        action=data.get("action"),
                        key_id=data.get("key_id"),
                    ),
                )
                await state.set_state(PaymentProcess.waiting_for_payment_method)

    @user_router.callback_query(
        PaymentProcess.waiting_for_email, F.data == "use_saved_receipt_email"
    )
    async def use_saved_receipt_email_handler(
        callback: types.CallbackQuery, state: FSMContext
    ):
        await callback.answer()
        saved_email = _get_valid_user_receipt_email(callback.from_user.id)
        if not saved_email:
            await callback.message.edit_text(
                "📧 Сохранённый email не найден. Введите email для отправки чека.",
                reply_markup=keyboards.create_email_required_keyboard(),
            )
            await state.set_state(PaymentProcess.waiting_for_email)
            return

        await state.update_data(customer_email=saved_email)
        await _create_yookassa_payment(callback, state)

    @user_router.callback_query(
        PaymentProcess.waiting_for_email, F.data == "change_receipt_email"
    )
    async def change_receipt_email_handler(
        callback: types.CallbackQuery, state: FSMContext
    ):
        await callback.answer()
        await state.update_data(customer_email=None)
        await callback.message.edit_text(
            "📧 Введите новый email для отправки чека.",
            reply_markup=keyboards.create_email_required_keyboard(),
        )
        await state.set_state(PaymentProcess.waiting_for_email)

    @user_router.callback_query(
        PaymentProcess.waiting_for_payment_method, F.data == "pay_yookassa"
    )
    async def create_yookassa_payment_handler(
        callback: types.CallbackQuery, state: FSMContext
    ):
        await callback.answer()
        await state.update_data(selected_payment_method="yookassa")
        if str(get_setting("email_prompt_enabled")).lower() == "true":
            fallback_email = _get_valid_receipt_email()
            saved_email = _get_valid_user_receipt_email(callback.from_user.id)
            if saved_email:
                await callback.message.edit_text(
                    "📧 Email для чека:\n"
                    f"<code>{html.quote(saved_email)}</code>\n\n"
                    "Можно сразу перейти к оплате или изменить email.",
                    reply_markup=keyboards.create_saved_email_keyboard(
                        has_fallback_email=bool(fallback_email)
                    ),
                )
                await state.set_state(PaymentProcess.waiting_for_email)
                return

            await callback.message.edit_text(
                "📧 Введите email для отправки чека.\n\n"
                + (
                    "Если не хотите указывать почту, нажмите кнопку ниже."
                    if fallback_email
                    else "Email обязателен для создания платежа YooKassa."
                ),
                reply_markup=(
                    keyboards.create_skip_email_keyboard()
                    if fallback_email
                    else keyboards.create_email_required_keyboard()
                ),
            )
            await state.set_state(PaymentProcess.waiting_for_email)
            return

        await state.update_data(customer_email=None)
        await _create_yookassa_payment(callback, state)

    @user_router.callback_query(
        PaymentProcess.waiting_for_payment_method, F.data == "pay_stars"
    )
    async def create_stars_invoice_handler(
        callback: types.CallbackQuery, state: FSMContext
    ):
        await callback.answer("Создаю счет Telegram Stars...")

        data = await state.get_data()
        user_id = callback.from_user.id

        plan_id = data.get("plan_id")
        plan = get_plan_by_id(plan_id)
        if not plan:
            await callback.message.edit_text("❌ Произошла ошибка при выборе тарифа.")
            await state.clear()
            return

        selection_valid, selection_error = _validate_payment_state_plan(
            plan, data, user_id
        )
        if not selection_valid:
            await callback.message.edit_text(f"❌ {selection_error}")
            await state.clear()
            return

        stars_rate_setting = get_setting("stars_rub_per_star")
        try:
            rub_per_star = (
                Decimal(str(stars_rate_setting)) if stars_rate_setting else Decimal("0")
            )
        except Exception:
            rub_per_star = Decimal("0")

        if rub_per_star <= 0:
            # Auto-calculate if not set: 1 Star ~= 0.013 USD. Use USDT rate + small margin.
            usdt_rub = await get_usdt_rub_rate()
            if usdt_rub:
                # Multiplier 0.016 (approx ~1.5-1.6 RUB/Star with padding)
                rub_per_star = usdt_rub * Decimal("0.016")
            else:
                await callback.message.edit_text(
                    "❌ Оплата Telegram Stars временно недоступна. (Администратор не указал курс)"
                )
                await state.clear()
                return

        price_rub, referral_discount_applied = _calculate_plan_quote(
            plan, get_user(user_id)
        )
        stars_amount = int(
            (price_rub / rub_per_star).to_integral_value(rounding=ROUND_CEILING)
        )
        if stars_amount <= 0:
            await callback.message.edit_text(
                "❌ Некорректная сумма для оплаты Telegram Stars."
            )
            await state.clear()
            return

        payment_id = str(uuid.uuid4())
        metadata = {
            "user_id": user_id,
            **_plan_snapshot(plan),
            "price": float(price_rub),
            "expected_stars_amount": stars_amount,
            "action": data.get("action"),
            "key_id": data.get("key_id"),
            "host_name": data.get("host_name"),
            "plan_id": data.get("plan_id"),
            "customer_email": data.get("customer_email"),
            "payment_method": "Telegram Stars",
            "referral_discount_applied": referral_discount_applied,
        }

        title = f"Подписка на {plan['months']} мес."
        description = f"Оплата подписки на {plan['months']} мес. через Telegram Stars"

        try:
            invoice_message = await callback.bot.send_invoice(
                chat_id=user_id,
                title=title,
                description=description,
                payload=payment_id,
                provider_token="",
                currency="XTR",
                prices=[types.LabeledPrice(label=title, amount=stars_amount)],
                reply_markup=InlineKeyboardBuilder()
                .button(text=f"Оплатить {stars_amount} ⭐️", pay=True)
                .button(text="🏠 В меню", callback_data="back_to_main_menu")
                .adjust(1)
                .as_markup(),
            )

            metadata["chat_id"] = user_id
            metadata["message_id"] = invoice_message.message_id
            pending_id = create_pending_transaction(
                payment_id, user_id, float(price_rub), metadata
            )
            if not pending_id:
                logger.error(
                    "Stars: Failed to persist pending transaction after invoice creation payment_id=%s user_id=%s",
                    payment_id,
                    user_id,
                )
                try:
                    await callback.bot.delete_message(
                        chat_id=user_id, message_id=invoice_message.message_id
                    )
                except Exception:
                    logger.warning(
                        "Stars: Could not delete invoice message after pending transaction failure for user %s",
                        user_id,
                    )
                await callback.message.edit_text(
                    "❌ Не удалось сохранить счет Telegram Stars. Попробуйте создать оплату заново."
                )
                await state.clear()
                return
            logger.info(
                "Stars: Created invoice payment_id=%s user_id=%s amount=%s XTR price=%s RUB plan_id=%s",
                payment_id,
                user_id,
                stars_amount,
                price_rub,
                plan_id,
            )

            await state.clear()
        except Exception as e:
            logger.error(
                f"Failed to create Stars invoice for user {user_id}: {e}", exc_info=True
            )
            await callback.message.edit_text(
                "❌ Не удалось создать счет Telegram Stars. Попробуйте позже."
            )
            await state.clear()

    @user_router.pre_checkout_query()
    async def stars_pre_checkout_handler(
        pre_checkout_query: types.PreCheckoutQuery, bot: Bot
    ):
        payment_id = pre_checkout_query.invoice_payload
        transaction = _get_stars_transaction(payment_id) if payment_id else None
        metadata = transaction.get("metadata_dict", {}) if transaction else {}
        payer_user_id = (
            int(pre_checkout_query.from_user.id) if pre_checkout_query.from_user else 0
        )
        try:
            expected_user_id = int(metadata.get("user_id") or 0)
            expected_amount = int(metadata.get("expected_stars_amount") or 0)
            actual_amount = int(pre_checkout_query.total_amount)
        except (TypeError, ValueError):
            expected_user_id = 0
            expected_amount = 0
            actual_amount = -1
        valid = bool(
            transaction
            and transaction.get("status") == "pending"
            and payer_user_id == expected_user_id
            and pre_checkout_query.currency == "XTR"
            and actual_amount == expected_amount
        )
        if not valid:
            logger.warning(
                "Stars: Rejected pre-checkout for payload=%s user_id=%s",
                payment_id,
                (
                    pre_checkout_query.from_user.id
                    if pre_checkout_query.from_user
                    else None
                ),
            )
            await bot.answer_pre_checkout_query(
                pre_checkout_query_id=pre_checkout_query.id,
                ok=False,
                error_message="Счет недействителен или уже оплачен. Создайте новый счет.",
            )
            return

        logger.info(
            "Stars: Accepted pre-checkout for payload=%s user_id=%s",
            payment_id,
            pre_checkout_query.from_user.id if pre_checkout_query.from_user else None,
        )
        await bot.answer_pre_checkout_query(
            pre_checkout_query_id=pre_checkout_query.id, ok=True
        )

    @user_router.message(F.successful_payment)
    async def stars_successful_payment_handler(message: types.Message, bot: Bot):
        sp = message.successful_payment
        payment_id = sp.invoice_payload
        logger.info(
            "Stars: Received successful_payment payload=%s user_id=%s currency=%s amount=%s",
            payment_id,
            message.from_user.id if message.from_user else None,
            sp.currency,
            sp.total_amount,
        )
        if sp.currency != "XTR":
            logger.error(
                "Stars: Unexpected currency=%s for payload=%s",
                sp.currency,
                payment_id,
            )
            return
        paid_stars = int(sp.total_amount)
        telegram_payment_charge_id = sp.telegram_payment_charge_id

        metadata = _stars_complete_transaction(
            payment_id,
            paid_stars,
            telegram_payment_charge_id,
            int(message.from_user.id) if message.from_user else 0,
        )
        if not metadata:
            logger.info(
                f"Stars: Ignoring duplicate or unknown payment for payload={payment_id}"
            )
            return

        try:
            processed_ok = await process_successful_payment(bot, metadata)
        except Exception:
            finalize_reserved_transaction(
                payment_id,
                success=False,
                metadata=metadata,
                payment_method="Telegram Stars",
                amount_currency=int(paid_stars),
                currency_name="XTR",
            )
            raise
        finalized = finalize_reserved_transaction(
            payment_id,
            success=processed_ok,
            metadata=metadata,
            payment_method="Telegram Stars",
            amount_currency=int(paid_stars),
            currency_name="XTR",
        )
        if not finalized:
            logger.error(
                "Stars: Failed to finalize reserved transaction %s after processing=%s",
                payment_id,
                processed_ok,
            )
        else:
            logger.info(
                "Stars: Finalized transaction %s after processing=%s",
                payment_id,
                processed_ok,
            )

    @user_router.callback_query(
        PaymentProcess.waiting_for_payment_method, F.data == "pay_cryptobot"
    )
    async def create_cryptobot_invoice_handler(
        callback: types.CallbackQuery, state: FSMContext
    ):
        await callback.answer("Создаю счет в Crypto Pay...")

        data = await state.get_data()
        user_data = get_user(callback.from_user.id)

        plan_id = data.get("plan_id")
        user_id = data.get("user_id", callback.from_user.id)
        customer_email = data.get("customer_email")
        host_name = data.get("host_name")
        action = data.get("action")
        key_id = data.get("key_id")

        cryptobot_token = get_setting("cryptobot_token")
        if not cryptobot_token:
            logger.error(
                f"Attempt to create Crypto Pay invoice failed for user {user_id}: cryptobot_token is not set."
            )
            await callback.message.edit_text(
                "❌ Оплата криптовалютой временно недоступна. (Администратор не указал токен)."
            )
            await state.clear()
            return

        plan = get_plan_by_id(plan_id)
        if not plan:
            logger.error(
                f"Attempt to create Crypto Pay invoice failed for user {user_id}: Plan with id {plan_id} not found."
            )
            await callback.message.edit_text("❌ Произошла ошибка при выборе тарифа.")
            await state.clear()
            return

        selection_valid, selection_error = _validate_payment_state_plan(
            plan, data, user_id
        )
        if not selection_valid:
            await callback.message.edit_text(f"❌ {selection_error}")
            await state.clear()
            return

        price_rub, referral_discount_applied = _calculate_plan_quote(
            plan, user_data
        )
        months = plan["months"]
        plan_snapshot = _plan_snapshot(plan)

        payment_id = None
        invoice_bound = False
        try:
            logger.info("Creating Crypto Pay invoice in RUB.")

            crypto = CryptoPay(cryptobot_token)
            payment_id = str(uuid.uuid4())
            metadata = {
                "user_id": user_id,
                **plan_snapshot,
                "price": float(price_rub),
                "action": action,
                "key_id": key_id,
                "host_name": host_name,
                "plan_id": plan_id,
                "customer_email": customer_email,
                "payment_method": "CryptoBot",
                "cryptobot_binding_version": 1,
                "cryptobot_binding_state": "creating",
                "referral_discount_applied": referral_discount_applied,
            }
            pending_id = create_pending_transaction(
                payment_id, user_id, float(price_rub), metadata
            )
            if not pending_id:
                raise RuntimeError(
                    f"Could not persist pending CryptoBot transaction {payment_id}"
                )

            invoice = await crypto.create_invoice(
                currency_type="fiat",
                fiat="RUB",
                amount=float(price_rub),
                description=f"Подписка на {months} мес.",
                payload=_cryptobot_build_payload(payment_id),
                expires_in=3600,
            )

            if not invoice or not invoice.pay_url:
                raise Exception("Failed to create invoice or pay_url is missing.")

            if not await asyncio.to_thread(
                bind_cryptobot_invoice, payment_id, getattr(invoice, "invoice_id", None)
            ):
                raise RuntimeError("Could not save CryptoBot invoice ownership")
            invoice_bound = True

            await callback.message.edit_text(
                "Нажмите на кнопку ниже для оплаты:",
                reply_markup=keyboards.create_payment_keyboard(invoice.pay_url),
            )
            await state.clear()

        except Exception as e:
            if payment_id and not invoice_bound:
                mark_pending_transaction_status(
                    payment_id,
                    "failed",
                    payment_method="CryptoBot",
                )
            logger.error(
                f"Failed to create Crypto Pay invoice for user {user_id}: {e}",
                exc_info=True,
            )
            await callback.message.edit_text(
                "❌ Не удалось создать счет для оплаты криптовалютой. Попробуйте позже."
            )
            await state.clear()

    @user_router.callback_query(
        PaymentProcess.waiting_for_payment_method, F.data == "pay_p2p"
    )
    async def start_p2p_payment_handler(
        callback: types.CallbackQuery, state: FSMContext
    ):
        await callback.answer()

        user_id = callback.from_user.id
        if get_active_p2p_request_for_user(user_id):
            await callback.message.edit_text(
                "⚠️ <b>У вас уже есть активная заявка на проверку.</b>\n\n"
                "Пожалуйста, дождитесь ответа администратора по предыдущему платежу, прежде чем создавать новый.",
                reply_markup=keyboards.create_back_to_menu_keyboard(),
            )
            return

        card = (
            get_setting("p2p_card_number")
            or "Не указаны реквизиты. Обратитесь в поддержку."
        )
        data = await state.get_data()

        request_id = str(uuid.uuid4())
        plan_id = data.get("plan_id")
        plan = get_plan_by_id(plan_id) if plan_id else None

        selection_valid, selection_error = _validate_payment_state_plan(
            plan, data, user_id
        )
        if not selection_valid:
            await callback.message.edit_text(f"❌ {selection_error}")
            await state.clear()
            return

        final_price, referral_discount_applied = _calculate_plan_quote(
            plan, get_user(user_id)
        )
        price_rub = float(final_price)

        created = create_p2p_request(
            request_id,
            {
                "user_id": user_id,
                "months": plan["months"] if plan else 1,
                "price": price_rub,
                "action": data.get("action") or "new",
                "key_id": data.get("key_id") or 0,
                "host_name": data.get("host_name") or "",
                "plan_id": plan_id or 0,
                "customer_email": data.get("customer_email"),
                **(_plan_snapshot(plan) if plan else {}),
                "plan_name": (
                    str(plan.get("plan_name") or f"{plan['months']} мес.")
                    if plan
                    else None
                ),
                "referral_discount_applied": referral_discount_applied,
                "submitted": False,
            },
        )
        if not created:
            await callback.message.edit_text(
                "⚠️ Скидка на первую покупку уже зарезервирована в другом счёте. "
                "Завершите или отмените предыдущую оплату и попробуйте снова."
            )
            return

        await callback.message.edit_text(
            (
                "<b>Оплата по карте (P2P)</b>\n\n"
                f"Сумма к оплате: <b>{final_price:.2f} RUB</b>\n"
                f"Реквизиты для перевода: <code>{card}</code>\n\n"
                'После оплаты нажмите кнопку "✅ Подтвердить".'
            ),
            reply_markup=keyboards.create_p2p_payment_keyboard(request_id),
        )
        await state.update_data(payment_method="P2P", request_id=request_id)

    @user_router.callback_query(F.data.startswith("p2p_paid_"))
    async def notify_admin_paid(callback: types.CallbackQuery, state: FSMContext):
        request_id = callback.data.replace("p2p_paid_", "")
        user = get_user(callback.from_user.id)

        pending = get_p2p_request(request_id)
        if not pending:
            await callback.answer("Заявка устарела или не найдена.", show_alert=True)
            await show_main_menu(callback.message, edit_message=True)
            return
        if int(pending.get("user_id") or 0) != int(callback.from_user.id):
            await callback.answer("Это не ваша заявка.", show_alert=True)
            return

        if pending.get("submitted"):
            await callback.answer("Заявка уже отправлена на проверку.", show_alert=True)
            return

        # Block if user already has another active submitted request
        existing = get_active_p2p_request_for_user(callback.from_user.id)
        if existing and existing["request_id"] != request_id:
            await callback.answer(
                "У вас уже есть другая активная заявка.", show_alert=True
            )
            return

        if not mark_p2p_request_submitted(request_id):
            await callback.answer(
                "Заявка уже отправлена или у вас есть другая активная заявка.",
                show_alert=True,
            )
            return
        await callback.answer("Ваша заявка отправлена на проверку админу.")

        plan_id = pending.get("plan_id")
        plan = get_plan_by_id(plan_id) if plan_id else None
        plan_name = plan["plan_name"] if plan else "-"
        months = pending.get("months", 1)
        price = float(pending.get("price", 0))
        support_user = get_setting("support_user")

        await callback.message.edit_text(
            "✅ <b>Заявка отправлена!</b>\n\n"
            "Администратор проверит поступление средств и подтвердит выдачу ключа.\n"
            "Обычно это занимает не более 15 минут.",
            reply_markup=keyboards.create_p2p_submitted_keyboard(support_user),
        )

        from aiogram.utils.keyboard import InlineKeyboardBuilder

        builder = InlineKeyboardBuilder()
        builder.button(text="✅ Подтвердить", callback_data=f"p2p_approve_{request_id}")
        builder.button(text="❌ Отклонить", callback_data=f"p2p_decline_{request_id}")
        builder.adjust(2)

        await _send_to_admins(
            callback.bot,
            (
                "💳 <b>Новая P2P-заявка на оплату</b>\n\n"
                f"👤 Пользователь: @{user.get('username','-')} (<code>{callback.from_user.id}</code>)\n"
                f"📦 Тариф: {plan_name} (ID: {plan_id}, {months} мес.)\n"
                f"💰 Сумма: <b>{price:.2f} RUB</b>\n\n"
                "Выберите действие с помощью кнопок ниже."
            ),
            reply_markup=builder.as_markup(),
        )

    @user_router.message(Command(commands=["approve_p2p"]))
    async def admin_approve_p2p_handler(
        message: types.Message, bot: Bot, command: CommandObject
    ):
        if not _is_admin(message.from_user.id):
            return
        request_id = _p2p_request_id_from_command(message, command)
        if not request_id:
            await message.answer("Укажите ID заявки: /approve_p2p <request_id>")
            return

        pending = get_p2p_request(request_id)
        if not pending:
            await message.answer("Заявка не найдена или уже подтверждена/отклонена.")
            return

        await message.answer("Платеж подтвержден. Выполняю выдачу ключа.")
        success = await _process_approved_p2p_request(bot, request_id, pending)
        if success:
            await message.answer("Ключ успешно выдан.")
        else:
            await message.answer(
                "Выдача не завершилась. Заявка сохранена, можно повторить подтверждение позже."
            )

    @user_router.message(Command(commands=["decline_p2p"]))
    async def admin_decline_p2p_handler(message: types.Message, command: CommandObject):
        if not _is_admin(message.from_user.id):
            return
        request_id = _p2p_request_id_from_command(message, command)
        if not request_id:
            await message.answer("Укажите ID заявки: /decline_p2p <request_id>")
            return

        pending = get_p2p_request(request_id)
        if not pending:
            await message.answer("Заявка не найдена или уже подтверждена/отклонена.")
            return

        delete_p2p_request(request_id)
        await message.answer(await _notify_p2p_declined(message.bot, pending["user_id"]))

    @user_router.callback_query(F.data.startswith("p2p_approve_"))
    async def admin_approve_p2p_callback(callback: types.CallbackQuery, bot: Bot):
        if not _is_admin(callback.from_user.id):
            await callback.answer("У вас нет прав для этого действия.", show_alert=True)
            return

        request_id = callback.data.replace("p2p_approve_", "")
        pending = get_p2p_request(request_id)
        if not pending:
            await callback.answer(
                "Заявка не найдена или уже обработана.", show_alert=True
            )
            await callback.message.edit_text("⚠️ Заявка уже была обработана ранее.")
            return

        await callback.answer("Платеж подтвержден.")
        await callback.message.edit_text(
            "✅ Платеж подтвержден. Выполняю выдачу ключа."
        )
        success = await _process_approved_p2p_request(bot, request_id, pending)
        if success:
            await callback.message.edit_text(
                "✅ Платеж подтвержден. Ключ успешно выдан."
            )
        else:
            await callback.message.edit_text(
                "⚠️ Выдача завершилась ошибкой. Заявка восстановлена, подтверждение можно повторить."
            )

    @user_router.callback_query(F.data.startswith("p2p_decline_"))
    async def admin_decline_p2p_callback(callback: types.CallbackQuery):
        if not _is_admin(callback.from_user.id):
            await callback.answer("У вас нет прав для этого действия.", show_alert=True)
            return

        request_id = callback.data.replace("p2p_decline_", "")
        pending = get_p2p_request(request_id)
        if not pending:
            await callback.answer(
                "Заявка не найдена или уже обработана.", show_alert=True
            )
            await callback.message.edit_text("⚠️ Заявка уже была обработана ранее.")
            return

        delete_p2p_request(request_id)
        await callback.answer("Заявка отклонена.")
        await callback.message.edit_text(
            await _notify_p2p_declined(callback.bot, pending["user_id"])
        )

    @user_router.message(F.text)
    @registration_required
    async def unknown_message_handler(message: types.Message):
        if message.text.startswith("/"):
            await message.answer("Такой команды не существует. Попробуйте /start.")
        else:
            await message.answer(
                "Я не понимаю эту команду. Пожалуйста, используйте кнопки меню."
            )

    return user_router


async def process_successful_onboarding(
    callback: types.CallbackQuery, state: FSMContext
):
    await callback.answer("✅ Спасибо! Доступ предоставлен.")
    set_terms_agreed(callback.from_user.id)
    await state.clear()
    await callback.message.delete()
    await callback.message.answer(
        "Приятного использования!", reply_markup=keyboards.main_reply_keyboard
    )
    await show_main_menu(callback.message)


async def is_url_reachable(url: str) -> bool:
    pattern = re.compile(r"^(https?://)" r"(([a-zA-Z0-9-]+\.)+[a-zA-Z]{2,})" r"(/.*)?$")
    if not re.match(pattern, url):
        return False

    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=5)
        ) as session:
            async with session.head(url, allow_redirects=False) as response:
                if response.status < 300:
                    return True
                if 300 <= response.status < 400 and response.headers.get("Location"):
                    return True
                if response.status != 405:
                    return False

            async with session.get(url, allow_redirects=False) as response:
                if response.status < 300:
                    return True
                if 300 <= response.status < 400 and response.headers.get("Location"):
                    return True
                return False
    except Exception as e:
        logger.warning(f"URL validation failed for {url}. Error: {e}")
        return False


async def notify_admin_of_purchase(bot: Bot, metadata: dict):
    if get_setting("enable_admin_payment_notifications") == "false":
        return

    if not _get_admin_ids():
        logger.warning(
            "Admin notification skipped: admin_telegram_id is not set in settings."
        )
        return

    try:
        user_id = metadata.get("user_id")
        months = metadata.get("months")
        price = float(metadata.get("price"))
        host_name = metadata.get("host_name")
        plan_id = metadata.get("plan_id")
        payment_method = metadata.get("payment_method", "Unknown")

        user_info = get_user(user_id)
        plan_info = get_plan_by_id(plan_id)

        username = user_info.get("username", "N/A") if user_info else "N/A"
        plan_name = (
            plan_info.get("plan_name", f"{months} мес.")
            if plan_info
            else f"{months} мес."
        )

        # Escape user provided values for HTML
        safe_username = html.quote(username)
        safe_host_name = html.quote(host_name)
        safe_plan_name = html.quote(plan_name)
        safe_payment_method = html.quote(payment_method)

        message_text = (
            "🎉 <b>Новая покупка!</b> 🎉\n\n"
            f"👤 <b>Пользователь:</b> @{safe_username} (ID: <code>{user_id}</code>)\n"
            f"🌍 <b>Сервер:</b> {safe_host_name}\n"
            f"📄 <b>Тариф:</b> {safe_plan_name}\n"
            f"💰 <b>Сумма:</b> {price:.2f} RUB\n"
            f"💳 <b>Способ оплаты:</b> {safe_payment_method}"
        )

        await _send_to_admins(bot, message_text, parse_mode="HTML")
        logger.info(f"Admin notification sent for a new purchase by user {user_id}.")

    except Exception as e:
        logger.error(
            f"Failed to send admin notification for purchase: {e}", exc_info=True
        )


async def notify_admin_of_trial(
    bot: Bot, user_id: int, host_name: str, duration_days: int
):
    if get_setting("enable_admin_trial_notifications") == "false":
        return

    if not _get_admin_ids():
        return

    try:
        user_info = get_user(user_id)
        username = user_info.get("username", "N/A") if user_info else "N/A"

        safe_username = html.quote(username)
        safe_host_name = html.quote(host_name)

        message_text = (
            "🎁 <b>Взят пробный ключ!</b>\n\n"
            f"👤 <b>Пользователь:</b> @{safe_username} (ID: <code>{user_id}</code>)\n"
            f"🌍 <b>Сервер:</b> {safe_host_name}\n"
            f"⏳ <b>Срок:</b> {duration_days} дн."
        )

        await _send_to_admins(bot, message_text, parse_mode="HTML")
        logger.info(f"Admin notification sent for TRIAL by user {user_id}.")
    except Exception as e:
        logger.error(f"Failed to send admin notification for trial: {e}", exc_info=True)


async def get_usdt_rub_rate() -> Decimal | None:
    url = "https://api.binance.com/api/v3/ticker/price"
    params = {"symbol": "USDTRUB"}

    try:
        timeout = aiohttp.ClientTimeout(total=10, connect=3, sock_read=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, params=params) as response:
                response.raise_for_status()
                data = await response.json()
                price_str = data.get("price")
                if price_str:
                    logger.info(f"Got USDT RUB: {price_str}")
                    return Decimal(price_str)
                logger.error("Can't find 'price' in Binance response.")
                return None
    except Exception as e:
        logger.error(f"Error getting USDT RUB Binance rate: {e}", exc_info=True)
        return None


async def _create_mtg_proxy_after_payment(
    bot: "Bot",
    processing_message,
    user_id: int,
    host_name: str,
    plan_id: int,
    key_id: int,
    action: str,
    months: int,
    price: float,
    metadata: dict,
    plan: dict | None,
    target_expiry_ms: int,
) -> bool:
    """Handle the MTG proxy creation/renewal after successful payment."""
    from shop_bot.data_manager.database import (
        get_user_keys,
        get_key_by_id,
        update_key_info,
        update_key_plan_id,
    )

    if not _payment_attempt_is_current(metadata):
        return False
    days = months * 30
    try:
        if action == "extend" and key_id:
            # Renewal: call MTG panel renew endpoint
            existing_key = get_key_by_id(key_id)
            if not existing_key or existing_key.get("user_id") != user_id:
                await processing_message.edit_text("❌ Ключ для продления не найден.")
                return False
            proxy_name = existing_key["key_email"]
            node_id = int(existing_key["xui_client_uuid"])
            panel_details = await mtg_api.get_proxy_details(host_name, proxy_name)
            if not _payment_attempt_is_current(metadata):
                return False
            panel_expiry_ms = int((panel_details or {}).get("expiry_timestamp_ms") or 0)
            if not panel_details or panel_expiry_ms <= 0:
                logger.error(
                    "MTG panel expiry is unavailable for %s; refusing a relative renew",
                    proxy_name,
                )
                return False
            current_expiry_ms = panel_expiry_ms
            if panel_details and panel_details.get("node_id") is not None:
                node_id = int(panel_details["node_id"])
            if current_expiry_ms >= int(target_expiry_ms):
                new_expiry_ms = current_expiry_ms
            else:
                base_ms = max(
                    current_expiry_ms,
                    time_utils.get_timestamp_ms(time_utils.get_msk_now()),
                )
                remaining_ms = max(1, int(target_expiry_ms) - base_ms)
                days = max(1, (remaining_ms + 86_400_000 - 1) // 86_400_000)
                new_expiry_ms = await mtg_api.renew_proxy_for_user(
                    host_name, proxy_name, node_id, days, current_expiry_ms
                )
                if not _payment_attempt_is_current(metadata):
                    return False
                if not new_expiry_ms:
                    await processing_message.edit_text(
                        "❌ Не удалось продлить прокси. Обратитесь в поддержку."
                    )
                    return False
            new_expiry_dt = time_utils.from_timestamp_ms(new_expiry_ms)
            proxy_link = (panel_details or {}).get(
                "connection_string"
            ) or existing_key.get("connection_string")
            if not proxy_link:
                logger.error("MTG proxy link is unavailable for key_id=%s", key_id)
                return False
            if not update_key_info(
                key_id,
                new_expiry_dt,
                proxy_link,
                xui_client_uuid=str(node_id),
            ):
                logger.error(
                    "MTG proxy was renewed/recovered but DB update failed for key_id=%s",
                    key_id,
                )
                return False
            if not update_key_plan_id(key_id, int(plan_id)):
                logger.error(
                    "MTG proxy was renewed/recovered but plan update failed for key_id=%s",
                    key_id,
                )
                return False
            used_key_id = key_id
        else:
            # New proxy
            proxy_name = str(metadata.get("fulfillment_key_email") or "").strip()
            if not proxy_name:
                key_num = get_next_key_number(user_id)
                proxy_name = f"user{user_id}key{key_num}mtg"
                metadata["fulfillment_key_email"] = proxy_name
                provider_payment_id = metadata.get("provider_payment_id")
                if provider_payment_id and not update_reserved_transaction_metadata(
                    str(provider_payment_id), metadata
                ):
                    logger.error(
                        "Could not persist MTG proxy identity for payment %s",
                        provider_payment_id,
                    )
                    return False

            existing_proxy_key = next(
                (
                    key
                    for key in get_user_keys(user_id)
                    if key.get("service_type") == "mtg"
                    and key.get("key_email") == proxy_name
                ),
                None,
            )
            if existing_proxy_key:
                used_key_id = int(existing_proxy_key["key_id"])
                proxy_link = existing_proxy_key.get("connection_string")
                new_expiry_dt = time_utils.parse_iso_to_msk(
                    existing_proxy_key.get("expiry_date")
                )
                if not proxy_link or not new_expiry_dt:
                    logger.error(
                        "Stored MTG fulfillment is incomplete for key_id=%s",
                        used_key_id,
                    )
                    return False
            else:
                result = await mtg_api.get_proxy_details(host_name, proxy_name)
                if not _payment_attempt_is_current(metadata):
                    return False
                if result and not all(
                    (
                        result.get("node_id") is not None,
                        result.get("connection_string"),
                        int(result.get("expiry_timestamp_ms") or 0) > 0,
                    )
                ):
                    logger.error(
                        "MTG panel returned incomplete existing proxy details for %s",
                        proxy_name,
                    )
                    return False
                if not result:
                    result = await mtg_api.create_proxy_for_user(
                        host_name, proxy_name, days
                    )
                if not _payment_attempt_is_current(metadata):
                    return False
                if not result:
                    await processing_message.edit_text(
                        "❌ Не удалось создать прокси. Обратитесь в поддержку."
                    )
                    return False
                proxy_link = result["connection_string"]
                new_expiry_ms = result["expiry_timestamp_ms"]
                new_expiry_dt = time_utils.from_timestamp_ms(new_expiry_ms)
                used_key_id = add_new_key(
                    user_id=user_id,
                    host_name=host_name,
                    xui_client_uuid=str(result["node_id"]),
                    key_email=proxy_name,
                    expiry_timestamp_ms=new_expiry_ms,
                    connection_string=proxy_link,
                    plan_id=plan_id,
                    service_type="mtg",
                )
                if not used_key_id:
                    logger.error(
                        "MTG proxy was created but DB insert failed for %s",
                        proxy_name,
                    )
                    return False
    except Exception as e:
        logger.error(
            f"MTG proxy creation/renewal failed for user {user_id}: {e}", exc_info=True
        )
        await processing_message.edit_text(
            "❌ Ошибка при создании прокси. Обратитесь в поддержку."
        )
        return False

    # Shared: referrals, stats, transaction log
    try:
        user_data = get_user(user_id) or {}
        referrer_id = user_data.get("referred_by")
        reward = Decimal("0")
        if referrer_id:
            percentage = Decimal(get_setting("referral_percentage") or "0")
            reward = (Decimal(str(price)) * percentage / 100).quantize(Decimal("0.01"))
        provider_payment_id = metadata.get("provider_payment_id")
        accounting_applied_now = True
        if provider_payment_id:
            accounting_applied_now = apply_payment_accounting_once(
                str(provider_payment_id),
                user_id,
                price,
                months,
                int(referrer_id) if referrer_id else None,
                float(reward),
                metadata,
            )
            if accounting_applied_now is None:
                return False
            if not accounting_applied_now and not metadata.get("accounting_applied"):
                logger.error(
                    "Could not atomically apply MTG accounting for payment %s",
                    provider_payment_id,
                )
                return False
        else:
            if referrer_id and float(reward) > 0:
                add_to_referral_balance(referrer_id, float(reward))
            update_user_stats(user_id, price, months)

        if accounting_applied_now and referrer_id and float(reward) > 0:
            try:
                referrer_username = user_data.get("username", "пользователь")
                await bot.send_message(
                    referrer_id,
                    f"🎉 Ваш реферал @{referrer_username} совершил покупку на сумму {price:.2f} RUB!\n"
                    f"💰 На ваш баланс начислено вознаграждение: {reward:.2f} RUB.",
                )
            except Exception:
                pass

        payment_id_for_log = (
            str(provider_payment_id).strip()
            if provider_payment_id
            else str(uuid.uuid4())
        )
        existing_status = (
            _get_transaction_status(payment_id_for_log) if provider_payment_id else None
        )
        if provider_payment_id and existing_status in {"pending", "processing", "paid"}:
            logger.info(
                "Skipping duplicate MTG transaction insert for provider payment_id=%s status=%s user_id=%s",
                payment_id_for_log,
                existing_status,
                user_id,
            )
        else:
            user_info = get_user(user_id)
            log_transaction(
                username=user_info.get("username", "N/A") if user_info else "N/A",
                transaction_id=None,
                payment_id=payment_id_for_log,
                user_id=user_id,
                status="paid",
                amount_rub=price,
                amount_currency=None,
                currency_name=None,
                payment_method=metadata.get("payment_method", "Unknown"),
                metadata=json.dumps(
                    {
                        "plan_id": plan_id,
                        "plan_name": (metadata.get("plan_name", "Unknown")),
                        "host_name": host_name,
                        "service_type": "mtg",
                        "customer_email": metadata.get("customer_email"),
                    }
                ),
            )
    except Exception as e:
        logger.error(
            f"MTG post-payment stats/log error for user {user_id}: {e}", exc_info=True
        )
        return False

    try:
        try:
            await processing_message.delete()
        except Exception as e:
            logger.warning("Could not delete payment processing message: %s", e)
    except Exception as e:
        logger.warning("Could not delete MTG processing message: %s", e)

    # Determine display key number (count only MTG proxy keys)
    all_mtg_keys = [k for k in get_user_keys(user_id) if k.get("service_type") == "mtg"]
    displayed_key_number = len(all_mtg_keys)
    for idx, k in enumerate(all_mtg_keys):
        if int(k.get("key_id", 0)) == int(used_key_id or 0):
            displayed_key_number = idx + 1
            break

    final_text = get_proxy_purchase_success_text(
        action=action,
        key_number=displayed_key_number,
        expiry_date=new_expiry_dt,
        proxy_link=proxy_link,
    )
    try:
        await bot.send_message(
            chat_id=user_id,
            text=final_text,
            reply_markup=keyboards.create_proxy_info_keyboard(
                int(used_key_id or 0), proxy_link
            ),
            parse_mode="HTML",
        )
    except Exception as e:
        logger.error(
            "MTG access was issued but success message failed for user %s: %s",
            user_id,
            e,
            exc_info=True,
        )
    try:
        await notify_admin_of_purchase(bot, metadata)
    except Exception as e:
        logger.warning("MTG admin purchase notification failed: %s", e)
    return True


def _build_hosts_for_payment(
    user_id: int, action: str | None, host_name: str, key_id: int
) -> tuple[str, int | None, list[tuple[str, str]], str | None]:
    """Prepare target hosts and emails for payment fulfillment."""
    normalized_action = action if action and str(action) != "None" else "new"

    key_number: int | None = None
    if normalized_action == "new" or host_name == "ALL":
        key_number = get_next_key_number(user_id)

    hosts_to_process: list[tuple[str, str]] = []
    if host_name == "ALL":
        hosts_data = get_all_hosts(only_enabled=True)
        for host in hosts_data:
            email = f"user{user_id}-global-{host['host_name'].replace(' ', '').lower()}"
            hosts_to_process.append((host["host_name"], email))
        return normalized_action, key_number, hosts_to_process, None

    if normalized_action == "new":
        email = f"user{user_id}-key{key_number}-{host_name.replace(' ', '').lower()}"
        hosts_to_process.append((host_name, email))
        return normalized_action, key_number, hosts_to_process, None

    if normalized_action == "extend":
        key_data = get_key_by_id(key_id)
        if not key_data or key_data["user_id"] != user_id:
            return (
                normalized_action,
                key_number,
                [],
                "❌ Ошибка: ключ для продления не найден.",
            )
        hosts_to_process.append((host_name, key_data["key_email"]))
        return normalized_action, key_number, hosts_to_process, None

    return normalized_action, key_number, [], "❌ Неверное действие оплаты."


def _p2p_request_id_from_command(message: types.Message, command: CommandObject) -> str:
    if command and command.args:
        return command.args.strip()

    text = message.text or ""
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) == 2 else ""


async def _process_approved_p2p_request(
    bot: Bot, request_id: str, pending: dict
) -> bool:
    """Fulfil a manual payment through the same durable state machine as providers."""
    payment_id = f"p2p-{request_id}"
    metadata = dict(pending)
    metadata.update(
        {
            "payment_method": "P2P",
            "provider_payment_id": payment_id,
        }
    )

    status = _get_transaction_status(payment_id)
    if status == "paid":
        delete_p2p_request(request_id)
        return True
    if status is None:
        if not create_pending_transaction(
            payment_id,
            int(metadata["user_id"]),
            float(metadata["price"]),
            metadata,
        ):
            return False

    reserved = reserve_pending_transaction(
        payment_id,
        metadata,
        payment_method="P2P",
    )
    if reserved is None:
        return False

    processed_ok = False
    try:
        processed_ok = await process_successful_payment(bot, reserved)
    except Exception:
        logger.exception("P2P fulfillment failed for request %s", request_id)
    finally:
        finalized = finalize_reserved_transaction(
            payment_id,
            success=processed_ok,
            metadata=reserved,
            payment_method="P2P",
        )
    if not finalized:
        logger.error(
            "Could not finalize P2P transaction %s after processing=%s",
            payment_id,
            processed_ok,
        )
        return False
    if processed_ok:
        delete_p2p_request(request_id)
    return processed_ok


def _target_expiry_ms_for_xui_payment(
    user_id: int,
    days_to_add: int,
    hosts_to_process: list[tuple[str, str]],
    metadata: dict | None = None,
) -> int:
    """Return the stable absolute expiry used for idempotent XUI fulfillment."""
    metadata = metadata if isinstance(metadata, dict) else {}
    existing_target = metadata.get("fulfillment_target_expiry_ms")
    try:
        existing_target_int = int(existing_target or 0)
        if existing_target_int > 0:
            return existing_target_int
    except (TypeError, ValueError):
        pass

    now = time_utils.get_msk_now()
    base_expiry = now
    target_hosts = {host_name for host_name, _email in hosts_to_process}
    for key in get_user_keys(user_id):
        if key.get("service_type", "xui") != "xui":
            continue
        if target_hosts and key.get("host_name") not in target_hosts:
            continue
        expiry = time_utils.parse_iso_to_msk(key.get("expiry_date"))
        if expiry and expiry > base_expiry:
            base_expiry = expiry

    target_dt = base_expiry + timedelta(days=int(days_to_add))
    target_ms = time_utils.get_timestamp_ms(target_dt)
    metadata["fulfillment_target_expiry_ms"] = target_ms
    return target_ms


def _target_expiry_ms_for_service_payment(
    user_id: int,
    days_to_add: int,
    host_name: str,
    service_type: str,
    key_id: int,
    metadata: dict,
) -> int:
    existing_target = metadata.get("fulfillment_target_expiry_ms")
    try:
        if int(existing_target or 0) > 0:
            return int(existing_target)
    except (TypeError, ValueError):
        pass

    now = time_utils.get_msk_now()
    base_expiry = now
    candidates = get_user_keys(user_id)
    for key in candidates:
        if str(key.get("service_type") or "xui") != service_type:
            continue
        if key_id and int(key.get("key_id") or 0) != int(key_id):
            continue
        if not key_id and key.get("host_name") != host_name:
            continue
        expiry = time_utils.parse_iso_to_msk(key.get("expiry_date"))
        if expiry and expiry > base_expiry:
            base_expiry = expiry

    target_ms = time_utils.get_timestamp_ms(
        base_expiry + timedelta(days=int(days_to_add))
    )
    metadata["fulfillment_target_expiry_ms"] = target_ms
    return target_ms


async def _execute_payment_for_hosts(
    user_id: int,
    purchase_host_name: str,
    action: str,
    plan_id: int,
    days_to_add: int,
    hosts_to_process: list[tuple[str, str]],
    key_id: int,
    target_expiry_ms: int | None = None,
    preserve_longer_expiry: bool = True,
    metadata: dict | None = None,
) -> tuple[list[dict], int | None]:
    """Create/extend keys on all target hosts and update DB."""
    results: list[dict] = []
    primary_key_id: int | None = None
    unavailable_hosts = set()
    if purchase_host_name == "ALL":
        if target_expiry_ms and preserve_longer_expiry:
            target_hosts = {name for name, _ in hosts_to_process}
            local_keys = await asyncio.to_thread(get_user_keys, user_id)
            target_expiry_ms = max(
                [target_expiry_ms] + [
                    time_utils.get_timestamp_ms(expiry)
                    for key in local_keys
                    if key.get("service_type", "xui") == "xui"
                    and key.get("host_name") in target_hosts
                    and (expiry := time_utils.parse_iso_to_msk(key.get("expiry_date")))
                ]
            )
        now = time_utils.get_msk_now()
        for health in await asyncio.to_thread(get_all_xui_host_health):
            checked = time_utils.parse_iso_to_msk(health.get("checked_at"))
            if (not health.get("is_available") and checked
                    and 0 <= (now - checked).total_seconds() <= 300):
                unavailable_hosts.add(health["host_name"])

    async def process_host(item):
        nonlocal primary_key_id
        h_name, h_email = item
        try:
            if h_name in unavailable_hosts:
                return  # DB entitlement and reconciliation retain this host's term.
            if metadata is not None and not _payment_attempt_is_current(metadata):
                return
            existing_key_db = None
            if purchase_host_name == "ALL" or action == "new":
                # Reuse existing key on the same host to preserve trial/global clients.
                existing_key_db = _find_existing_xui_key_for_host(user_id, h_name)
                if existing_key_db:
                    h_email = existing_key_db["key_email"]

            if target_expiry_ms:
                res = await xui_api.create_or_update_key_on_host_absolute_expiry(
                    host_name=h_name,
                    email=h_email,
                    target_expiry_ms=int(target_expiry_ms),
                    telegram_id=str(user_id),
                    preserve_longer_expiry=(
                        preserve_longer_expiry and purchase_host_name != "ALL"
                    ),
                )
            else:
                res = await xui_api.create_or_update_key_on_host(
                    host_name=h_name,
                    email=h_email,
                    days_to_add=days_to_add,
                    telegram_id=str(user_id),
                )
            if metadata is not None and not _payment_attempt_is_current(metadata):
                return
            if not res or (
                purchase_host_name == "ALL"
                and target_expiry_ms
                and int(res["expiry_timestamp_ms"]) != target_expiry_ms
            ):
                return

            if existing_key_db:
                expiry_datetime = time_utils.from_timestamp_ms(
                    res["expiry_timestamp_ms"]
                )
                updated = update_key_info(
                    existing_key_db["key_id"],
                    expiry_datetime,
                    res["connection_string"],
                    xui_client_uuid=res.get("client_uuid"),
                )
                if action == "new" or purchase_host_name == "ALL":
                    updated = updated and update_key_plan_id(
                        existing_key_db["key_id"], int(plan_id)
                    )
                if not updated:
                    logger.error(
                        "XUI key was updated on host %s but DB update failed for key_id=%s.",
                        h_name,
                        existing_key_db["key_id"],
                    )
                    return
                results.append(res)
                if purchase_host_name != "ALL" and primary_key_id is None:
                    primary_key_id = int(existing_key_db["key_id"])
            elif action == "new":
                new_key_id = add_new_key(
                    user_id,
                    h_name,
                    res["client_uuid"],
                    res["email"],
                    res["expiry_timestamp_ms"],
                    res["connection_string"],
                    int(plan_id),
                )
                if new_key_id is None:
                    logger.error(
                        "XUI key was created on host %s but DB insert/upsert failed for email %s.",
                        h_name,
                        res.get("email"),
                    )
                    return
                results.append(res)
                if purchase_host_name != "ALL" and primary_key_id is None:
                    primary_key_id = int(new_key_id)
            elif action == "extend" and purchase_host_name != "ALL":
                expiry_datetime = time_utils.from_timestamp_ms(
                    res["expiry_timestamp_ms"]
                )
                updated = update_key_info(
                    key_id, expiry_datetime, res["connection_string"]
                )
                updated = updated and update_key_plan_id(key_id, int(plan_id))
                if not updated:
                    logger.error(
                        "XUI key was extended on host %s but DB update failed for key_id=%s.",
                        h_name,
                        key_id,
                    )
                    return
                results.append(res)
                if primary_key_id is None:
                    primary_key_id = int(key_id)
        except Exception as e:
            logger.error(f"Failed to process key on host {h_name}: {e}")

    await run_panel_jobs(hosts_to_process, lambda item: item[0], process_host)
    host_order = {name: index for index, (name, _email) in enumerate(hosts_to_process)}
    results.sort(key=lambda result: host_order[result["host_name"]])
    return results, primary_key_id


@serialize_user_operation(lambda bot, metadata: (metadata or {}).get("user_id"))
async def process_successful_payment(bot: Bot, metadata: dict) -> bool:
    pending_flag_set = False
    attempt_owner = metadata.get("processing_attempt_id")
    if not _payment_attempt_is_current(metadata):
        return False
    is_fulfillment_retry = _is_payment_fulfillment_retry(metadata)
    try:
        logger.info(
            "Processing successful payment for user %s provider_payment_id=%s plan_id=%s action=%s",
            metadata.get("user_id"),
            metadata.get("provider_payment_id"),
            metadata.get("plan_id"),
            metadata.get("action"),
        )

        user_id = int(metadata["user_id"])

        # ========== RACE CONDITION PROTECTION ==========
        # Atomically acquire the per-user processing flag.
        if not set_pending_payment(user_id, True, owner=attempt_owner):
            logger.warning(
                f"Payment already being processed for user {user_id}. Ignoring duplicate webhook."
            )
            return False
        pending_flag_set = True
        # ===============================================

        months = int(metadata["months"])
        price = float(metadata["price"])
        action = metadata["action"]
        key_id = int(metadata["key_id"])
        host_name = metadata["host_name"]
        plan_id = int(metadata["plan_id"])
        chat_id_to_delete = metadata.get("chat_id")
        message_id_to_delete = metadata.get("message_id")

        # Additional safety check for keys
        if action in ["extend", "new"] and not host_name:
            logger.error(
                "Missing host_name in payment metadata provider_payment_id=%s plan_id=%s action=%s",
                metadata.get("provider_payment_id"),
                plan_id,
                action,
            )
            await bot.send_message(
                user_id,
                "❌ Произошла ошибка при обработке платежа: не указан сервер. Обратитесь в поддержку.",
            )
            set_pending_payment(user_id, False, owner=attempt_owner)
            pending_flag_set = False
            return False

        # The invoice snapshot is authoritative: changing/deleting a plan after
        # payment creation must not change what the customer receives.
        plan = get_plan_by_id(plan_id)
        service_type = metadata.get("service_type")
        if not service_type and plan:
            service_type = plan.get("service_type", "xui")
        if not service_type:
            logger.error(
                "Payment %s has neither a service snapshot nor an existing plan %s",
                metadata.get("provider_payment_id"),
                plan_id,
            )
            await bot.send_message(
                user_id,
                "❌ Не удалось определить тип оплаченной услуги. Обратитесь в поддержку.",
            )
            set_pending_payment(user_id, False, owner=attempt_owner)
            pending_flag_set = False
            return False
        metadata.setdefault("service_type", str(service_type))
        metadata.setdefault(
            "plan_name",
            plan.get("plan_name", f"{months} мес.") if plan else f"{months} мес.",
        )

    except (ValueError, TypeError) as e:
        logger.error(
            "FATAL: Could not parse payment metadata provider_payment_id=%s plan_id=%s action=%s: %s",
            metadata.get("provider_payment_id"),
            metadata.get("plan_id"),
            metadata.get("action"),
            e,
        )
        if pending_flag_set:
            set_pending_payment(user_id, False, owner=attempt_owner)
        return False
    except Exception as e:
        logger.error(
            f"An unexpected error occurred during initial payment processing for user {metadata.get('user_id')}: {e}",
            exc_info=True,
        )
        _err_user_id = metadata.get("user_id")
        if pending_flag_set:
            set_pending_payment(user_id, False, owner=attempt_owner)
        if _err_user_id:
            try:
                await bot.send_message(
                    int(_err_user_id),
                    "❌ Произошла непредвиденная ошибка при обработке платежа. Пожалуйста, обратитесь в поддержку.",
                )
            except Exception:
                pass
        return False

    if chat_id_to_delete and message_id_to_delete:
        try:
            await bot.delete_message(
                chat_id=chat_id_to_delete, message_id=message_id_to_delete
            )
        except Exception as e:
            logger.warning(f"Could not delete payment message: {e}")

    processing_message = _BestEffortProcessingMessage()
    if is_fulfillment_retry:
        logger.info(
            "Suppressing duplicate user status message for payment fulfillment retry user=%s payment=%s.",
            user_id,
            metadata.get("provider_payment_id"),
        )
    else:
        metadata["fulfillment_status_message_sent_at"] = (
            time_utils.get_msk_now().isoformat()
        )
        provider_payment_id = metadata.get("provider_payment_id")
        if provider_payment_id and not update_reserved_transaction_metadata(
            str(provider_payment_id), metadata
        ):
            logger.warning(
                "Could not persist user notification checkpoint for payment %s.",
                provider_payment_id,
            )
            if not _payment_attempt_is_current(metadata):
                set_pending_payment(user_id, False, owner=attempt_owner)
                return False
        try:
            processing_message = await bot.send_message(
                chat_id=user_id,
                text=f'✅ Оплата получена! Обрабатываю ваш запрос на сервере "{host_name}"...',
            )
        except Exception as e:
            logger.warning(
                "Payment fulfillment for user %s will continue without a processing message: %s",
                user_id,
                e,
            )

    try:
        if not _payment_attempt_is_current(metadata):
            return False
        # ── MTG Proxy branch ──────────────────────────────────────────────
        if service_type == "mtg":
            target_expiry_ms = _target_expiry_ms_for_service_payment(
                user_id=user_id,
                days_to_add=months * 30,
                host_name=host_name,
                service_type="mtg",
                key_id=key_id,
                metadata=metadata,
            )
            provider_payment_id = metadata.get("provider_payment_id")
            if provider_payment_id and not update_reserved_transaction_metadata(
                str(provider_payment_id), metadata
            ):
                logger.error(
                    "Could not persist MTG fulfillment target for payment %s.",
                    provider_payment_id,
                )
                return False
            return await _create_mtg_proxy_after_payment(
                bot=bot,
                processing_message=processing_message,
                user_id=user_id,
                host_name=host_name,
                plan_id=int(plan_id),
                key_id=int(key_id),
                action=action,
                months=months,
                price=float(metadata.get("price", 0)),
                metadata=metadata,
                plan=plan,
                target_expiry_ms=target_expiry_ms,
            )
        # ─────────────────────────────────────────────────────────────────

        action, key_number, hosts_to_process, prep_error = _build_hosts_for_payment(
            user_id=user_id, action=action, host_name=host_name, key_id=key_id
        )
        if prep_error:
            await processing_message.edit_text(prep_error)
            return False

        if host_name != "ALL" and action == "new" and hosts_to_process:
            stable_email = str(
                metadata.get("fulfillment_key_email") or hosts_to_process[0][1]
            ).strip()
            metadata["fulfillment_key_email"] = stable_email
            hosts_to_process = [(hosts_to_process[0][0], stable_email)]

        days_to_add = months * 30
        target_expiry_ms = _target_expiry_ms_for_xui_payment(
            user_id, days_to_add, hosts_to_process, metadata
        )
        provider_payment_id = metadata.get("provider_payment_id")
        if provider_payment_id and not update_reserved_transaction_metadata(
            str(provider_payment_id), metadata, days_to_add if host_name == "ALL" else None
        ):
            logger.error(
                "Could not persist fulfillment target for payment %s.",
                provider_payment_id,
            )
            await processing_message.edit_text(
                "❌ Не удалось безопасно подготовить выдачу подписки. "
                "Я повторю попытку автоматически."
            )
            return False
        if provider_payment_id and host_name == "ALL":
            target_expiry_ms = int(metadata.get("fulfillment_target_expiry_ms") or target_expiry_ms)
        results, primary_key_id = await _execute_payment_for_hosts(
            user_id=user_id,
            purchase_host_name=host_name,
            action=action,
            plan_id=int(plan_id),
            days_to_add=days_to_add,
            hosts_to_process=hosts_to_process,
            key_id=key_id,
            target_expiry_ms=target_expiry_ms,
            preserve_longer_expiry=not bool(
                metadata.get("fulfillment_target_corrected_at")
            ),
            metadata=metadata,
        )

        if not results:
            await processing_message.edit_text(
                "❌ Не удалось создать/обновить ни одного ключа."
            )
            return False
        if host_name == "ALL" and len(results) != len(hosts_to_process):
            successful_hosts = {r.get("host_name") for r in results}
            failed_hosts = [
                host
                for host, _email in hosts_to_process
                if host not in successful_hosts
            ]
            if not provider_payment_id or not commit_global_payment_entitlement(
                str(provider_payment_id), metadata,
                list(successful_hosts), [host for host, _ in hosts_to_process],
            ):
                logger.error("Could not persist deferred global payment entitlement.")
                return False
            logger.warning(
                "Global payment activated for user %s: %s/%s hosts, deferred=%s",
                user_id,
                len(results),
                len(hosts_to_process),
                failed_hosts,
            )

        price = float(metadata.get("price"))

        user_data = get_user(user_id)
        referrer_id = user_data.get("referred_by")
        reward = Decimal("0")
        if referrer_id:
            percentage = Decimal(get_setting("referral_percentage") or "0")
            reward = (Decimal(str(price)) * percentage / 100).quantize(Decimal("0.01"))

        provider_payment_id = metadata.get("provider_payment_id")
        accounting_applied_now = True
        if provider_payment_id:
            accounting_applied_now = apply_payment_accounting_once(
                str(provider_payment_id),
                user_id,
                price,
                months,
                int(referrer_id) if referrer_id else None,
                float(reward),
                metadata,
            )
            if accounting_applied_now is None:
                return False
            if not accounting_applied_now and not metadata.get("accounting_applied"):
                logger.error(
                    "Could not atomically apply accounting for payment %s.",
                    provider_payment_id,
                )
                return False
        else:
            if referrer_id and float(reward) > 0:
                add_to_referral_balance(referrer_id, float(reward))
            update_user_stats(user_id, price, months)

        if accounting_applied_now and referrer_id and float(reward) > 0:
            try:
                referrer_username = user_data.get("username", "пользователь")
                await bot.send_message(
                    referrer_id,
                    f"🎉 Ваш реферал @{referrer_username} совершил покупку на сумму {price:.2f} RUB!\n"
                    f"💰 На ваш баланс начислено вознаграждение: {reward:.2f} RUB.",
                )
            except Exception as e:
                logger.warning(
                    f"Could not send referral reward notification to {referrer_id}: {e}"
                )

        user_info = get_user(user_id)

        payment_id_for_log = (
            str(provider_payment_id).strip()
            if provider_payment_id
            else str(uuid.uuid4())
        )

        log_username = user_info.get("username", "N/A") if user_info else "N/A"
        log_status = "paid"
        log_amount_rub = float(price)
        log_method = metadata.get("payment_method", "Unknown")

        log_metadata = json.dumps(
            {
                "plan_id": metadata.get("plan_id"),
                "plan_name": metadata.get("plan_name", "Unknown"),
                "service_type": metadata.get("service_type", "xui"),
                "host_name": metadata.get("host_name"),
                "customer_email": metadata.get("customer_email"),
            }
        )

        existing_status = (
            _get_transaction_status(payment_id_for_log) if provider_payment_id else None
        )
        if provider_payment_id and existing_status in {"pending", "processing", "paid"}:
            logger.info(
                "Skipping duplicate transaction insert for provider payment_id=%s status=%s user_id=%s",
                payment_id_for_log,
                existing_status,
                user_id,
            )
        else:
            log_transaction(
                username=log_username,
                transaction_id=None,
                payment_id=payment_id_for_log,
                user_id=user_id,
                status=log_status,
                amount_rub=log_amount_rub,
                amount_currency=None,
                currency_name=None,
                payment_method=log_method,
                metadata=log_metadata,
            )

        try:
            await processing_message.delete()
        except Exception as e:
            logger.warning("Could not delete payment processing message: %s", e)

        # Prepare success message
        # If multiple results (ALL hosts), show generic success or first key.
        # Prefer showing subscription link if ALL.

        # Taking the first result for expiry/key_info display purposes
        first_res = results[0]
        connection_string = first_res["connection_string"]
        if not connection_string:
            logger.error(
                f"connection_string is None for user {user_id} on host {host_name}. "
                "Protocol may be VMess/Trojan which is not yet fully implemented."
            )
            connection_string = (
                "⚠️ Ключ создан, но ссылка недоступна. Обратитесь к администратору."
            )
        new_expiry_date = time_utils.from_timestamp_ms(first_res["expiry_timestamp_ms"])

        # Count only VPN (xui) keys for display numbering
        all_user_xui_keys = [
            k for k in get_user_keys(user_id) if k.get("service_type", "xui") != "mtg"
        ]
        displayed_key_number = None
        if action == "new":
            displayed_key_number = key_number
        else:
            try:
                effective_key_id = (
                    primary_key_id if primary_key_id is not None else key_id
                )
                for idx, k in enumerate(all_user_xui_keys):
                    if int(k.get("key_id", 0)) == int(effective_key_id):
                        displayed_key_number = idx + 1
                        break
            except Exception:
                displayed_key_number = None
        if displayed_key_number is None:
            displayed_key_number = len(all_user_xui_keys)

        final_text = get_purchase_success_text(
            action=action,
            key_number=int(displayed_key_number),
            expiry_date=new_expiry_date,
            connection_string=connection_string,
        )

        if host_name == "ALL":
            domain = get_setting("domain")
            user_token = get_or_create_subscription_token(user_id)
            plan_name = metadata.get("plan_name") if metadata else None
            if not plan_name:
                plan_name = "—"

            final_text = (
                f"🎉 <b>Подписка активирована!</b>\n"
                f"<blockquote>📋 {plan_name}\n"
                f"📅 до {new_expiry_date.strftime('%d.%m.%Y')}</blockquote>\n"
            )

            if not user_token:
                # If token missing (legacy user?), try to generate one or warn
                # Since we can't easily generate here without importing database write logic, better notify admin or ask user to re-register/re-login.
                # Actually we can't re-login easily in bot.
                final_text += "\n\n⚠️ Ошибка: У вас отсутствует токен подписки. Пожалуйста, обратитесь к администратору."
            elif not domain:
                final_text += "\n\n⚠️ Не удалось сгенерировать ссылку. Администратор не настроил домен (Admin Panel -> Settings -> Ваш домен)."
            else:
                if not domain.startswith("http"):
                    sub_link = f"https://{domain}/sub/{user_token}"
                else:
                    sub_link = f"{domain}/sub/{user_token}"

                final_text += (
                    f"\n🌍 <b>Ссылка-подписка:</b>\n<code>{sub_link}</code>\n\n"
                    f"{_subscription_clients_hint()}"
                )

            # Report failures if any
            failed_hosts = [
                h[0]
                for h in hosts_to_process
                if h[0] not in [r["host_name"] for r in results]
            ]
            if failed_hosts:
                final_text += (
                    f"\n\n🌍 Доступно серверов: {len(results)}. "
                    "Остальные временно недоступны и подключатся автоматически "
                    "после восстановления. Срок подписки сохранён."
                )

            try:
                await bot.send_message(
                    chat_id=user_id,
                    text=final_text,
                    reply_markup=(
                        keyboards.create_global_sub_keyboard(user_token)
                        if user_token
                        else keyboards.create_back_to_menu_keyboard()
                    ),
                )
            except Exception as e:
                logger.error(
                    "VPN access was issued but global success message failed for user %s: %s",
                    user_id,
                    e,
                    exc_info=True,
                )
        else:
            final_text += "\n\n<blockquote>📋 Скопируйте ключ → откройте Happ → нажмите <b>+</b> → вставьте ссылку из буфера обмена.</blockquote>"
            try:
                await bot.send_message(
                    chat_id=user_id,
                    text=final_text,
                    reply_markup=keyboards.create_key_info_keyboard(
                        primary_key_id if primary_key_id is not None else key_id,
                        connection_string,
                    ),
                )
            except Exception as e:
                logger.error(
                    "VPN access was issued but success message failed for user %s: %s",
                    user_id,
                    e,
                    exc_info=True,
                )

        try:
            await notify_admin_of_purchase(bot, metadata)
        except Exception as e:
            logger.warning("Admin purchase notification failed: %s", e)
        return True

    except Exception as e:
        logger.error(
            f"Error processing payment for user {user_id} on host {host_name}: {e}",
            exc_info=True,
        )
        try:
            await processing_message.edit_text("❌ Ошибка при выдаче ключа.")
        except Exception as edit_error:
            logger.warning(
                "Could not edit failed payment processing message for user %s: %s",
                user_id,
                edit_error,
            )
        return False
    finally:
        if pending_flag_set:
            set_pending_payment(user_id, False, owner=attempt_owner)
