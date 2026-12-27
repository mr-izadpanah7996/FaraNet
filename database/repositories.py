import re
from datetime import datetime, timedelta
from typing import Optional
import aiosqlite

from database.db import get_connection
from utils.time_helper import (
    now_tehran_str,
    config_expiry_threshold_str,
)
from config import (
    REFERRAL_TARGET,
    MAX_FAILED_PINGS,
    ORDER_EXPIRY_DAYS,
    SERVICE_NAME_MAX_LEN,
)

ALLOWED_TABLES = {"proxies", "configs"}
ALLOWED_DNS_CATEGORIES = {"anti_sanction", "gaming", "general"}
ALLOWED_DURATIONS = {1, 2, 3}
ALLOWED_RECEIPT_TYPES = {"photo", "document", "text"}
PAYMENT_CARDS_SETTING_KEY = "payment_cards_text"

# هماهنگ با قید دیتابیس: فقط حروف و اعداد انگلیسی، حداکثر ۱۰ کاراکتر (امن برای match/search/fullmatch)
_SAFE_SERVICE_NAME_MAX_LEN = min(10, max(1, int(SERVICE_NAME_MAX_LEN)))
SERVICE_NAME_REGEX = re.compile(rf"^[A-Za-z0-9]{{1,{_SAFE_SERVICE_NAME_MAX_LEN}}}\Z")

_ORDER_SELECT_SQL = """
    SELECT
        o.*,
        u.full_name AS user_full_name,
        u.username AS user_username
    FROM orders o
    LEFT JOIN users u ON u.user_id = o.user_id
"""


def _calculate_order_expiry_str(base_time_str: str, days: int = ORDER_EXPIRY_DAYS) -> str:
    """محاسبه تاریخ انقضای سفارش دقیقاً مطابق فرمت خروجی now_tehran_str()"""
    safe_days = max(1, int(days))
    has_fraction = "." in base_time_str
    is_utc_z = base_time_str.endswith("Z")
    normalized = base_time_str[:-1] + "+00:00" if is_utc_z else base_time_str
    dt = datetime.fromisoformat(normalized) + timedelta(days=safe_days)
    if is_utc_z:
        fmt = "%Y-%m-%dT%H:%M:%S.%fZ" if has_fraction else "%Y-%m-%dT%H:%M:%SZ"
        return dt.strftime(fmt)
    sep = "T" if "T" in base_time_str else " "
    timespec = "microseconds" if has_fraction else "seconds"
    return dt.isoformat(sep=sep, timespec=timespec)


def _validate_duration_months(duration_months: int) -> int:
    if (
        isinstance(duration_months, bool)
        or not isinstance(duration_months, int)
        or duration_months not in ALLOWED_DURATIONS
    ):
        raise ValueError(f"مدت‌زمان پلن نامعتبر است: {duration_months}")
    return duration_months


def _validate_price_toman(price_toman: int) -> int:
    if (
        isinstance(price_toman, bool)
        or not isinstance(price_toman, int)
        or price_toman < 0
    ):
        raise ValueError("قیمت پلن باید یک عدد صحیح غیرمنفی باشد.")
    return price_toman


def _normalize_plan_name(name: str) -> str:
    clean = " ".join((name or "").split())
    if not clean:
        raise ValueError("نام پلن نمی‌تواند خالی باشد.")
    return clean


# ==================== ۱. بخش کاربران و زیرمجموعه‌گیری ====================

