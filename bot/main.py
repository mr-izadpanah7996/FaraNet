import asyncio
import logging
import sys
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

# افزودن ریشه پروژه به sys.path برای اجرای بدون خطای ایمپورت از هر مسیر
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.state import State
from aiogram.fsm.storage.base import StateType, StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, ErrorEvent

import config
from config import (
    BOT_TOKEN,
    ADMIN_IDS,
    DB_PATH,
    ORDER_EXPIRY_DAYS,
    FSM_STATE_TTL_SECONDS,
)
from database.db import init_db
from database.repositories import expire_stale_orders
from bot.middlewares.auth import AuthMiddleware
from bot.middlewares.force_join import ForceJoinMiddleware
from bot.handlers import main_router

FSM_CLEANUP_INTERVAL_SECONDS = 3600  # بررسی و پاکسازی دوره‌ای رم هر ۱ ساعت


class TTLMemoryStorage(MemoryStorage):
    """
    نسخه بهینه‌شده MemoryStorage با انقضای خودکار وضعیت‌های رهاشده (۷ روز)
    و جلوگیری از ساخت رکورد خالی در رم برای کاربرانی که وارد FSM نشده‌اند.
    """

    def __init__(self, ttl_seconds: int = FSM_STATE_TTL_SECONDS) -> None:
        super().__init__()
        self._ttl_seconds: float = max(60.0, float(ttl_seconds))
        self._timestamps: dict[StorageKey, float] = {}

    def _is_expired(self, key: StorageKey, now: float) -> bool:
        ts = self._timestamps.get(key)
        if ts is None:
            return False
        return (now - ts) >= self._ttl_seconds

    def _drop_key(self, key: StorageKey) -> None:
        self.storage.pop(key, None)
        self._timestamps.pop(key, None)

    def _cleanup_if_empty(self, key: StorageKey) -> None:
        record = self.storage.get(key)
        if record is not None and record.state is None and not record.data:
            self._drop_key(key)

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        state_str = state.state if isinstance(state, State) else state
        if state_str is None:
            record = self.storage.get(key)
            if record is not None:
                record.state = None
                self._cleanup_if_empty(key)
            else:
                self._timestamps.pop(key, None)
            return

        self.storage[key].state = state_str
        self._timestamps[key] = time.monotonic()

    async def get_state(self, key: StorageKey) -> str | None:
        if key not in self.storage:
            return None
        if self._is_expired(key, time.monotonic()):
            self._drop_key(key)
            return None
        return self.storage[key].state

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        clean_data = dict(data)
        if not clean_data:
            record = self.storage.get(key)
            if record is not None:
                record.data = {}
                self._cleanup_if_empty(key)
            else:
                self._timestamps.pop(key, None)
            return

        self.storage[key].data = clean_data
        self._timestamps[key] = time.monotonic()

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        if key not in self.storage:
            return {}
        if self._is_expired(key, time.monotonic()):
            self._drop_key(key)
            return {}
        return self.storage[key].data.copy()

    def purge_expired(self) -> int:
        """حذف کامل کلیدهای منقضی‌شده و رکوردهای خالی از رم سرور"""
        now = time.monotonic()
        to_delete: list[StorageKey] = []
        for key, record in self.storage.items():
            if (record.state is None and not record.data) or self._is_expired(key, now):
                to_delete.append(key)

        for key in to_delete:
            self._drop_key(key)

        orphan_ts_keys = [k for k in self._timestamps if k not in self.storage]
        for key in orphan_ts_keys:
            self._timestamps.pop(key, None)

        return len(to_delete)

    async def close(self) -> None:
        self.storage.clear()
        self._timestamps.clear()
        await super().close()


async def _fsm_cleanup_loop(storage: TTLMemoryStorage) -> None:
    """پاکسازی دوره‌ای وضعیت‌های رهاشده در رم و سفارش‌های منقضی‌شده (هر ۱ ساعت)"""
    logger = logging.getLogger("bot.cleanup")
    while True:
        try:
            await asyncio.sleep(FSM_CLEANUP_INTERVAL_SECONDS)
            removed_keys = storage.purge_expired()
            expired_orders = await expire_stale_orders()
            if removed_keys > 0 or expired_orders > 0:
                logger.info(
                    f"پاکسازی دوره‌ای انجام شد | "
                    f"کلیدهای FSM حذف‌شده از رم: {removed_keys} | "
                    f"سفارش‌های رهاشده منقضی‌شده (> {ORDER_EXPIRY_DAYS} روز): {expired_orders}"
                )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"خطا در پاکسازی دوره‌ای FSM و سفارش‌ها: {e}", exc_info=True)


