import asyncio
import logging
import signal
import sys
from pathlib import Path

# افزودن مسیر ریشه پروژه به sys.path برای اجرای مستقل فایل از هر مسیر
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from database.db import init_db
from scraper.listener import create_telethon_client, register_handlers
from scraper.scheduler import (
    setup_scheduler,
    refresh_cloudflare_ips,
    cleanup_expired_records,
)

# تنظیم فرمت استاندارد لاگ‌ها و کنترل نویز کتابخانه‌های جانبی
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logging.getLogger("telethon").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)

logger = logging.getLogger("FaraNet.Scraper")

# نگهداری مرجع تسک‌های پس‌زمینه برای جلوگیری از حذف توسط Garbage Collector
_background_tasks: set[asyncio.Task] = set()


def _spawn_background_task(coro) -> asyncio.Task:
    """ایجاد و نگهداری ایمن تسک پس‌زمینه تا پایان اجرا"""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


async def main() -> None:
    logger.info("در حال راه‌اندازی سرویس اسکرپر فرا نت (FaraNet Scraper)...")

    # ۱. اطمینان از آماده بودن دیتابیس و حالت WAL
    await init_db()
    logger.info("دیتابیس با موفقیت بررسی و آماده شد.")

    # ۲. راه‌اندازی زمان‌بند (پینگ ۲ ساعته، کلودفلر ۲ ساعته، پاکسازی ۱۴ روزه)
    scheduler = setup_scheduler()
    scheduler.start()
    logger.info("زمان‌بند وظایف دوره‌ای (APScheduler) به وقت تهران فعال شد.")

    # ۳. اجرای اولیه پاکسازی و دریافت آی‌پی کلودفلر در پس‌زمینه هنگام استارت
    _spawn_background_task(cleanup_expired_records())
    _spawn_background_task(refresh_cloudflare_ips())

    # ۴. اتصال به اکانت تلگرام با Telethon بدون گیر کردن روی درخواست شماره تلفن
    client = create_telethon_client()
    register_handlers(client)

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _handle_stop_signal() -> None:
        logger.info("سیگنال توقف سرویس دریافت شد...")
        stop_event.set()

    # ثبت سیگنال‌های توقف برای لینوکس (systemd)
    if sys.platform != "win32":
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, _handle_stop_signal)

    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError(
                "خطای احراز هویت Telethon: مقدار STRING_SESSION منقضی یا نامعتبر است!"
            )

        me = await client.get_me()
        logger.info(f"کلاینت Telethon متصل شد | اکانت: {me.first_name} (ID: {me.id})")
        logger.info("اسکرپر در حال رصد لحظه‌ای کانال‌های منبع است...")

        # اجرا تا زمان قطع ارتباط یا دریافت سیگنال توقف
        disconnect_task = asyncio.create_task(client.run_until_disconnected())
        stop_wait_task = asyncio.create_task(stop_event.wait())

        done, pending = await asyncio.wait(
            [disconnect_task, stop_wait_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()

    except asyncio.CancelledError:
        logger.info("درخواست لغو سرویس دریافت شد.")
    finally:
        logger.info("در حال بستن ایمن تسک‌ها، زمان‌بند و اتصال تلگرام...")
        for bg_task in list(_background_tasks):
            bg_task.cancel()
        if _background_tasks:
            await asyncio.gather(*_background_tasks, return_exceptions=True)

        if scheduler.running:
            scheduler.shutdown(wait=False)
        if client.is_connected():
            await client.disconnect()
        logger.info("سرویس اسکرپر با موفقیت و به صورت ایمن متوقف شد.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("خروج دستی توسط کاربر (KeyboardInterrupt).")

        