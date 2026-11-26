import asyncio
import logging
import threading
from functools import wraps

import requests
from yookassa import Configuration
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from shop_bot.data_manager import database
from shop_bot.bot.handlers import get_user_router
from shop_bot.bot.middlewares import BanMiddleware, SafeCallbackMiddleware
from shop_bot.bot import handlers, support_handlers
from shop_bot.bot.support_handlers import get_support_router
from shop_bot.utils.admin_ids import parse_admin_telegram_ids
from shop_bot.utils.runtime_health import RuntimeHealth

logger = logging.getLogger(__name__)
TRUTHY_VALUES = {"1", "true", "yes", "on"}
DEFAULT_STARS_RUB_RATE = 1.6


def _serialize_lifecycle(method):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lifecycle_lock:
            return method(self, *args, **kwargs)

    return wrapper


def _fetch_bot_username_sync(token: str) -> str:
    response = requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=15)
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(f"Bot API getMe failed: {payload}")
    username = str(payload.get("result", {}).get("username") or "").strip()
    if not username:
        raise RuntimeError("Bot API returned empty username")
    return username


def _is_truthy(value) -> bool:
    return str(value).strip().lower() in TRUTHY_VALUES


def _parse_float(value, default: float = 0.0) -> float:
    try:
        return float(value) if value else default
    except (TypeError, ValueError):
        return default