async def register_user_if_new(
    user_id: int,
    full_name: str,
    username: Optional[str],
    referred_by: Optional[int] = None
) -> bool:
    """
    ثبت کاربر فقط اگر برای اولین بار ربات را استارت کرده باشد (قانون ضدتقلب).
    """
    conn = await get_connection()
    try:
        await conn.execute("BEGIN IMMEDIATE;")
        cursor = await conn.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
        if await cursor.fetchone():
            await conn.execute(
                "UPDATE users SET full_name = ?, username = ? WHERE user_id = ?",
                (full_name, username, user_id)
            )
            await conn.commit()
            return False

        # جلوگیری از زیرمجموعه شدن کاربر برای خودش و بررسی وجود معرف
        valid_ref = referred_by if (referred_by and referred_by != user_id) else None
        if valid_ref is not None:
            ref_cur = await conn.execute("SELECT user_id FROM users WHERE user_id = ?", (valid_ref,))
            if not await ref_cur.fetchone():
                valid_ref = None

        await conn.execute(
            """
            INSERT INTO users (user_id, full_name, username, referred_by, joined_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, full_name, username, valid_ref, now_tehran_str())
        )
        await conn.commit()
        return True
    except Exception:
        try:
            await conn.rollback()
        except Exception:
            pass
        raise
    finally:
        await conn.close()


async def get_user(user_id: int) -> Optional[dict]:
    conn = await get_connection()
    try:
        cur = await conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        return dict(row) if row else None
    finally:
        await conn.close()


async def confirm_referral_and_check_reward(user_id: int) -> Optional[dict]:
    """
    تراکنش اتمیک (BEGIN IMMEDIATE) برای ثبت امتیاز دعوت و تحویل یکتای کانفیگ اضطراری
    بدون امکان تداخل یا تحویل تکراری به دو کاربر هم‌زمان.
    """
    conn = await get_connection()
    try:
        await conn.execute("BEGIN IMMEDIATE;")
        cur = await conn.execute(
            "SELECT referred_by, is_verified_referral FROM users WHERE user_id = ?",
            (user_id,)
        )
        user = await cur.fetchone()
        if not user or not user["referred_by"] or user["is_verified_referral"] == 1:
            await conn.commit()
            return None

        referrer_id = user["referred_by"]
        now = now_tehran_str()

        # تایید نهایی زیرمجموعه تا دیگر امتیاز مجدد ندهد
        await conn.execute(
            "UPDATE users SET is_verified_referral = 1, verified_at = ? WHERE user_id = ?",
            (now, user_id)
        )

        # افزایش دعوت‌های معرف
        await conn.execute(
            """
            UPDATE users
            SET valid_invites_count = valid_invites_count + 1,
                total_invites_count = total_invites_count + 1
            WHERE user_id = ?
            """,
            (referrer_id,)
        )

        ref_cur = await conn.execute(
            "SELECT valid_invites_count, pending_rewards FROM users WHERE user_id = ?",
            (referrer_id,)
        )
        referrer = await ref_cur.fetchone()
        if not referrer:
            await conn.commit()
            return None

        result = {
            "referrer_id": referrer_id,
            "new_invites": referrer["valid_invites_count"],
            "reward_granted": False,
            "config_text": None,
            "out_of_stock": False,
        }

        # بررسی حدنصاب ۳ دعوت موفق
        if referrer["valid_invites_count"] >= REFERRAL_TARGET:
            await conn.execute(
                "UPDATE users SET valid_invites_count = valid_invites_count - ? WHERE user_id = ?",
                (REFERRAL_TARGET, referrer_id)
            )
            cfg_cur = await conn.execute(
                "SELECT id, config_text FROM emergency_configs WHERE is_used = 0 ORDER BY id ASC LIMIT 1"
            )
            cfg = await cfg_cur.fetchone()

            if cfg:
                await conn.execute(
                    "UPDATE emergency_configs SET is_used = 1, used_by = ?, used_at = ? WHERE id = ?",
                    (referrer_id, now, cfg["id"])
                )
                result["reward_granted"] = True
                result["config_text"] = cfg["config_text"]
            else:
                await conn.execute(
                    "UPDATE users SET pending_rewards = pending_rewards + 1 WHERE user_id = ?",
                    (referrer_id,)
                )
                result["out_of_stock"] = True

        await conn.commit()
        return result
    except Exception:
        try:
            await conn.rollback()
        except Exception:
            pass
        raise
    finally:
        await conn.close()


async def claim_pending_rewards_for_users() -> list[tuple[int, str]]:
    """
    تحویل خودکار و اتمیک سهمیه‌های محفوظ کاربران پس از شارژ مخزن توسط ادمین.
    """
    conn = await get_connection()
    delivered: list[tuple[int, str]] = []
    try:
        await conn.execute("BEGIN IMMEDIATE;")
        cur = await conn.execute(
            "SELECT user_id, pending_rewards FROM users WHERE pending_rewards > 0 ORDER BY joined_at ASC"
        )
        waiting_users = await cur.fetchall()
        now = now_tehran_str()

        for u in waiting_users:
            uid = u["user_id"]
            needed = u["pending_rewards"]
            for _ in range(needed):
                cfg_cur = await conn.execute(
                    "SELECT id, config_text FROM emergency_configs WHERE is_used = 0 ORDER BY id ASC LIMIT 1"
                )
                cfg = await cfg_cur.fetchone()
                if not cfg:
                    break

                await conn.execute(
                    "UPDATE emergency_configs SET is_used = 1, used_by = ?, used_at = ? WHERE id = ?",
                    (uid, now, cfg["id"])
                )
                await conn.execute(
                    "UPDATE users SET pending_rewards = pending_rewards - 1 WHERE user_id = ?",
                    (uid,)
                )
                delivered.append((uid, cfg["config_text"]))

        await conn.commit()
        return delivered
    except Exception:
        try:
            await conn.rollback()
        except Exception:
            pass
        raise
    finally:
        await conn.close()


# ==================== ۲. بخش کانال‌های منبع و اسپانسر ====================

async def add_source_channel(identifier: str, channel_type: str) -> bool:
    conn = await get_connection()
    try:
        cur = await conn.execute(
            "INSERT OR IGNORE INTO source_channels (channel_identifier, channel_type, added_at) VALUES (?, ?, ?)",
            (identifier.strip(), channel_type, now_tehran_str())
        )
        await conn.commit()
        return cur.rowcount > 0
    finally:
        await conn.close()


async def remove_source_channel(channel_id: int) -> bool:
    conn = await get_connection()
    try:
        cur = await conn.execute("DELETE FROM source_channels WHERE id = ?", (channel_id,))
        await conn.commit()
        return cur.rowcount > 0
    finally:
        await conn.close()


async def get_source_channels(channel_type: Optional[str] = None) -> list[dict]:
    conn = await get_connection()
    try:
        if channel_type:
            cur = await conn.execute(
                "SELECT * FROM source_channels WHERE channel_type = ? ORDER BY id DESC",
                (channel_type,)
            )
        else:
            cur = await conn.execute("SELECT * FROM source_channels ORDER BY id DESC")
        return [dict(r) for r in await cur.fetchall()]
    finally:
        await conn.close()


async def add_sponsor_channel(chat_id: str, invite_link: str, title: str) -> None:
    conn = await get_connection()
    try:
        await conn.execute(
            """
            INSERT INTO sponsor_channels (chat_id, invite_link, title)
            VALUES (?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                invite_link = excluded.invite_link,
                title = excluded.title
            """,
            (chat_id.strip(), invite_link.strip(), title.strip())
        )
        await conn.commit()
    finally:
        await conn.close()


async def remove_sponsor_channel(sponsor_id: int) -> bool:
    conn = await get_connection()
    try:
        cur = await conn.execute("DELETE FROM sponsor_channels WHERE id = ?", (sponsor_id,))
        await conn.commit()
        return cur.rowcount > 0
    finally:
        await conn.close()


async def get_sponsor_channels() -> list[dict]:
    conn = await get_connection()
    try:
        cur = await conn.execute("SELECT * FROM sponsor_channels ORDER BY id ASC")
        return [dict(r) for r in await cur.fetchall()]
    finally:
        await conn.close()


# ==================== ۳. بخش پروکسی‌ها و کانفیگ‌ها ====================

async def upsert_proxy(url: str, ping_ms: int) -> None:
    conn = await get_connection()
    now = now_tehran_str()
    try:
        await conn.execute(
            """
            INSERT INTO proxies (url, ping_ms, is_active, failed_checks, created_at, last_checked_at)
            VALUES (?, ?, 1, 0, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                ping_ms = excluded.ping_ms,
                is_active = 1,
                failed_checks = 0,
                last_checked_at = excluded.last_checked_at
            """,
            (url.strip(), ping_ms, now, now)
        )
        await conn.commit()
    finally:
        await conn.close()


async def get_active_proxies(offset: int = 0, limit: int = 20) -> tuple[list[dict], int]:
    """دریافت پروکسی‌های فعال مرتب‌شده بر اساس بهترین زمان پاسخ‌دهی"""
    conn = await get_connection()
    try:
        count_cur = await conn.execute("SELECT COUNT(*) as cnt FROM proxies WHERE is_active = 1")
        total = (await count_cur.fetchone())["cnt"]

        cur = await conn.execute(
            "SELECT * FROM proxies WHERE is_active = 1 ORDER BY ping_ms ASC, id DESC LIMIT ? OFFSET ?",
            (limit, offset)
        )
        return [dict(r) for r in await cur.fetchall()], total
    finally:
        await conn.close()


async def get_latest_proxy_check_time() -> Optional[str]:
    """دریافت زمان آخرین تست سلامت ثبت‌شده برای پروکسی‌های فعال"""
    conn = await get_connection()
    try:
        cur = await conn.execute(
            "SELECT MAX(last_checked_at) as latest FROM proxies WHERE is_active = 1"
        )
        row = await cur.fetchone()
        return row["latest"] if (row and row["latest"]) else None
    finally:
        await conn.close()


async def upsert_config(
    uri: str,
    protocol: str,
    ping_ms: int,
    server_ip: Optional[str] = None,
    country_code: Optional[str] = None,
) -> None:
    """ذخیره یا به‌روزرسانی کانفیگ به همراه IP سرور و کد کشور"""
    conn = await get_connection()
    now = now_tehran_str()
    clean_ip = server_ip.strip() if (server_ip and server_ip.strip()) else None
    clean_cc = country_code.strip().upper() if (country_code and country_code.strip()) else None

    try:
        await conn.execute(
            """
            INSERT INTO configs (
                uri, protocol, server_ip, country_code,
                ping_ms, is_active, failed_checks, created_at, last_checked_at
            )
            VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?)
            ON CONFLICT(uri) DO UPDATE SET
                server_ip = COALESCE(excluded.server_ip, configs.server_ip),
                country_code = COALESCE(excluded.country_code, configs.country_code),
                ping_ms = excluded.ping_ms,
                is_active = 1,
                failed_checks = 0,
                last_checked_at = excluded.last_checked_at
            """,
            (uri.strip(), protocol.lower().strip(), clean_ip, clean_cc, ping_ms, now, now)
        )
        await conn.commit()
    finally:
        await conn.close()


async def get_active_configs(offset: int = 0, limit: int = 4) -> tuple[list[dict], int]:
    """دریافت کانفیگ‌های فعال و منقضی‌نشده (زیر ۵ روز) مرتب‌شده از پایین‌ترین به بالاترین پینگ"""
    config_cutoff = config_expiry_threshold_str()
    conn = await get_connection()
    try:
        count_cur = await conn.execute(
            "SELECT COUNT(*) as cnt FROM configs WHERE is_active = 1 AND created_at >= ?",
            (config_cutoff,)
        )
        total = (await count_cur.fetchone())["cnt"]

        cur = await conn.execute(
            """
            SELECT * FROM configs
            WHERE is_active = 1 AND created_at >= ?
            ORDER BY ping_ms ASC, id DESC
            LIMIT ? OFFSET ?
            """,
            (config_cutoff, limit, offset)
        )
        return [dict(r) for r in await cur.fetchall()], total
    finally:
        await conn.close()


async def get_latest_config_check_time() -> Optional[str]:
    """دریافت زمان آخرین تست سلامت ثبت‌شده برای کانفیگ‌های فعال"""
    conn = await get_connection()
    try:
        cur = await conn.execute(
            "SELECT MAX(last_checked_at) as latest FROM configs WHERE is_active = 1"
        )
        row = await cur.fetchone()
        return row["latest"] if (row and row["latest"]) else None
    finally:
        await conn.close()


async def get_all_items_for_recheck(table: str) -> list[dict]:
    """واکشی تمام رکوردهای جدول برای تست سلامت دوره‌ای ۴۵ دقیقه‌ای"""
    if table not in ALLOWED_TABLES:
        raise ValueError(f"نام جدول نامعتبر است: {table}")

    conn = await get_connection()
    try:
        cur = await conn.execute(f"SELECT * FROM {table}")
        return [dict(r) for r in await cur.fetchall()]
    finally:
        await conn.close()


async def update_health_status(table: str, item_id: int, ping_ms: Optional[int]) -> None:
    """
    به‌روزرسانی اتمیک وضعیت سلامت پس از تست ۴۵ دقیقه‌ای:
    - در صورت پاسخ: فعال‌سازی و ریست شدن شمارنده خطا
    - در صورت قطع بودن: غیرفعال‌سازی موقت و حذف قطعی پس از ۳ خطای متوالی
    """
    if table not in ALLOWED_TABLES:
        raise ValueError(f"نام جدول نامعتبر است: {table}")

    conn = await get_connection()
    now = now_tehran_str()
    try:
        await conn.execute("BEGIN IMMEDIATE;")
        if ping_ms is not None:
            await conn.execute(
                f"""
                UPDATE {table}
                SET ping_ms = ?, is_active = 1, failed_checks = 0, last_checked_at = ?
                WHERE id = ?
                """,
                (ping_ms, now, item_id)
            )
        else:
            cur = await conn.execute(f"SELECT failed_checks FROM {table} WHERE id = ?", (item_id,))
            row = await cur.fetchone()
            if row:
                new_fails = (row["failed_checks"] or 0) + 1
                if new_fails >= MAX_FAILED_PINGS:
                    await conn.execute(f"DELETE FROM {table} WHERE id = ?", (item_id,))
                else:
                    await conn.execute(
                        f"""
                        UPDATE {table}
                        SET is_active = 0, failed_checks = ?, last_checked_at = ?
                        WHERE id = ?
                        """,
                        (new_fails, now, item_id)
                    )
        await conn.commit()
    except Exception:
        try:
            await conn.rollback()
        except Exception:
            pass
        raise
    finally:
        await conn.close()


# ==================== ۴. بخش آی‌پی کلودفلر، DNS و کانفیگ اضطراری ====================

async def replace_clean_ips(operator: str, ip_list: list[tuple[str, int]]) -> None:
    """جایگزینی آی‌پی‌های تمیز جدید برای یک اپراتور خاص"""
    if not ip_list:
        return
    conn = await get_connection()
    now = now_tehran_str()
    try:
        await conn.execute("BEGIN IMMEDIATE;")
        await conn.execute("DELETE FROM clean_ips WHERE operator = ?", (operator,))
        await conn.executemany(
            "INSERT OR IGNORE INTO clean_ips (ip, operator, ping_ms, updated_at) VALUES (?, ?, ?, ?)",
            [(ip.strip(), operator, ping, now) for ip, ping in ip_list]
        )
        await conn.commit()
    except Exception:
        try:
            await conn.rollback()
        except Exception:
            pass
        raise
    finally:
        await conn.close()


async def get_clean_ips(operator: str, limit: int = 15) -> list[dict]:
    conn = await get_connection()
    try:
        cur = await conn.execute(
            "SELECT * FROM clean_ips WHERE operator = ? ORDER BY ping_ms ASC, id ASC LIMIT ?",
            (operator, limit)
        )
        return [dict(r) for r in await cur.fetchall()]
    finally:
        await conn.close()


async def replace_dns_servers(
    category: str,
    dns_list: list[tuple[str, str, Optional[str], int]]
) -> None:
    """
    جایگزینی اتمیک لیست سرورهای DNS برای یک دسته‌بندی مشخص.
    ورودی dns_list: لیستی از تاپل‌های (name, primary_ip, secondary_ip, ping_ms)
    """
    if category not in ALLOWED_DNS_CATEGORIES:
        raise ValueError(f"دسته‌بندی DNS نامعتبر است: {category}")
    if not dns_list:
        return

    conn = await get_connection()
    now = now_tehran_str()
    try:
        await conn.execute("BEGIN IMMEDIATE;")
        await conn.execute("DELETE FROM dns_servers WHERE category = ?", (category,))
        await conn.executemany(
            """
            INSERT OR IGNORE INTO dns_servers (name, primary_ip, secondary_ip, category, ping_ms, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    name.strip(),
                    primary_ip.strip(),
                    secondary_ip.strip() if (secondary_ip and secondary_ip.strip()) else None,
                    category,
                    max(0, int(ping_ms)),
                    now,
                )
                for name, primary_ip, secondary_ip, ping_ms in dns_list
            ]
        )
        await conn.commit()
    except Exception:
        try:
            await conn.rollback()
        except Exception:
            pass
        raise
    finally:
        await conn.close()


