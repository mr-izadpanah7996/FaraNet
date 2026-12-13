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
DATA_EXPIRY_DAYS: int = 14        # انقضای ۱۴ روزه داده‌ها به وقت تهران
PING_INTERVAL_HOURS: int = 2      # پینگ‌گیری دوره‌ای هر ۲ ساعت
MAX_FAILED_PINGS: int = 3         # حذف پس از ۳ تست ناموفق متوالی (۶ ساعت)
PROXIES_PER_PAGE: int = 20        # ۲۰ پروکسی در هر صفحه (۱۰ چپ، ۱۰ راست)
CONFIGS_PER_PAGE: int = 4         # ۴ کانفیگ در هر پیام

# تنظیمات تخمین پینگ واقعی از مبدا ایران و تشخیص موقعیت سرور
PING_CALIBRATION_ENABLED: bool = True
GEOIP_BATCH_URL: str = "http://ip-api.com/batch?fields=status,countryCode,query"

