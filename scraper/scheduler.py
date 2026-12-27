import logging
from datetime import timedelta
from typing import Optional
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from config import (
    CONFIG_EXPIRY_DAYS,
    ORDER_EXPIRY_DAYS,
    PING_INTERVAL_MINUTES,
    CLOUDFLARE_INTERVAL_HOURS,
    DNS_INTERVAL_HOURS,
    MAX_FAILED_PINGS,
)
from utils.time_helper import TEHRAN_TZ, now_tehran, now_tehran_str
from database.db import get_connection
from database.repositories import (
    ALLOWED_TABLES,
    get_all_items_for_recheck,
    cleanup_expired_data,
)
from scraper.parser import get_proxy_details, get_config_host_port
from scraper.health_checker import (
    ConfigCheckResult,
    batch_check_proxies,
    batch_check_configs_xray,
)
from scraper.cloudflare_fetcher import update_all_clean_ips
from scraper.dns_fetcher import update_all_dns_servers

logger = logging.getLogger(__name__)


async def batch_update_health_status(
    table: str,
    results: dict[int, ConfigCheckResult]
) -> tuple[int, int, int]:
    """
    به‌روزرسانی دسته‌ای و اتمیک وضعیت سلامت تمام آیتم‌ها در یک تراکنش واحد
    همراه با حذف قطعی پس از ۳ تست ناموفق متوالی.
    خروجی: (تعداد سالم، تعداد ناموفق موقت، تعداد حذف‌شده)
    """
    if table not in ALLOWED_TABLES:
        raise ValueError(f"نام جدول نامعتبر است: {table}")
    if not results:
        return 0, 0, 0

    max_fails = max(1, int(MAX_FAILED_PINGS))
    conn = await get_connection()
    now = now_tehran_str()
    try:
        await conn.execute("BEGIN IMMEDIATE;")
        cur = await conn.execute(f"SELECT id, failed_checks FROM {table}")
        existing_fails = {row["id"]: row["failed_checks"] for row in await cur.fetchall()}

        healthy_proxies: list[tuple[int, str, int]] = []
        healthy_configs: list[tuple[int, Optional[str], Optional[str], str, int]] = []
        degraded_updates: list[tuple[int, str, int]] = []
        delete_ids: list[tuple[int,]] = []

        for item_id, info in results.items():
            if item_id not in existing_fails:
                continue
            ping_ms = info["ping_ms"]
            if ping_ms is not None:
                if table == "configs":
                    s_ip = info["server_ip"]
                    c_code = info["country_code"]
                    clean_ip = s_ip.strip() if (s_ip and s_ip.strip()) else None
                    clean_cc = c_code.strip().upper() if (c_code and c_code.strip()) else None
                    healthy_configs.append((ping_ms, clean_ip, clean_cc, now, item_id))
                else:
                    healthy_proxies.append((ping_ms, now, item_id))
            else:
                new_fails = (existing_fails[item_id] or 0) + 1
                if new_fails >= max_fails:
                    delete_ids.append((item_id,))
                else:
                    degraded_updates.append((new_fails, now, item_id))

        if healthy_proxies:
            await conn.executemany(
                "UPDATE proxies SET ping_ms = ?, is_active = 1, failed_checks = 0, last_checked_at = ? WHERE id = ?",
                healthy_proxies
            )
        if healthy_configs:
            await conn.executemany(
                """
                UPDATE configs
                SET ping_ms = ?,
                    server_ip = COALESCE(?, server_ip),
                    country_code = COALESCE(?, country_code),
                    is_active = 1,
                    failed_checks = 0,
                    last_checked_at = ?
                WHERE id = ?
                """,
                healthy_configs
            )
        if degraded_updates:
            await conn.executemany(
                f"UPDATE {table} SET is_active = 0, failed_checks = ?, last_checked_at = ? WHERE id = ?",
                degraded_updates
            )
        if delete_ids:
            await conn.executemany(
                f"DELETE FROM {table} WHERE id = ?",
                delete_ids
            )

        await conn.commit()
        healthy_count = len(healthy_configs) if table == "configs" else len(healthy_proxies)
        return healthy_count, len(degraded_updates), len(delete_ids)
    except Exception:
        try:
            await conn.rollback()
        except Exception:
            pass
        raise
    finally:
        await conn.close()


