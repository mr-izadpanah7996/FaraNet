import math
from urllib.parse import quote
from aiogram.types import (
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from aiogram.utils.keyboard import ReplyKeyboardBuilder, InlineKeyboardBuilder


def _normalize_telegram_url(raw_link: str) -> str:
    """
    تبدیل ایمن هر فرمت لینک یا آیدی تلگرام (@channel, t.me/..., https://t.me/...)
    به URL استاندارد و معتبر برای دکمه‌های شیشه‌ای جهت جلوگیری از خطای BUTTON_URL_INVALID.
    """
    link = (raw_link or "").strip()
    if not link:
        return "https://t.me"
    if link.startswith(("http://", "https://", "tg://")):
        return link
    if link.startswith("@"):
        return f"https://t.me/{link[1:]}"
    if link.startswith("t.me/") or link.startswith("telegram.me/"):
        return f"https://{link}"
    return f"https://t.me/{link.lstrip('/')}"


def get_main_menu_keyboard(is_admin: bool = False) -> ReplyKeyboardMarkup:
    """منوی اصلی ربات برای کاربران (با نمایش دکمه پنل مدیریت فقط برای ادمین‌ها)"""
    builder = ReplyKeyboardBuilder()
    builder.row(
        KeyboardButton(text="🛡 دریافت پروکسی"),
        KeyboardButton(text="🚀 دریافت کانفیگ"),
    )
    builder.row(
        KeyboardButton(text="🌐 آی‌پی کلودفلر"),
        KeyboardButton(text="🔎 DNS یاب"),
    )
    builder.row(
        KeyboardButton(text="👥 زیرمجموعه‌گیری و کانفیگ ویژه"),
        KeyboardButton(text="💎 حساب کاربری و VIP"),
    )
    builder.row(
        KeyboardButton(text="💬 پشتیبانی"),
    )
    if is_admin:
        builder.row(KeyboardButton(text="⚙️ پنل مدیریت"))

    return builder.as_markup(resize_keyboard=True)


def get_cancel_keyboard() -> ReplyKeyboardMarkup:
    """دکمه انصراف از عملیات جاری"""
    builder = ReplyKeyboardBuilder()
    builder.row(KeyboardButton(text="❌ انصراف"))
    return builder.as_markup(resize_keyboard=True)


def get_sponsor_join_keyboard(sponsors: list[dict]) -> InlineKeyboardMarkup:
    """نمایش دکمه‌های کانال‌های اسپانسر با لینک نرمال‌شده + دکمه بررسی عضویت"""
    builder = InlineKeyboardBuilder()
    for sp in sponsors:
        safe_url = _normalize_telegram_url(sp["invite_link"])
        builder.row(
            InlineKeyboardButton(
                text=f"📢 {sp['title']}",
                url=safe_url,
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="✅ عضو شدم | بررسی مجدد",
            callback_data="check_sponsor_sub",
        )
    )
    return builder.as_markup()


def get_proxies_inline_keyboard(
    proxies: list[dict],
    page: int,
    total_count: int,
    per_page: int = 20,
) -> InlineKeyboardMarkup:
    """
    چیدمان ۲۰ پروکسی در ۲ ستون (۱۰ دکمه چپ، ۱۰ دکمه راست) با عنوان یکدست «اتصال به پروکسی»
    همراه با نشانگر صفحه و دکمه‌های صفحه قبل و بعد.
    """
    builder = InlineKeyboardBuilder()
    safe_per_page = max(1, per_page)

    proxy_buttons = [
        InlineKeyboardButton(
            text="اتصال به پروکسی",
            url=_normalize_telegram_url(p["url"]),
        )
        for p in proxies
    ]

    # چیدمان ۲ ستونی (تا ۱۰ ردیف ۲ تایی = ۲۰ پروکسی)
    for i in range(0, len(proxy_buttons), 2):
        builder.row(*proxy_buttons[i : i + 2])

    total_pages = max(1, math.ceil(total_count / safe_per_page))
    nav_buttons: list[InlineKeyboardButton] = []

    if page > 0:
        nav_buttons.append(
            InlineKeyboardButton(text="⬅️ صفحه قبل", callback_data=f"proxies_page:{page - 1}")
        )
    if total_pages > 1:
        nav_buttons.append(
            InlineKeyboardButton(text=f"📄 {page + 1} / {total_pages}", callback_data="noop")
        )
    if (page + 1) * safe_per_page < total_count:
        nav_buttons.append(
            InlineKeyboardButton(text="صفحه بعد ➡️", callback_data=f"proxies_page:{page + 1}")
        )

    if nav_buttons:
        builder.row(*nav_buttons)

    return builder.as_markup()


def get_pagination_keyboard(
    prefix: str,
    page: int,
    total_count: int,
    per_page: int,
) -> InlineKeyboardMarkup:
    """دکمه‌های ناوبری صفحه قبل و بعد همراه با شماره‌گذار صفحه برای کانفیگ‌ها و سایر بخش‌ها"""
    builder = InlineKeyboardBuilder()
    safe_per_page = max(1, per_page)
    total_pages = max(1, math.ceil(total_count / safe_per_page))
    nav_buttons: list[InlineKeyboardButton] = []

    if page > 0:
        nav_buttons.append(
            InlineKeyboardButton(text="⬅️ صفحه قبل", callback_data=f"{prefix}:{page - 1}")
        )
    if total_pages > 1:
        nav_buttons.append(
            InlineKeyboardButton(text=f"📄 {page + 1} / {total_pages}", callback_data="noop")
        )
    if (page + 1) * safe_per_page < total_count:
        nav_buttons.append(
            InlineKeyboardButton(text="صفحه بعد ➡️", callback_data=f"{prefix}:{page + 1}")
        )

    if nav_buttons:
        builder.row(*nav_buttons)

    return builder.as_markup()


def get_cloudflare_operators_keyboard() -> InlineKeyboardMarkup:
    """انتخاب اپراتور ایران برای دریافت آی‌پی تمیز کلودفلر"""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="📱 همراه اول (MCI)", callback_data="cf_op:mci"),
        InlineKeyboardButton(text="🟡 ایرانسل (Irancell)", callback_data="cf_op:irancell"),
    )
    builder.row(
        InlineKeyboardButton(text="☎️ مخابرات (Mokhaberat)", callback_data="cf_op:mokhaberat"),
    )
    return builder.as_markup()


