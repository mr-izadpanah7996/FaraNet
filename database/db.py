import aiosqlite
from config import DB_PATH
from utils.time_helper import now_tehran_str

_OLD_CARD_PLACEHOLDER = (
    "هنوز شماره کارتی ثبت نشده است. لطفاً از بخش «مدیریت تعرفه‌ها و کارت» "
    "در پنل ادمین شماره کارت‌ها را تنظیم کنید."
)


async def get_connection() -> aiosqlite.Connection:
    """
    ایجاد اتصال غیرهم‌زمان به SQLite با تنظیمات بهینه‌شده برای هم‌زمانی بالا
    بین سرویس اسکرپر (Telethon) و سرویس ربات (aiogram).
    """
    conn = await aiosqlite.connect(DB_PATH, timeout=30.0)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA busy_timeout=30000;")
    await conn.execute("PRAGMA journal_mode=WAL;")
    await conn.execute("PRAGMA synchronous=NORMAL;")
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


async def _seed_subscription_defaults(conn: aiosqlite.Connection) -> None:
    """
    درج داده‌های اولیه تعرفه‌ها و کلید تنظیم شماره کارت (فقط یک‌بار در اولین اجرا).
    با استفاده از فلگ default_plans_seeded، حتی اگر ادمین همه پلن‌ها را حذف کند،
    پس از ری‌استارت دوباره پلن نمونه ساخته نخواهد شد.
    """
    now = now_tehran_str()

    # بررسی فلگ سید اولیه پلن‌ها
    seed_cur = await conn.execute(
        "SELECT value FROM bot_settings WHERE key = 'default_plans_seeded';"
    )
    already_seeded = await seed_cur.fetchone()

    if already_seeded is None:
        cur = await conn.execute("SELECT COUNT(*) as cnt FROM subscription_plans;")
        row = await cur.fetchone()
        plan_count = row["cnt"] if row else 0

        if plan_count == 0:
            default_plans = [
                # ۱ ماهه
                (1, "10 گیگ", 45000, 1, now),
                (1, "20 گیگ", 80000, 1, now),
                (1, "30 گیگ", 110000, 1, now),
                # ۲ ماهه
                (2, "20 گیگ", 85000, 1, now),
                (2, "40 گیگ", 150000, 1, now),
                (2, "60 گیگ", 210000, 1, now),
                # ۳ ماهه
                (3, "30 گیگ", 125000, 1, now),
                (3, "60 گیگ", 220000, 1, now),
                (3, "100 گیگ", 320000, 1, now),
            ]
            await conn.executemany(
                """
                INSERT OR IGNORE INTO subscription_plans
                    (duration_months, name, price_toman, is_active, updated_at)
                VALUES (?, ?, ?, ?, ?);
                """,
                default_plans,
            )

        await conn.execute(
            """
            INSERT OR IGNORE INTO bot_settings (key, value, updated_at)
            VALUES (?, ?, ?);
            """,
            ("default_plans_seeded", "1", now),
        )

    # درج مقدار خالی برای شماره کارت تا پیام ادمین به کاربر نمایش داده نشود
    await conn.execute(
        """
        INSERT OR IGNORE INTO bot_settings (key, value, updated_at)
        VALUES (?, ?, ?);
        """,
        ("payment_cards_text", "", now),
    )

    # پاکسازی متن پیش‌فرض قدیمی (در صورت وجود از اجرای نسخه قبلی)
    await conn.execute(
        """
        UPDATE bot_settings
        SET value = '', updated_at = ?
        WHERE key = 'payment_cards_text' AND value = ?;
        """,
        (now, _OLD_CARD_PLACEHOLDER),
    )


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

            -- ۹. جدول تعرفه‌های پویای اشتراک V2Ray (قابل ویرایش از پنل ادمین)
            CREATE TABLE IF NOT EXISTS subscription_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                duration_months INTEGER NOT NULL CHECK (duration_months IN (1, 2, 3)),
                name TEXT NOT NULL COLLATE NOCASE CHECK (length(trim(name)) > 0),
                price_toman INTEGER NOT NULL CHECK (price_toman >= 0),
                is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                updated_at TEXT NOT NULL,
                UNIQUE(duration_months, name)
            );

            -- ۱۰. جدول سفارش‌های خرید اشتراک V2Ray (اسنپ‌شات فاکتور، رسید و وضعیت تحویل)
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE RESTRICT,
                plan_id INTEGER REFERENCES subscription_plans(id) ON DELETE SET NULL,
                service_name TEXT NOT NULL CHECK (
                    length(service_name) BETWEEN 1 AND 10
                    AND service_name NOT GLOB '*[^A-Za-z0-9]*'
                ),
                duration_months INTEGER NOT NULL CHECK (duration_months IN (1, 2, 3)),
                plan_name TEXT NOT NULL CHECK (length(trim(plan_name)) > 0),
                price_toman INTEGER NOT NULL CHECK (price_toman >= 0),
                status TEXT NOT NULL DEFAULT 'awaiting_receipt'
                    CHECK (status IN ('awaiting_receipt', 'pending_review', 'approved', 'rejected', 'canceled', 'expired')),
                receipt_chat_id INTEGER,
                receipt_message_id INTEGER,
                receipt_type TEXT
                    CHECK (receipt_type IS NULL OR receipt_type IN ('photo', 'document', 'text')),
                receipt_text TEXT,
                rejection_reason TEXT,
                handled_by INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                CHECK (
                    status != 'pending_review'
                    OR (
                        receipt_type IS NOT NULL
                        AND (
                            (receipt_type = 'text' AND receipt_text IS NOT NULL AND length(trim(receipt_text)) > 0)
                            OR (receipt_type IN ('photo', 'document') AND receipt_chat_id IS NOT NULL AND receipt_message_id IS NOT NULL)
                        )
                    )
                )
            );

            -- ۱۱. جدول تنظیمات پویای ربات (شماره کارت‌ها و فلگ‌های داخلی)
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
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

            -- ایندکس‌های بخش خرید اشتراک و مدیریت سفارش‌ها
            CREATE INDEX IF NOT EXISTS idx_plans_duration_active
                ON subscription_plans(duration_months, is_active, price_toman ASC);
            CREATE INDEX IF NOT EXISTS idx_orders_status_created
                ON orders(status, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_orders_user_status
                ON orders(user_id, status);
            CREATE INDEX IF NOT EXISTS idx_orders_status_expires
                ON orders(status, expires_at);
            """
        )
        await _migrate_database(conn)
        await _seed_subscription_defaults(conn)
        await conn.commit()
    except Exception:
        try:
            await conn.rollback()
        except Exception:
            pass
        raise
    finally:
        await conn.close()

        