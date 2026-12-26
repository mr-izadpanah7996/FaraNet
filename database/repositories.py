from typing import Optional
from database.db import get_connection
from utils.time_helper import (
    now_tehran_str,
    config_expiry_threshold_str,
)
from config import REFERRAL_TARGET, MAX_FAILED_PINGS

ALLOWED_TABLES = {"proxies", "configs"}
ALLOWED_DNS_CATEGORIES = {"anti_sanction", "gaming", "general"}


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
        await conn.rollback()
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
        await conn.rollback()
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
        await conn.rollback()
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
        await conn.rollback()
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
        await conn.rollback()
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
        await conn.rollback()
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
    حذف خودکار کانفیگ‌های قدیمی‌تر از ۵ روز به وقت تهران.
    حذف پروکسی‌ها بر اساس زمان نیست و صرفاً از طریق تست سلامت (۳ خطای متوالی) انجام می‌شود.
    """
    config_cutoff = config_expiry_threshold_str()
    conn = await get_connection()
    try:
        c_cur = await conn.execute("DELETE FROM configs WHERE created_at < ?", (config_cutoff,))
        await conn.commit()
        return {
            "configs_deleted": c_cur.rowcount,
        }
    finally:
        await conn.close()


# ==================== ۵. بخش آمار پنل ادمین ====================

async def get_admin_stats() -> dict:
    """آمار تجمیع‌شده سیستم، دیتابیس و عملکرد لینک‌های دعوت"""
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

        