def get_dns_categories_keyboard() -> InlineKeyboardMarkup:
    """انتخاب دسته‌بندی برای دریافت سرورهای DNS"""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="🛡 رفع تحریم", callback_data="dns_cat:anti_sanction"),
        InlineKeyboardButton(text="🎮 گیمینگ", callback_data="dns_cat:gaming"),
    )
    builder.row(
        InlineKeyboardButton(text="🌐 عمومی و ضدتبلیغ", callback_data="dns_cat:general"),
    )
    return builder.as_markup()


def get_referral_keyboard(invite_link: str) -> InlineKeyboardMarkup:
    """
    دکمه‌های بخش زیرمجموعه‌گیری:
    اشتراک‌گذاری استاندارد تلگرام (بدون نیاز به فعال‌سازی Inline Mode در BotFather)
    + دریافت کانفیگ اضطراری
    """
    safe_invite = _normalize_telegram_url(invite_link)
    promo_text = (
        "🚀 پروکسی پرسرعت تلگرام، کانفیگ رایگان V2Ray و آی‌پی تمیز کلودفلر بدون قطعی!\n"
        "همین الان رایگان دریافت کن 👇"
    )
    share_url = f"https://t.me/share/url?url={quote(safe_invite)}&text={quote(promo_text)}"

    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="📤 ارسال لینک دعوت به دوستان",
            url=share_url,
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⚡ دریافت کانفیگ اضطراری (جایزه دعوت)",
            callback_data="claim_emergency_config",
        )
    )
    return builder.as_markup()


def get_vip_keyboard(support_username: str) -> InlineKeyboardMarkup:
    """دکمه‌های بخش حساب کاربری، اشتراک VIP و ارتباط مستقیم با پشتیبانی"""
    safe_support_url = _normalize_telegram_url(support_username)
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="💬 ارتباط مستقیم با پشتیبانی / خرید VIP",
            url=safe_support_url,
        )
    )
    return builder.as_markup()