async def get_dns_servers(category: Optional[str] = None, limit: int = 30) -> list[dict]:
    """دریافت سرورهای DNS مرتب‌شده بر اساس کمترین پینگ"""
    conn = await get_connection()
    try:
        if category:
            if category not in ALLOWED_DNS_CATEGORIES:
                raise ValueError(f"دسته‌بندی DNS نامعتبر است: {category}")
            cur = await conn.execute(
                """
                SELECT * FROM dns_servers
                WHERE category = ?
                ORDER BY ping_ms ASC, id ASC
                LIMIT ?
                """,
                (category, limit)
            )
        else:
            cur = await conn.execute(
                """
                SELECT * FROM dns_servers
                ORDER BY category ASC, ping_ms ASC, id ASC
                LIMIT ?
                """,
                (limit,)
            )
        return [dict(r) for r in await cur.fetchall()]
    finally:
        await conn.close()


async def get_latest_dns_update_time() -> Optional[str]:
    """دریافت زمان آخرین به‌روزرسانی لیست DNSها"""
    conn = await get_connection()
    try:
        cur = await conn.execute("SELECT MAX(updated_at) as latest FROM dns_servers")
        row = await cur.fetchone()
        return row["latest"] if (row and row["latest"]) else None
    finally:
        await conn.close()