def setup_logging() -> None:
    """پیکربندی سیستم لاگینگ استاندارد برای ربات کاربران"""
    raw_level = getattr(config, "LOG_LEVEL", "INFO")
    log_level = getattr(logging, str(raw_level).upper(), logging.INFO)
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    # کاهش لاگ‌های اضافی کتابخانه‌های زیربنایی در حالت INFO
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("aiosqlite").setLevel(logging.WARNING)


async def on_startup(bot: Bot) -> None:
    """عملیات راه‌اندازی اولیه هنگام استارت ربات"""
    logger = logging.getLogger("bot.startup")
    await init_db()

    try:
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="شروع مجدد و نمایش منوی اصلی"),
            ]
        )
    except Exception as e:
        logger.warning(f"عدم امکان ثبت دستورات منوی تلگرام: {e}")

    me = await bot.get_me()
    logger.info(f"ربات با موفقیت متصل شد: @{me.username} (ID: {me.id})")
    logger.info(f"تعداد ادمین‌های ثبت‌شده: {len(ADMIN_IDS)}")
    logger.info(
        f"انقضای خودکار سفارش‌های رهاشده و حافظه FSM روی {ORDER_EXPIRY_DAYS} روز "
        f"({FSM_STATE_TTL_SECONDS} ثانیه) تنظیم شد."
    )


async def on_shutdown(bot: Bot) -> None:
    """بستن ایمن نشست تلگرام هنگام توقف ربات"""
    logger = logging.getLogger("bot.shutdown")
    logger.info("در حال توقف ایمن ربات و بستن منابع...")
    try:
        if not bot.session.closed:
            await bot.session.close()
    except Exception as e:
        logger.debug(f"خطا هنگام بستن نشست تلگرام: {e}")

    logger.info("ربات با موفقیت متوقف شد.")


async def global_error_handler(event: ErrorEvent) -> bool:
    """ثبت متمرکز خطاهای پیش‌بینی‌نشده در طول اجرای ربات"""
    logger = logging.getLogger("bot.errors")
    logger.exception(f"خطای پردازش آپدیت: {event.exception}")
    return True


async def main() -> None:
    """نقطه ورود اصلی و اجرای حلقه Polling ربات"""
    setup_logging()
    logger = logging.getLogger("bot.main")

    if not BOT_TOKEN or not str(BOT_TOKEN).strip():
        logger.critical("مقدار BOT_TOKEN در فایل تنظیمات یا .env خالی است! اجرای ربات متوقف شد.")
        sys.exit(1)

    bot = Bot(
        token=str(BOT_TOKEN).strip(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    storage = TTLMemoryStorage(ttl_seconds=FSM_STATE_TTL_SECONDS)
    dp = Dispatcher(storage=storage)

    # تزریق سراسری وابستگی‌ها در دیسپچر (قابل دسترس در تمام هندلرها و میدلورها)
    dp.workflow_data.update(
        {
            "admin_ids": ADMIN_IDS,
            "db_path": DB_PATH,
            "bot_start_time": time.time(),
        }
    )

    # ثبت میدلورها در بالاترین سطح دیسپچر (outer_middleware روی تمام آپدیت‌ها)
    # ۱. احراز هویت و تزریق is_admin و فیلتر چت خصوصی
    # ۲. قفل عضویت اجباری اسپانسر بالاتر از تمام روترها و هندلرها
    dp.update.outer_middleware(AuthMiddleware())
    dp.update.outer_middleware(ForceJoinMiddleware())

    # ثبت رویدادهای چرخه حیات و هندلر خطای سراسری
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    dp.errors.register(global_error_handler)

    # اتصال روتر مادر مرکزی (شامل تمام هندلرهای پروژه) به دیسپچر
    dp.include_router(main_router)

    cleanup_task = asyncio.create_task(_fsm_cleanup_loop(storage))
    try:
        logger.info("در حال شروع دریافت آپدیت‌های تلگرام (Polling)...")
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
            drop_pending_updates=False,
        )
    finally:
        cleanup_task.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup_task


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass

