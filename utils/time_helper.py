from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from config import TIMEZONE, DATA_EXPIRY_DAYS, CONFIG_EXPIRY_DAYS

# بارگذاری ایمن منطقه زمانی تهران (با پشتیبان +03:30 در صورت نبود tzdata)
try:
    TEHRAN_TZ = ZoneInfo(TIMEZONE)
except ZoneInfoNotFoundError:
    TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30), name="Asia/Tehran")


def now_tehran() -> datetime:
    """برگرداندن آبجکت زمان فعلی دقیقاً به وقت تهران"""
    return datetime.now(TEHRAN_TZ)


def now_tehran_str() -> str:
    """
    تبدیل زمان فعلی تهران به فرمت استاندارد ISO با دقت ثانیه.
    ثابت بودن طول رشته (timespec='seconds') باعث می‌شود مقایسه زمانی در SQLite بدون خطا انجام شود.
    """
    return now_tehran().isoformat(timespec="seconds")


def expiry_threshold_str(days: int = DATA_EXPIRY_DAYS) -> str:
    """
    محاسبه مرز زمانی انقضا به وقت تهران (پیش‌فرض: ۷ روز برای کدهای تخفیف).
    هر رکوردی که created_at آن از این رشته کوچک‌تر باشد، منقضی محسوب می‌شود.
    """
    safe_days = max(1, int(days))
    threshold = now_tehran() - timedelta(days=safe_days)
    return threshold.isoformat(timespec="seconds")


def config_expiry_threshold_str() -> str:
    """محاسبه مرز زمانی انقضای ۵ روزه مخصوص کانفیگ‌ها به وقت تهران"""
    return expiry_threshold_str(CONFIG_EXPIRY_DAYS)


def format_tehran_for_user(iso_str: str) -> str:
    """تبدیل رشته ISO ذخیره شده در دیتابیس به فرمت خوانا برای نمایش در پنل ادمین"""
    if not iso_str:
        return "نامشخص"
    try:
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TEHRAN_TZ)
        else:
            dt = dt.astimezone(TEHRAN_TZ)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return str(iso_str)

    