async def add_emergency_configs(config_lines: list[str]) -> int:
    conn = await get_connection()
    now = now_tehran_str()
    added = 0
    try:
        for line in config_lines:
            clean = line.strip()
            if not clean:
                continue
            cur = await conn.execute(
                "INSERT OR IGNORE INTO emergency_configs (config_text, added_at) VALUES (?, ?)",
                (clean, now)
            )
            added += cur.rowcount
        await conn.commit()
        return added
    finally:
        await conn.close()


async def cleanup_expired_data() -> dict:
    """
    حذف خودکار کانفیگ‌های قدیمی‌تر از ۵ روز و منقضی‌سازی سفارش‌های رهاشده بیش از ۷ روز به وقت تهران.
    حذف پروکسی‌ها بر اساس زمان نیست و صرفاً از طریق تست سلامت (۳ خطای متوالی) انجام می‌شود.
    """
    config_cutoff = config_expiry_threshold_str()
    now = now_tehran_str()
    conn = await get_connection()
    try:
        await conn.execute("BEGIN IMMEDIATE;")
        c_cur = await conn.execute("DELETE FROM configs WHERE created_at < ?", (config_cutoff,))
        configs_deleted = c_cur.rowcount
        o_cur = await conn.execute(
            """
            UPDATE orders
            SET status = 'expired', updated_at = ?
            WHERE status = 'awaiting_receipt' AND expires_at <= ?
            """,
            (now, now),
        )
        orders_expired = o_cur.rowcount
        await conn.commit()
        return {
            "configs_deleted": configs_deleted,
            "orders_expired": orders_expired,
        }
    except Exception:
        try:
            await conn.rollback()
        except Exception:
            pass
        raise
    finally:
        await conn.close()


