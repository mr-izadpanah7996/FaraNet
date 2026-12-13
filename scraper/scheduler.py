import logging
from datetime import timedelta
from typing import Optional
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from config import PING_INTERVAL_HOURS, MAX_FAILED_PINGS
from utils.time_helper import TEHRAN_TZ, now_tehran, now_tehran_str
from database.db import get_connection
from database.repositories import (
    ALLOWED_TABLES,
    get_all_items_for_recheck,
    cleanup_expired_data,
)
from scraper.parser import get_proxy_host_port, get_config_host_port
from scraper.health_checker import ConfigCheckResult, batch_tcp_ping, batch_check_configs
from scraper.cloudflare_fetcher import update_all_clean_ips

logger = logging.getLogger(__name__)


async def batch_update_health_status(
    table: str,
    results: dict[int, ConfigCheckResult]
) -> None:
    """
    به‌روزرسانی دسته‌ای و فوق‌سریع وضعیت سلامت تمام آیتم‌ها در یک تراکنش واحد
    همراه با تکمیل خودکار server_ip و country_code برای کانفیگ‌ها.
    """
    if table not in ALLOWED_TABLES:
        raise ValueError(f"نام جدول نامعتبر است: {table}")
    if not results:
        return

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
                new_fails = existing_fails[item_id] + 1
                if new_fails >= MAX_FAILED_PINGS:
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
    except Exception:
        await conn.rollback()
        raise
    finally:
        await conn.close()


async def _recheck_table_items(table_name: str, label_fa: str) -> None:
    """پینگ‌گیری و آپدیت یکپارچه برای یک جدول (پروکسی‌ها یا کانفیگ‌ها) به صورت ایزوله"""
    try:
        items = await get_all_items_for_recheck(table_name)
        if not items:
            return

        targets: list[tuple[int, str, int]] = []
        results: dict[int, ConfigCheckResult] = {}

        for item in items:
            hp = (
                get_proxy_host_port(item["url"])
                if table_name == "proxies"
                else get_config_host_port(item["uri"], item["protocol"])
            )
            if hp:
                targets.append((item["id"], hp[0], hp[1]))
            else:
                results[item["id"]] = {"ping_ms": None, "server_ip": None, "country_code": None}

        if targets:
            if table_name == "configs":
                check_map = await batch_check_configs(
                    targets=targets,
                    calibrate_for_iran=True,
                    resolve_geo=True,
                )
                results.update(check_map)
            else:
                ping_map = await batch_tcp_ping(targets)
                for item_id, ping in ping_map.items():
                    results[item_id] = {"ping_ms": ping, "server_ip": None, "country_code": None}

        await batch_update_health_status(table_name, results)
        logger.info(f"پینگ‌گیری ۲ ساعته {len(items)} {label_fa} با موفقیت انجام شد.")
    except Exception as e:
        logger.error(f"خطا در چرخه پینگ‌گیری {label_fa}: {e}", exc_info=True)


async def recheck_all_proxies_and_configs() -> None:
    """تست پینگ دوره‌ای هر ۲ ساعت یک‌بار"""
    logger.info("شروع چرخه پینگ‌گیری ۲ ساعته پروکسی‌ها و کانفیگ‌ها...")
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


async def cleanup_expired_records() -> None:
    """حذف خودکار تمام داده‌های قدیمی‌تر از ۱۴ روز به وقت تهران"""
    try:
        deleted_stats = await cleanup_expired_data()
        total_removed = sum(deleted_stats.values())
        if total_removed > 0:
            logger.info(f"پاکسازی انقضای ۱۴ روزه انجام شد: {deleted_stats}")
    except Exception as e:
        logger.error(f"خطا در پاکسازی داده‌های منقضی‌شده: {e}", exc_info=True)


def setup_scheduler() -> AsyncIOScheduler:
    """پیکربندی و راه‌اندازی زمان‌بند به وقت تهران با جلوگیری از تداخل منابع"""
    scheduler = AsyncIOScheduler(
        timezone=TEHRAN_TZ,
        job_defaults={
            "coalesce": True,
            "max_instances": 1,
            "misfire_grace_time": 300,
        },
    )

    scheduler.add_job(
        recheck_all_proxies_and_configs,
        trigger=IntervalTrigger(hours=PING_INTERVAL_HOURS, timezone=TEHRAN_TZ),
        id="recheck_health_job",
        name="پینگ‌گیری ۲ ساعته پروکسی‌ها و کانفیگ‌ها",
        replace_existing=True,
    )

    first_cf_run = now_tehran() + timedelta(minutes=5)
    scheduler.add_job(
        refresh_cloudflare_ips,
        trigger=IntervalTrigger(
            hours=PING_INTERVAL_HOURS,
            start_date=first_cf_run,
            timezone=TEHRAN_TZ,
        ),
        id="refresh_cloudflare_job",
        name="به‌روزرسانی ۲ ساعته آی‌پی کلودفلر",
        replace_existing=True,
    )

    scheduler.add_job(
        cleanup_expired_records,
        trigger=IntervalTrigger(hours=1, timezone=TEHRAN_TZ),
        id="cleanup_expired_job",
        name="پاکسازی داده‌های منقضی‌شده ۱۴ روزه",
        replace_existing=True,
    )

    return scheduler