async def _recheck_table_items(table_name: str, label_fa: str) -> None:
    """تست سلامت دوره‌ای ۴۵ دقیقه‌ای برای یک جدول (پروکسی‌ها یا کانفیگ‌ها) به صورت ایزوله"""
    try:
        items = await get_all_items_for_recheck(table_name)
        if not items:
            return

        results: dict[int, ConfigCheckResult] = {}

        if table_name == "configs":
            xray_targets: list[tuple[int, str, str, str, int]] = []
            for item in items:
                hp = get_config_host_port(item["uri"], item["protocol"])
                if hp:
                    xray_targets.append(
                        (item["id"], item["uri"], item["protocol"], hp[0], hp[1])
                    )
                else:
                    results[item["id"]] = {
                        "ping_ms": None,
                        "server_ip": None,
                        "country_code": None,
                    }

            if xray_targets:
                check_map = await batch_check_configs_xray(
                    targets=xray_targets,
                    resolve_geo=True,
                )
                results.update(check_map)
        else:
            proxy_targets: list[tuple[int, str, int, str]] = []
            for item in items:
                details = get_proxy_details(item["url"])
                if details:
                    proxy_targets.append((item["id"], details[0], details[1], details[2]))
                else:
                    results[item["id"]] = {
                        "ping_ms": None,
                        "server_ip": None,
                        "country_code": None,
                    }

            if proxy_targets:
                ping_map = await batch_check_proxies(proxy_targets)
                for item_id, ping in ping_map.items():
                    results[item_id] = {
                        "ping_ms": ping,
                        "server_ip": None,
                        "country_code": None,
                    }

        healthy_cnt, degraded_cnt, deleted_cnt = await batch_update_health_status(
            table_name, results
        )
        logger.info(
            f"تست سلامت ۴۵ دقیقه‌ای {len(items)} {label_fa} انجام شد | "
            f"سالم: {healthy_cnt} | ناموفق موقت: {degraded_cnt} | حذف‌شده: {deleted_cnt}"
        )
    except Exception as e:
        logger.error(f"خطا در چرخه تست سلامت {label_fa}: {e}", exc_info=True)


async def cleanup_expired_records() -> None:
    """حذف خودکار کانفیگ‌های قدیمی‌تر از ۵ روز و منقضی‌سازی سفارش‌های رهاشده بیش از ۷ روز به وقت تهران"""
    try:
        stats = await cleanup_expired_data()
        configs_deleted = max(0, int(stats.get("configs_deleted") or 0))
        orders_expired = max(0, int(stats.get("orders_expired") or 0))
        if configs_deleted > 0 or orders_expired > 0:
            logger.info(
                f"پاکسازی انقضا انجام شد | "
                f"کانفیگ حذف‌شده (> {CONFIG_EXPIRY_DAYS} روز): {configs_deleted} | "
                f"سفارش رهاشده منقضی‌شده (> {ORDER_EXPIRY_DAYS} روز): {orders_expired}"
            )
    except Exception as e:
        logger.error(f"خطا در پاکسازی رکوردهای منقضی‌شده: {e}", exc_info=True)


async def recheck_all_proxies_and_configs() -> None:
    """پاکسازی موارد منقضی‌شده و سپس تست سلامت دوره‌ای هر ۴۵ دقیقه یک‌بار"""
    await cleanup_expired_records()
    logger.info("شروع چرخه تست سلامت ۴۵ دقیقه‌ای پروکسی‌ها و کانفیگ‌ها...")
    await _recheck_table_items("proxies", "پروکسی")
    await _recheck_table_items("configs", "کانفیگ")