# ==================== ۵. بخش آمار پنل ادمین ====================

async def get_admin_stats() -> dict:
    """آمار تجمیع‌شده سیستم، دیتابیس، سفارش‌ها و عملکرد لینک‌های دعوت"""
    conn = await get_connection()
    try:
        users_cur = await conn.execute(
            """
            SELECT
                COUNT(*) as users_total,
                COALESCE(SUM(pending_rewards), 0) as pending_total
            FROM users
            """
        )
        u_row = await users_cur.fetchone()

        proxies_cur = await conn.execute(
            """
            SELECT
                COUNT(*) as total,
                COALESCE(SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END), 0) as active
            FROM proxies
            """
        )
        p_row = await proxies_cur.fetchone()

        configs_cur = await conn.execute(
            """
            SELECT
                COUNT(*) as total,
                COALESCE(SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END), 0) as active
            FROM configs
            """
        )
        c_row = await configs_cur.fetchone()

        dns_total = (await (await conn.execute("SELECT COUNT(*) as c FROM dns_servers")).fetchone())["c"]

        em_cur = await conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN is_used = 0 THEN 1 ELSE 0 END), 0) as avail,
                COALESCE(SUM(CASE WHEN is_used = 1 THEN 1 ELSE 0 END), 0) as used
            FROM emergency_configs
            """
        )
        em_row = await em_cur.fetchone()

        orders_cur = await conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN status = 'pending_review' THEN 1 ELSE 0 END), 0) as pending_cnt,
                COALESCE(SUM(CASE WHEN status = 'approved' THEN 1 ELSE 0 END), 0) as approved_cnt,
                COALESCE(SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END), 0) as rejected_cnt,
                COALESCE(SUM(CASE WHEN status = 'approved' THEN price_toman ELSE 0 END), 0) as revenue_toman
            FROM orders
            """
        )
        o_row = await orders_cur.fetchone()

        plans_active = (
            await (
                await conn.execute("SELECT COUNT(*) as c FROM subscription_plans WHERE is_active = 1")
            ).fetchone()
        )["c"]

        # آمار دقیق هر لینک دعوت (کل ورودها + تایید شده‌ها)
        top_ref_cur = await conn.execute(
            """
            SELECT
                u.user_id,
                u.full_name,
                u.username,
                u.total_invites_count as verified_invites,
                (SELECT COUNT(*) FROM users sub WHERE sub.referred_by = u.user_id) as total_link_starts
            FROM users u
            WHERE u.total_invites_count > 0
               OR EXISTS (SELECT 1 FROM users sub WHERE sub.referred_by = u.user_id)
            ORDER BY u.total_invites_count DESC, total_link_starts DESC
            LIMIT 10
            """
        )
        top_referrers = [dict(r) for r in await top_ref_cur.fetchall()]

        return {
            "users_total": u_row["users_total"],
            "proxies_total": p_row["total"],
            "proxies_active": p_row["active"],
            "configs_total": c_row["total"],
            "configs_active": c_row["active"],
            "dns_total": dns_total,
            "emergency_avail": em_row["avail"],
            "emergency_used": em_row["used"],
            "pending_rewards_total": u_row["pending_total"],
            "orders_pending": o_row["pending_cnt"],
            "orders_approved": o_row["approved_cnt"],
            "orders_rejected": o_row["rejected_cnt"],
            "orders_revenue_toman": o_row["revenue_toman"],
            "plans_active": plans_active,
            "top_referrers": top_referrers,
        }
    finally:
        await conn.close()


async def get_referral_details_for_user(referrer_id: int) -> dict:
    """گزارش جزئیات یک لینک دعوت خاص"""
    conn = await get_connection()
    try:
        cur = await conn.execute(
            """
            SELECT
                COUNT(*) as total_clicked,
                COALESCE(SUM(CASE WHEN is_verified_referral = 1 THEN 1 ELSE 0 END), 0) as verified
            FROM users
            WHERE referred_by = ?
            """,
            (referrer_id,)
        )
        row = await cur.fetchone()
        total_clicked = row["total_clicked"]
        verified = row["verified"]
        return {
            "referrer_id": referrer_id,
            "total_joined_via_link": total_clicked,
            "verified_in_sponsor": verified,
            "unverified_count": total_clicked - verified,
        }
    finally:
        await conn.close()