class BotController:
    def __init__(self):
        self.runtime_health = RuntimeHealth()
        self._loop = None
        self._lifecycle_lock = threading.RLock()

        self.shop_bot = None
        self.shop_dp = None
        self.shop_task = None
        self.shop_is_running = False

        self.support_bot = None
        self.support_dp = None
        self.support_task = None
        self.support_is_running = False

    def set_loop(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop
        logger.info("BotController: Event loop has been set.")

    def get_bot_instance(self) -> Bot | None:
        return self.shop_bot

    async def _start_polling(self, bot, dp, name):
        logger.info("BotController: Polling task for '%s' has been started.", name)
        retry_delay = 5
        try:
            while self._is_bot_marked_running(name):
                try:
                    # The combined application owns SIGTERM/SIGINT. Dispatchers
                    # must not replace its shutdown handler when either bot starts.
                    await dp.start_polling(
                        bot, handle_signals=False, close_bot_session=False
                    )
                    break
                except asyncio.CancelledError:
                    logger.info(
                        "BotController: Polling task for '%s' was cancelled.", name
                    )
                    break
                except Exception as e:
                    if not self._is_bot_marked_running(name):
                        logger.info(
                            "BotController: Polling for '%s' is stopping after an internal error during shutdown.",
                            name,
                        )
                        break

                    logger.error(
                        "BotController: An error occurred during polling for '%s': %s. Retrying in %s seconds.",
                        name,
                        e,
                        retry_delay,
                        exc_info=True,
                    )
                    await asyncio.sleep(retry_delay)
                    retry_delay = min(retry_delay * 2, 60)
                else:
                    retry_delay = 5
        finally:
            logger.info("BotController: Polling for '%s' has gracefully stopped.", name)
            try:
                if bot:
                    await bot.session.close()
            except Exception:
                logger.error(
                    "BotController: Failed to close '%s' session.",
                    name,
                    exc_info=True,
                )
            finally:
                self._reset_bot_state(name, expected_bot=bot)

    def _is_bot_marked_running(self, name: str) -> bool:
        if name == "ShopBot":
            return self.shop_is_running
        if name == "SupportBot":
            return self.support_is_running
        return False

    def _reset_bot_state(self, name: str, expected_bot=None) -> None:
        if name == "ShopBot":
            if expected_bot is not None and self.shop_bot is not expected_bot:
                return
            self.shop_is_running = False
            self.shop_task = None
            self.shop_bot = None
            self.shop_dp = None
            return
        if name == "SupportBot":
            if expected_bot is not None and self.support_bot is not expected_bot:
                return
            self.support_is_running = False
            self.support_task = None
            self.support_bot = None
            self.support_dp = None

    def _prepare_shop_bot_payment_settings(self) -> tuple[bool, bool, bool, float]:
        yookassa_shop_id = database.get_setting("yookassa_shop_id")
        yookassa_secret_key = database.get_setting("yookassa_secret_key")
        yookassa_enabled = _is_truthy(
            database.get_setting("yookassa_enabled")
        ) and bool(yookassa_shop_id and yookassa_secret_key)

        cryptobot_token = database.get_setting("cryptobot_token")
        cryptobot_enabled = _is_truthy(
            database.get_setting("cryptobot_enabled")
        ) and bool(cryptobot_token)

        stars_enabled_setting = _is_truthy(database.get_setting("stars_enabled"))
        stars_rub_per_star = _parse_float(database.get_setting("stars_rub_per_star"))

        if stars_rub_per_star == 0.0 and stars_enabled_setting:
            stars_rub_per_star = DEFAULT_STARS_RUB_RATE
            database.update_setting("stars_rub_per_star", str(stars_rub_per_star))
            logger.info(
                "Telegram Stars: using auto-rate (%s RUB per star), saved to DB",
                stars_rub_per_star,
            )

        stars_enabled = bool(stars_enabled_setting and stars_rub_per_star > 0)

        if yookassa_enabled:
            Configuration.account_id = yookassa_shop_id
            Configuration.secret_key = yookassa_secret_key

        return yookassa_enabled, stars_enabled, cryptobot_enabled, stars_rub_per_star

    @_serialize_lifecycle
    def start_shop_bot(self):
        if self.shop_is_running or (
            self.shop_task is not None and not self.shop_task.done()
        ):
            return {"status": "error", "message": "Бот уже запущен."}

        if not self._loop or not self._loop.is_running():
            return {
                "status": "error",
                "message": "Критическая ошибка: цикл событий не установлен.",
            }

        token = database.get_setting("telegram_bot_token")
        bot_username = database.get_setting("telegram_bot_username")
        admin_id = database.get_setting("admin_telegram_id")

        if not token or not parse_admin_telegram_ids(admin_id):
            return {
                "status": "error",
                "message": "Невозможно запустить: не все обязательные настройки Telegram заполнены (токен и ID админа).",
            }

        self.runtime_health.expect_bot("ShopBot", True)
        try:
            self.shop_bot = Bot(
                token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML)
            )

            if not bot_username:
                try:
                    bot_username = _fetch_bot_username_sync(token)
                    database.update_setting("telegram_bot_username", bot_username)
                    logger.info(
                        "Telegram bot username fetched from Bot API and saved to DB"
                    )
                except requests.Timeout as exc:
                    raise RuntimeError(
                        "Не удалось получить username бота: запрос к Bot API превысил лимит ожидания."
                    ) from exc

            self.shop_bot.session.middleware(
                self.runtime_health.api_middleware("ShopBot")
            )
            self.shop_dp = Dispatcher()
            self.shop_dp.update.middleware(SafeCallbackMiddleware())
            self.shop_dp.update.middleware(BanMiddleware())
            self.shop_dp.include_router(get_user_router())

            self.shop_is_running = True

            (
                yookassa_enabled,
                stars_enabled,
                cryptobot_enabled,
                stars_rub_per_star,
            ) = self._prepare_shop_bot_payment_settings()

            handlers.TELEGRAM_BOT_USERNAME = bot_username
            handlers.ADMIN_ID = admin_id

            logger.info(
                "Payment methods initialized: YooKassa=%s, Stars=%s, CryptoBot=%s",
                yookassa_enabled,
                stars_enabled,
                cryptobot_enabled,
            )
            if stars_enabled:
                logger.info("Telegram Stars rate: %s RUB per star", stars_rub_per_star)

            self.shop_task = asyncio.run_coroutine_threadsafe(
                self._start_polling(self.shop_bot, self.shop_dp, "ShopBot"), self._loop
            )
            self.runtime_health.track_bot("ShopBot", self.shop_task)
            logger.info("BotController: Start command sent to event loop.")
            return {
                "status": "success",
                "message": "Команда на запуск бота отправлена.",
            }

        except Exception as e:
            self.runtime_health.bot_start_failed("ShopBot")
            logger.error("Failed to start bot: %s", e, exc_info=True)
            self._reset_bot_state("ShopBot")
            return {"status": "error", "message": f"Ошибка при запуске: {e}"}

    @_serialize_lifecycle
    def start_support_bot(self):
        if self.support_is_running or (
            self.support_task is not None and not self.support_task.done()
        ):
            return {"status": "error", "message": "Бот-Саппорт уже запущен."}

        if not self._loop or not self._loop.is_running():
            return {
                "status": "error",
                "message": "Критическая ошибка: цикл событий не установлен.",
            }

        token = database.get_setting("support_bot_token")
        group_id = database.get_setting("support_group_id")

        if not token or not group_id:
            return {
                "status": "error",
                "message": "Токен для Бота-Саппорта и Айди группы не указаны.",
            }

        self.runtime_health.expect_bot("SupportBot", True)
        try:
            self.support_bot = Bot(
                token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML)
            )
            self.support_bot.session.middleware(
                self.runtime_health.api_middleware("SupportBot")
            )
            self.support_dp = Dispatcher()
            self.support_dp.update.middleware(SafeCallbackMiddleware())

            support_handlers.SUPPORT_GROUP_ID = int(group_id)
            support_handlers.user_bot = self.shop_bot

            support_router = get_support_router()
            self.support_dp.include_router(support_router)

            self.support_is_running = True
            self.support_task = asyncio.run_coroutine_threadsafe(
                self._start_polling(self.support_bot, self.support_dp, "SupportBot"),
                self._loop,
            )
            self.runtime_health.track_bot("SupportBot", self.support_task)
            return {
                "status": "success",
                "message": "Команда на запуск бота отправлена.",
            }
        except Exception as e:
            self.runtime_health.bot_start_failed("SupportBot")
            self._reset_bot_state("SupportBot")
            logger.error("Failed to start Support Bot: %s", e, exc_info=True)
            return {"status": "error", "message": f"Error starting Support Bot: {e}"}

    @_serialize_lifecycle
    def stop_shop_bot(self):
        if not self.shop_is_running:
            return {"status": "error", "message": "Бот не запущен."}

        if not self._loop or not self.shop_dp:
            return {
                "status": "error",
                "message": "Критическая ошибка: компоненты бота недоступны.",
            }

        self.runtime_health.expect_bot("ShopBot", False)
        self.shop_is_running = False

        logger.info("BotController: Sending graceful stop signal...")
        asyncio.run_coroutine_threadsafe(self.shop_dp.stop_polling(), self._loop)

        return {"status": "success", "message": "Команда на остановку бота отправлена."}

    @_serialize_lifecycle
    def stop_support_bot(self):
        if not self.support_is_running:
            return {"status": "error", "message": "Бот не запущен."}

        if not self._loop or not self.support_dp:
            return {
                "status": "error",
                "message": "Критическая ошибка: компоненты бота недоступны.",
            }

        self.runtime_health.expect_bot("SupportBot", False)
        self.support_is_running = False

        logger.info("BotController: Sending graceful stop signal...")
        asyncio.run_coroutine_threadsafe(self.support_dp.stop_polling(), self._loop)

        return {"status": "success", "message": "Команда на остановку бота отправлена."}

    def stop(self):
        shop_result = None
        support_result = None
        if self.shop_is_running:
            shop_result = self.stop_shop_bot()
        if self.support_is_running:
            support_result = self.stop_support_bot()
        return {
            "shop": shop_result,
            "support": support_result,
        }

    def get_status(self):
        is_running = bool(self.shop_is_running or self.support_is_running)
        return {
            "shop_bot_running": self.shop_is_running,
            "support_bot_running": self.support_is_running,
            "is_running": is_running,
        }
