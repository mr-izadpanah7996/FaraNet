import asyncio
import logging
import sys
import time
from pathlib import Path

# افزودن ریشه پروژه به sys.path برای اجرای بدون خطای ایمپورت از هر مسیر
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, ErrorEvent

import config
from config import BOT_TOKEN, ADMIN_IDS, DB_PATH
from database.db import init_db, close_db
from bot.middlewares.auth import AuthMiddleware
from bot.middlewares.force_join import ForceJoinMiddleware
from bot.handlers import main_router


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


async def on_shutdown(bot: Bot) -> None:
    """بستن ایمن نشست تلگرام و دیتابیس هنگام توقف ربات (فقط یک‌بار اجرا می‌شود)"""
    logger = logging.getLogger("bot.shutdown")
    logger.info("در حال توقف ایمن ربات و بستن منابع...")
    try:
        await close_db()
    except Exception as e:
        logger.debug(f"خطا هنگام بستن دیتابیس: {e}")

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

    dp = Dispatcher(storage=MemoryStorage())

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

    logger.info("در حال شروع دریافت آپدیت‌های تلگرام (Polling)...")
    await dp.start_polling(
        bot,
        allowed_updates=dp.resolve_used_update_types(),
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass

    