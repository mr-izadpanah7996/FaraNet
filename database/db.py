import aiosqlite
from config import DB_PATH


async def get_connection() -> aiosqlite.Connection:
    """
    ایجاد اتصال غیرهم‌زمان به SQLite با تنظیمات بهینه‌شده برای هم‌زمانی بالا
    بین سرویس اسکرپر (Telethon) و سرویس ربات (aiogram).
    """
    conn = await aiosqlite.connect(DB_PATH, timeout=30.0)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL;")
    await conn.execute("PRAGMA synchronous=NORMAL;")
    await conn.execute("PRAGMA busy_timeout=30000;")
    await conn.execute("PRAGMA foreign_keys=ON;")
    await conn.execute("PRAGMA temp_store=MEMORY;")
    await conn.execute("PRAGMA cache_size=-64000;")  # اختصاص ۶۴ مگابایت کش در رم
    return conn


async def _migrate_database(conn: aiosqlite.Connection) -> None:
    """
    مایگریشن ایمن دیتابیس موجود:
    - افزودن ستون‌های server_ip و country_code به configs در صورت نبودن
    - پاکسازی جدول قدیمی discounts و کانال‌های نوع discount
    """
    cur = await conn.execute("PRAGMA table_info(configs);")
    columns = {row["name"] for row in await cur.fetchall()}

    if "server_ip" not in columns:
        await conn.execute("ALTER TABLE configs ADD COLUMN server_ip TEXT;")
    if "country_code" not in columns:
        await conn.execute("ALTER TABLE configs ADD COLUMN country_code TEXT;")

    # پاکسازی ایمن بقایای بخش کد تخفیف
    await conn.execute("DROP INDEX IF EXISTS idx_discounts_created_at;")
    await conn.execute("DROP TABLE IF EXISTS discounts;")
    await conn.execute("DELETE FROM source_channels WHERE channel_type = 'discount';")


async def init_db() -> None:
    """ساخت جداول، محدودیت‌های یکپارچگی داده، مایگریشن ایمن و ایندکس‌های بهینه"""
    conn = await get_connection()
    try:
        await conn.executescript(
            """
            -- ۱. جدول کاربران، زیرمجموعه‌گیری و سهمیه محفوظ
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                full_name TEXT,
                username TEXT,
                referred_by INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
                is_verified_referral INTEGER NOT NULL DEFAULT 0 CHECK (is_verified_referral IN (0, 1)),
                verified_at TEXT,
                valid_invites_count INTEGER NOT NULL DEFAULT 0 CHECK (valid_invites_count >= 0),
                total_invites_count INTEGER NOT NULL DEFAULT 0 CHECK (total_invites_count >= 0),
                pending_rewards INTEGER NOT NULL DEFAULT 0 CHECK (pending_rewards >= 0),
                joined_at TEXT NOT NULL
            );

            -- ۲. جدول کانال‌های منبع (عمومی با @ و خصوصی با آیدی عددی)
            CREATE TABLE IF NOT EXISTS source_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_identifier TEXT UNIQUE NOT NULL,
                channel_type TEXT NOT NULL CHECK (channel_type IN ('proxy', 'config')),
                added_at TEXT NOT NULL
            );

            -- ۳. جدول کانال‌های اسپانسر (قفل عضویت اجباری)
            CREATE TABLE IF NOT EXISTS sponsor_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT UNIQUE NOT NULL,
                invite_link TEXT NOT NULL,
                title TEXT NOT NULL
            );

            -- ۴. جدول پروکسی‌های تلگرام (MTProto)
            CREATE TABLE IF NOT EXISTS proxies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT UNIQUE NOT NULL,
                ping_ms INTEGER NOT NULL CHECK (ping_ms >= 0),
                is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                failed_checks INTEGER NOT NULL DEFAULT 0 CHECK (failed_checks >= 0),
                created_at TEXT NOT NULL,
                last_checked_at TEXT NOT NULL
            );

            -- ۵. جدول کانفیگ‌های رایگان V2Ray (vless و vmess) با اطلاعات IP و کشور سرور
            CREATE TABLE IF NOT EXISTS configs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uri TEXT UNIQUE NOT NULL,
                protocol TEXT NOT NULL CHECK (protocol IN ('vless', 'vmess')),
                server_ip TEXT,
                country_code TEXT,
                ping_ms INTEGER NOT NULL CHECK (ping_ms >= 0),
                is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                failed_checks INTEGER NOT NULL DEFAULT 0 CHECK (failed_checks >= 0),
                created_at TEXT NOT NULL,
                last_checked_at TEXT NOT NULL
            );

            -- ۶. جدول آی‌پی‌های تمیز کلودفلر به تفکیک اپراتورهای ایران
            CREATE TABLE IF NOT EXISTS clean_ips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ip TEXT NOT NULL,
                operator TEXT NOT NULL CHECK (operator IN ('mci', 'irancell', 'mokhaberat')),
                ping_ms INTEGER NOT NULL DEFAULT 0 CHECK (ping_ms >= 0),
                updated_at TEXT NOT NULL,
                UNIQUE(ip, operator)
            );

            -- ۷. جدول سرورهای DNS (دریافت‌شده از منابع گیت‌هاب و دسته‌بندی‌شده)
            CREATE TABLE IF NOT EXISTS dns_servers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                primary_ip TEXT NOT NULL,
                secondary_ip TEXT,
                category TEXT NOT NULL CHECK (category IN ('anti_sanction', 'gaming', 'general')),
                ping_ms INTEGER NOT NULL DEFAULT 0 CHECK (ping_ms >= 0),
                updated_at TEXT NOT NULL,
                UNIQUE(primary_ip, category)
            );

            -- ۸. مخزن کانفیگ‌های اضطراری ادمین (جایزه هر ۳ دعوت)
            CREATE TABLE IF NOT EXISTS emergency_configs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                config_text TEXT UNIQUE NOT NULL,
                is_used INTEGER NOT NULL DEFAULT 0 CHECK (is_used IN (0, 1)),
                used_by INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
                added_at TEXT NOT NULL,
                used_at TEXT
            );

            -- ایندکس‌های مرتب‌سازی سریع برای کاربر (کمترین به بیشترین پینگ)
            CREATE INDEX IF NOT EXISTS idx_proxies_active_ping ON proxies(is_active, ping_ms ASC);
            CREATE INDEX IF NOT EXISTS idx_configs_active_ping ON configs(is_active, ping_ms ASC);
            CREATE INDEX IF NOT EXISTS idx_clean_ips_operator ON clean_ips(operator, ping_ms ASC);
            CREATE INDEX IF NOT EXISTS idx_dns_category_ping ON dns_servers(category, ping_ms ASC);

            -- ایندکس‌های پاکسازی سریع داده‌های منقضی‌شده (جلوگیری از قفل شدن دیتابیس)
            CREATE INDEX IF NOT EXISTS idx_proxies_created_at ON proxies(created_at);
            CREATE INDEX IF NOT EXISTS idx_configs_created_at ON configs(created_at);

            -- ایندکس‌های زیرمجموعه‌گیری و مخزن اضطراری
            CREATE INDEX IF NOT EXISTS idx_users_referred_by ON users(referred_by, is_verified_referral);
            CREATE INDEX IF NOT EXISTS idx_emergency_unused ON emergency_configs(is_used, id ASC);
            """
        )
        await _migrate_database(conn)
        await conn.commit()
    finally:
        await conn.close()

        