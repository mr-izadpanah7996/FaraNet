import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _get_env_str(key: str, default: str = "") -> str:
    """خواندن رشته از .env و حذف فاصله‌های ناخواسته ابتدا و انتها"""
    val = os.getenv(key)
    return val.strip() if val is not None else default


def _get_env_int(key: str, default: int = 0) -> int:
    """خواندن عدد صحیح از .env بدون کرش کردن در صورت خالی بودن یا متن اشتباه"""
    val = _get_env_str(key)
    return int(val) if val.isdigit() else default


# اطلاعات اتصال از فایل .env
BOT_TOKEN: str = _get_env_str("BOT_TOKEN")
API_ID: int = _get_env_int("API_ID", 0)
API_HASH: str = _get_env_str("API_HASH")
STRING_SESSION: str = _get_env_str("STRING_SESSION")

# آیدی عددی ادمین‌ها
ADMIN_IDS: list[int] = [
    int(admin_id.strip())
    for admin_id in _get_env_str("ADMIN_IDS").split(",")
    if admin_id.strip().isdigit()
]

SUPPORT_USERNAME: str = _get_env_str("SUPPORT_USERNAME").lstrip("@")

# اعتبارسنجی مقادیر حیاتی در زمان بارگذاری
if not BOT_TOKEN:
    raise ValueError("خطا در config.py: مقدار BOT_TOKEN در فایل .env تنظیم نشده است!")
if not API_ID or not API_HASH:
    raise ValueError("خطا در config.py: مقادیر API_ID یا API_HASH در فایل .env نامعتبر هستند!")
if not STRING_SESSION:
    raise ValueError("خطا در config.py: مقدار STRING_SESSION در فایل .env خالی است!")

# مسیر پوشه داده و فایل دیتابیس
DATA_DIR: Path = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH: Path = DATA_DIR / "bot.db"

# ثابت‌های قرارداد پروژه
TIMEZONE: str = "Asia/Tehran"
REFERRAL_TARGET: int = 3          # تعداد دعوت لازم برای دریافت ۱ کانفیگ اضطراری
CONFIG_EXPIRY_DAYS: int = 5       # انقضای ۵ روزه برای کانفیگ‌ها
ORDER_EXPIRY_DAYS: int = 7        # انقضای ۷ روزه برای سفارش‌های رهاشده و وضعیت‌های FSM
FSM_STATE_TTL_SECONDS: int = ORDER_EXPIRY_DAYS * 24 * 60 * 60  # ماندگاری وضعیت FSM در رم (۷ روز)
SERVICE_NAME_MAX_LEN: int = 10    # حداکثر طول اسم سرویس (حروف و اعداد انگلیسی)
PING_INTERVAL_MINUTES: int = 45   # تست سلامت دوره‌ای کانفیگ‌ها و پروکسی‌ها هر ۴۵ دقیقه
CLOUDFLARE_INTERVAL_HOURS: int = 2  # به‌روزرسانی آی‌پی‌های تمیز کلودفلر هر ۲ ساعت
DNS_INTERVAL_HOURS: int = 6       # به‌روزرسانی لیست DNSها از منابع گیت‌هاب هر ۶ ساعت
MAX_FAILED_PINGS: int = 3         # حذف پس از ۳ تست ناموفق متوالی
PROXIES_PER_PAGE: int = 20        # ۲۰ پروکسی در هر صفحه (۱۰ چپ، ۱۰ راست)
CONFIGS_PER_PAGE: int = 4         # ۴ کانفیگ در هر پیام

# محدوده آفست ثابت برای تخمین منطقی‌تر پینگ کانفیگ‌ها در ایران (بر اساس URI کانفیگ)
CONFIG_PING_OFFSET_MIN: int = 100
CONFIG_PING_OFFSET_MAX: int = 600

# تنظیمات تست واقعی اتصال با Xray-core و تشخیص موقعیت سرور (GeoIP)
XRAY_BIN_PATH: str = _get_env_str("XRAY_BIN_PATH", "/usr/local/bin/xray")
XRAY_TEST_URL: str = "http://cp.cloudflare.com/generate_204"
XRAY_TEST_TIMEOUT: float = 5.0
XRAY_BATCH_SIZE: int = 25
GEOIP_BATCH_URL: str = "http://ip-api.com/batch?fields=status,countryCode,query"