async def get_all_user_ids() -> list[int]:
    conn = await get_connection()
    try:
        cur = await conn.execute("SELECT user_id FROM users")
        return [r["user_id"] for r in await cur.fetchall()]
    finally:
        await conn.close()


# ==================== ۶. بخش تعرفه‌های پویا و تنظیمات شماره کارت ====================

async def get_setting(key: str, default: str = "") -> str:
    """خواندن مقدار یک تنظیم پویا از جدول bot_settings"""
    clean_key = (key or "").strip()
    if not clean_key:
        return default
    conn = await get_connection()
    try:
        cur = await conn.execute("SELECT value FROM bot_settings WHERE key = ?", (clean_key,))
        row = await cur.fetchone()
        return row["value"] if row else default
    finally:
        await conn.close()


async def set_setting(key: str, value: str) -> None:
    """ثبت یا به‌روزرسانی مقدار یک تنظیم پویا در جدول bot_settings"""
    clean_key = (key or "").strip()
    if not clean_key:
        raise ValueError("کلید تنظیمات نمی‌تواند خالی باشد.")
    conn = await get_connection()
    now = now_tehran_str()
    try:
        await conn.execute(
            """
            INSERT INTO bot_settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (clean_key, value if value is not None else "", now),
        )
        await conn.commit()
    finally:
        await conn.close()


async def get_payment_cards_text() -> str:
    """دریافت متن شماره کارت‌های فعال (رشته خالی یعنی هنوز کارتی تنظیم نشده است)"""
    val = await get_setting(PAYMENT_CARDS_SETTING_KEY, "")
    return val.strip()


async def set_payment_cards_text(cards_text: str) -> None:
    """به‌روزرسانی شماره کارت‌ها از پنل ادمین (بدون نیاز به ری‌استارت)"""
    await set_setting(PAYMENT_CARDS_SETTING_KEY, (cards_text or "").strip())


async def get_subscription_plans(
    duration_months: Optional[int] = None,
    active_only: bool = True,
) -> list[dict]:
    """دریافت لیست تعرفه‌ها با امکان فیلتر بر اساس مدت‌زمان و وضعیت فعال بودن"""
    conditions: list[str] = []
    params: list[int] = []

    if duration_months is not None:
        valid_duration = _validate_duration_months(duration_months)
        conditions.append("duration_months = ?")
        params.append(valid_duration)

    if active_only:
        conditions.append("is_active = 1")

    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    conn = await get_connection()
    try:
        cur = await conn.execute(
            f"""
            SELECT * FROM subscription_plans
            {where_sql}
            ORDER BY duration_months ASC, price_toman ASC, id ASC
            """,
            tuple(params),
        )
        return [dict(r) for r in await cur.fetchall()]
    finally:
        await conn.close()


async def get_subscription_plan(plan_id: int) -> Optional[dict]:
    """دریافت مشخصات یک تعرفه بر اساس شناسه"""
    conn = await get_connection()
    try:
        cur = await conn.execute("SELECT * FROM subscription_plans WHERE id = ?", (plan_id,))
        row = await cur.fetchone()
        return dict(row) if row else None
    finally:
        await conn.close()


async def create_subscription_plan(
    duration_months: int,
    name: str,
    price_toman: int,
) -> Optional[int]:
    """
    افزودن تعرفه جدید.
    در صورت تکراری بودن نام پلن در همان مدت‌زمان (چه فعال و چه غیرفعال، بدون حساسیت به حروف بزرگ/کوچک)، None برمی‌گرداند.
    """
    valid_duration = _validate_duration_months(duration_months)
    clean_name = _normalize_plan_name(name)
    valid_price = _validate_price_toman(price_toman)

    conn = await get_connection()
    now = now_tehran_str()
    try:
        cur = await conn.execute(
            """
            INSERT INTO subscription_plans
                (duration_months, name, price_toman, is_active, updated_at)
            VALUES (?, ?, ?, 1, ?)
            """,
            (valid_duration, clean_name, valid_price, now),
        )
        await conn.commit()
        return cur.lastrowid if cur.rowcount > 0 else None
    except aiosqlite.IntegrityError as e:
        try:
            await conn.rollback()
        except Exception:
            pass
        if "unique" in str(e).lower():
            return None
        raise
    finally:
        await conn.close()


async def update_subscription_plan_price(plan_id: int, new_price_toman: int) -> bool:
    """ویرایش لحظه‌ای قیمت یک تعرفه از پنل ادمین"""
    valid_price = _validate_price_toman(new_price_toman)

    conn = await get_connection()
    try:
        cur = await conn.execute(
            "UPDATE subscription_plans SET price_toman = ?, updated_at = ? WHERE id = ?",
            (valid_price, now_tehran_str(), plan_id),
        )
        await conn.commit()
        return cur.rowcount > 0
    finally:
        await conn.close()


async def update_subscription_plan_name(plan_id: int, new_name: str) -> bool:
    """ویرایش نام یک تعرفه (در صورت تکراری بودن یا یافت نشدن پلن، False برمی‌گرداند)"""
    clean_name = _normalize_plan_name(new_name)

    conn = await get_connection()
    try:
        cur = await conn.execute(
            "UPDATE subscription_plans SET name = ?, updated_at = ? WHERE id = ?",
            (clean_name, now_tehran_str(), plan_id),
        )
        await conn.commit()
        return cur.rowcount > 0
    except aiosqlite.IntegrityError as e:
        try:
            await conn.rollback()
        except Exception:
            pass
        if "unique" in str(e).lower():
            return False
        raise
    finally:
        await conn.close()


async def toggle_subscription_plan_active(
    plan_id: int,
    is_active: Optional[bool] = None,
) -> Optional[bool]:
    """
    فعال یا غیرفعال‌سازی یک پلن بدون حذف رکورد.
    خروجی: وضعیت جدید (True/False) یا None در صورت نبودن پلن.
    """
    conn = await get_connection()
    try:
        await conn.execute("BEGIN IMMEDIATE;")
        cur = await conn.execute("SELECT is_active FROM subscription_plans WHERE id = ?", (plan_id,))
        row = await cur.fetchone()
        if not row:
            await conn.commit()
            return None

        new_state = (1 - int(row["is_active"])) if is_active is None else (1 if is_active else 0)
        await conn.execute(
            "UPDATE subscription_plans SET is_active = ?, updated_at = ? WHERE id = ?",
            (new_state, now_tehran_str(), plan_id),
        )
        await conn.commit()
        return bool(new_state)
    except Exception:
        try:
            await conn.rollback()
        except Exception:
            pass
        raise
    finally:
        await conn.close()


async def delete_subscription_plan(plan_id: int) -> bool:
    """حذف پلن (اسنپ‌شات سفارش‌های قبلی به دلیل ON DELETE SET NULL دست‌نخورده می‌ماند)"""
    conn = await get_connection()
    try:
        cur = await conn.execute("DELETE FROM subscription_plans WHERE id = ?", (plan_id,))
        await conn.commit()
        return cur.rowcount > 0
    finally:
        await conn.close()


# ==================== ۷. بخش سفارش‌های خرید اشتراک V2Ray ====================

async def create_order(
    user_id: int,
    plan_id: int,
    service_name: str,
) -> Optional[dict]:
    """
    ثبت اتمیک سفارش جدید با اسنپ‌شات مشخصات لحظه خرید (نام، مدت، حجم و قیمت).
    اگر کاربر یا پلن فعال وجود نداشته باشد، None برمی‌گرداند.
    """
    clean_name = (service_name or "").strip()
    if not SERVICE_NAME_REGEX.fullmatch(clean_name):
        raise ValueError("نام سرویس باید فقط شامل حروف و اعداد انگلیسی و حداکثر ۱۰ کاراکتر باشد.")

    conn = await get_connection()
    now = now_tehran_str()
    expires_at = _calculate_order_expiry_str(now, ORDER_EXPIRY_DAYS)
    try:
        await conn.execute("BEGIN IMMEDIATE;")

        user_cur = await conn.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
        if not await user_cur.fetchone():
            await conn.commit()
            return None

        plan_cur = await conn.execute(
            """
            SELECT id, duration_months, name, price_toman
            FROM subscription_plans
            WHERE id = ? AND is_active = 1
            """,
            (plan_id,),
        )
        plan = await plan_cur.fetchone()
        if not plan:
            await conn.commit()
            return None

        ins_cur = await conn.execute(
            """
            INSERT INTO orders (
                user_id, plan_id, service_name, duration_months,
                plan_name, price_toman, status,
                created_at, updated_at, expires_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 'awaiting_receipt', ?, ?, ?)
            """,
            (
                user_id,
                plan["id"],
                clean_name,
                plan["duration_months"],
                plan["name"],
                plan["price_toman"],
                now,
                now,
                expires_at,
            ),
        )
        order_id = ins_cur.lastrowid

        order_cur = await conn.execute(f"{_ORDER_SELECT_SQL} WHERE o.id = ?", (order_id,))
        row = await order_cur.fetchone()
        await conn.commit()
        return dict(row) if row else None
    except Exception:
        try:
            await conn.rollback()
        except Exception:
            pass
        raise
    finally:
        await conn.close()


async def get_order(order_id: int) -> Optional[dict]:
    """دریافت اطلاعات کامل یک سفارش همراه با نام و یوزرنیم کاربر"""
    conn = await get_connection()
    try:
        cur = await conn.execute(f"{_ORDER_SELECT_SQL} WHERE o.id = ?", (order_id,))
        row = await cur.fetchone()
        return dict(row) if row else None
    finally:
        await conn.close()


async def submit_order_receipt(
    order_id: int,
    user_id: int,
    receipt_type: str,
    receipt_chat_id: Optional[int] = None,
    receipt_message_id: Optional[int] = None,
    receipt_text: Optional[str] = None,
) -> Optional[dict]:
    """
    ثبت رسید واریزی و انتقال اتمیک سفارش به وضعیت pending_review.
    فقط مالک سفارش و قبل از انقضای ۷ روزه مجاز به ثبت رسید است.
    """
    clean_type = (receipt_type or "").strip().lower()
    if clean_type not in ALLOWED_RECEIPT_TYPES:
        raise ValueError(f"نوع رسید نامعتبر است: {receipt_type}")

    clean_text = (receipt_text or "").strip() or None
    if clean_type == "text":
        if not clean_text:
            raise ValueError("متن رسید واریزی نمی‌تواند خالی باشد.")
    else:
        if (
            isinstance(receipt_chat_id, bool)
            or not isinstance(receipt_chat_id, int)
            or receipt_chat_id == 0
            or isinstance(receipt_message_id, bool)
            or not isinstance(receipt_message_id, int)
            or receipt_message_id <= 0
        ):
            raise ValueError("شناسه پیام رسید برای عکس یا فایل الزامی است.")

    conn = await get_connection()
    now = now_tehran_str()
    try:
        await conn.execute("BEGIN IMMEDIATE;")
        cur = await conn.execute(
            "SELECT id, status, expires_at FROM orders WHERE id = ? AND user_id = ?",
            (order_id, user_id),
        )
        order = await cur.fetchone()
        if not order or order["status"] != "awaiting_receipt":
            await conn.commit()
            return None

        if order["expires_at"] <= now:
            await conn.execute(
                "UPDATE orders SET status = 'expired', updated_at = ? WHERE id = ? AND status = 'awaiting_receipt'",
                (now, order_id),
            )
            await conn.commit()
            return None

        await conn.execute(
            """
            UPDATE orders
            SET status = 'pending_review',
                receipt_chat_id = ?,
                receipt_message_id = ?,
                receipt_type = ?,
                receipt_text = ?,
                updated_at = ?
            WHERE id = ? AND user_id = ? AND status = 'awaiting_receipt'
            """,
            (receipt_chat_id, receipt_message_id, clean_type, clean_text, now, order_id, user_id),
        )

        updated_cur = await conn.execute(f"{_ORDER_SELECT_SQL} WHERE o.id = ?", (order_id,))
        row = await updated_cur.fetchone()
        await conn.commit()
        return dict(row) if row else None
    except Exception:
        try:
            await conn.rollback()
        except Exception:
            pass
        raise
    finally:
        await conn.close()


async def cancel_order(order_id: int, user_id: int) -> bool:
    """لغو سفارش توسط کاربر (فقط تا زمانی که در وضعیت awaiting_receipt باشد)"""
    conn = await get_connection()
    try:
        cur = await conn.execute(
            """
            UPDATE orders
            SET status = 'canceled', updated_at = ?
            WHERE id = ? AND user_id = ? AND status = 'awaiting_receipt'
            """,
            (now_tehran_str(), order_id, user_id),
        )
        await conn.commit()
        return cur.rowcount > 0
    finally:
        await conn.close()


async def approve_order(order_id: int, admin_id: int) -> Optional[dict]:
    """
    قفل و تایید اتمیک سفارش (pending_review -> approved) پیش از ارسال سرویس به کاربر
    تا امکان ارسال تکراری در کلیک‌های هم‌زمان از بین برود.
    """
    conn = await get_connection()
    try:
        await conn.execute("BEGIN IMMEDIATE;")
        cur = await conn.execute(
            """
            UPDATE orders
            SET status = 'approved', handled_by = ?, updated_at = ?
            WHERE id = ? AND status = 'pending_review'
            """,
            (admin_id, now_tehran_str(), order_id),
        )
        if cur.rowcount == 0:
            await conn.commit()
            return None

        row_cur = await conn.execute(f"{_ORDER_SELECT_SQL} WHERE o.id = ?", (order_id,))
        row = await row_cur.fetchone()
        await conn.commit()
        return dict(row) if row else None
    except Exception:
        try:
            await conn.rollback()
        except Exception:
            pass
        raise
    finally:
        await conn.close()


async def revert_order_to_pending(order_id: int, admin_id: int) -> bool:
    """بازگردانی ایمن سفارش به pending_review در صورت خطای شبکه تلگرام حین تحویل سرویس"""
    conn = await get_connection()
    try:
        cur = await conn.execute(
            """
            UPDATE orders
            SET status = 'pending_review', handled_by = NULL, updated_at = ?
            WHERE id = ? AND status = 'approved' AND handled_by = ?
            """,
            (now_tehran_str(), order_id, admin_id),
        )
        await conn.commit()
        return cur.rowcount > 0
    finally:
        await conn.close()


async def reject_order(order_id: int, admin_id: int, reason: str) -> Optional[dict]:
    """رد اتمیک سفارش (pending_review -> rejected) همراه با ذخیره دلیل رد سفارش"""
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValueError("دلیل رد سفارش نمی‌تواند خالی باشد.")

    conn = await get_connection()
    try:
        await conn.execute("BEGIN IMMEDIATE;")
        cur = await conn.execute(
            """
            UPDATE orders
            SET status = 'rejected',
                rejection_reason = ?,
                handled_by = ?,
                updated_at = ?
            WHERE id = ? AND status = 'pending_review'
            """,
            (clean_reason, admin_id, now_tehran_str(), order_id),
        )
        if cur.rowcount == 0:
            await conn.commit()
            return None

        row_cur = await conn.execute(f"{_ORDER_SELECT_SQL} WHERE o.id = ?", (order_id,))
        row = await row_cur.fetchone()
        await conn.commit()
        return dict(row) if row else None
    except Exception:
        try:
            await conn.rollback()
        except Exception:
            pass
        raise
    finally:
        await conn.close()


async def get_pending_orders(offset: int = 0, limit: int = 10) -> tuple[list[dict], int]:
    """دریافت سفارش‌های منتظر بررسی ادمین (مرتب‌شده از قدیمی‌ترین به جدیدترین - FIFO)"""
    safe_offset = max(0, int(offset))
    safe_limit = max(1, int(limit))
    conn = await get_connection()
    try:
        count_cur = await conn.execute(
            "SELECT COUNT(*) as cnt FROM orders WHERE status = 'pending_review'"
        )
        total = (await count_cur.fetchone())["cnt"]

        cur = await conn.execute(
            f"""
            {_ORDER_SELECT_SQL}
            WHERE o.status = 'pending_review'
            ORDER BY o.created_at ASC, o.id ASC
            LIMIT ? OFFSET ?
            """,
            (safe_limit, safe_offset),
        )
        return [dict(r) for r in await cur.fetchall()], total
    finally:
        await conn.close()


async def expire_stale_orders() -> int:
    """منقضی کردن سفارش‌های رهاشده در وضعیت awaiting_receipt پس از ۷ روز"""
    now = now_tehran_str()
    conn = await get_connection()
    try:
        cur = await conn.execute(
            """
            UPDATE orders
            SET status = 'expired', updated_at = ?
            WHERE status = 'awaiting_receipt' AND expires_at <= ?
            """,
            (now, now),
        )
        await conn.commit()
        return cur.rowcount
    finally:
        await conn.close()

        