async def refresh_cloudflare_ips() -> None:
    """دریافت و به‌روزرسانی دوره‌ای آی‌پی‌های تمیز کلودفلر برای اپراتورهای ایران"""
    try:
        logger.info("شروع به‌روزرسانی آی‌پی‌های تمیز کلودفلر از منابع گیت‌هاب...")
        summary = await update_all_clean_ips()
        logger.info(f"نتیجه آپدیت کلودفلر: {summary}")
    except Exception as e:
        logger.error(f"خطا در به‌روزرسانی آی‌پی‌های کلودفلر: {e}", exc_info=True)


async def refresh_dns_servers() -> None:
    """دریافت و به‌روزرسانی دوره‌ای سرورهای DNS از منابع گیت‌هاب"""
    try:
        logger.info("شروع به‌روزرسانی سرورهای DNS از منابع گیت‌هاب...")
        summary = await update_all_dns_servers()
        logger.info(f"نتیجه آپدیت DNSها: {summary}")
    except Exception as e:
        logger.error(f"خطا در به‌روزرسانی سرورهای DNS: {e}", exc_info=True)


def setup_scheduler() -> AsyncIOScheduler:
    """پیکربندی و راه‌اندازی زمان‌بند به وقت تهران با جلوگیری از تداخل منابع"""
    ping_interval = max(1, int(PING_INTERVAL_MINUTES))
    cf_interval = max(1, int(CLOUDFLARE_INTERVAL_HOURS))
    dns_interval = max(1, int(DNS_INTERVAL_HOURS))

    scheduler = AsyncIOScheduler(
        timezone=TEHRAN_TZ,
        job_defaults={
            "coalesce": True,
            "max_instances": 1,
            "misfire_grace_time": 300,
        },
    )

    # ۱. تست سلامت پروکسی‌ها (MTProto/Telethon) و کانفیگ‌ها (Xray-core) هر ۴۵ دقیقه
    scheduler.add_job(
        recheck_all_proxies_and_configs,
        trigger=IntervalTrigger(minutes=ping_interval, timezone=TEHRAN_TZ),
        id="recheck_health_job",
        name="تست سلامت ۴۵ دقیقه‌ای پروکسی‌ها و کانفیگ‌ها",
        replace_existing=True,
    )

    # ۲. به‌روزرسانی آی‌پی کلودفلر هر ۲ ساعت (با ۵ دقیقه اختلاف فاز)
    first_cf_run = now_tehran() + timedelta(minutes=5)
    scheduler.add_job(
        refresh_cloudflare_ips,
        trigger=IntervalTrigger(
            hours=cf_interval,
            start_date=first_cf_run,
            timezone=TEHRAN_TZ,
        ),
        id="refresh_cloudflare_job",
        name="به‌روزرسانی ۲ ساعته آی‌پی کلودفلر",
        replace_existing=True,
    )

    # ۳. به‌روزرسانی سرورهای DNS هر ۶ ساعت (با ۱۰ دقیقه اختلاف فاز)
    first_dns_run = now_tehran() + timedelta(minutes=10)
    scheduler.add_job(
        refresh_dns_servers,
        trigger=IntervalTrigger(
            hours=dns_interval,
            start_date=first_dns_run,
            timezone=TEHRAN_TZ,
        ),
        id="refresh_dns_job",
        name="به‌روزرسانی ۶ ساعته سرورهای DNS",
        replace_existing=True,
    )

    # ۴. بررسی انقضای ۵ روزه کانفیگ‌ها و ۷ روزه سفارش‌های رهاشده هر ۱ ساعت
    first_cleanup_run = now_tehran() + timedelta(minutes=2)
    scheduler.add_job(
        cleanup_expired_records,
        trigger=IntervalTrigger(
            hours=1,
            start_date=first_cleanup_run,
            timezone=TEHRAN_TZ,
        ),
        id="cleanup_expired_job",
        name="پاکسازی کانفیگ‌ها و سفارش‌های منقضی‌شده",
        replace_existing=True,
    )

    return scheduler

