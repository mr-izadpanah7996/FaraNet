import math
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder


def _truncate_label(text: str, max_len: int = 28) -> str:
    """کوتاه‌سازی ایمن عنوان دکمه برای جلوگیری از بریده شدن متن روی صفحه‌نمایش موبایل"""
    clean = (text or "").strip()
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1] + "…"


def get_admin_panel_keyboard() -> InlineKeyboardMarkup:
    """منوی اصلی شیشه‌ای پنل مدیریت ادمین"""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="📊 آمار ربات و لینک‌های دعوت", callback_data="admin:stats"),
    )
    builder.row(
        InlineKeyboardButton(text="📡 مدیریت کانال‌های منبع", callback_data="admin:sources:0"),
        InlineKeyboardButton(text="🔒 مدیریت قفل اسپانسر", callback_data="admin:sponsors:0"),
    )
    builder.row(
        InlineKeyboardButton(text="⚡ شارژ کانفیگ اضطراری", callback_data="admin:add_emergency"),
        InlineKeyboardButton(text="📨 ارسال پیام همگانی", callback_data="admin:broadcast"),
    )
    return builder.as_markup()


def get_source_channels_keyboard(
    channels: list[dict],
    page: int = 0,
    per_page: int = 8,
) -> InlineKeyboardMarkup:
    """نمایش صفحه‌بندی‌شده کانال‌های منبع همراه با دکمه حذف و افزودن کانال جدید"""
    builder = InlineKeyboardBuilder()
    type_labels = {"proxy": "پروکسی", "config": "کانفیگ", "discount": "تخفیف"}

    total = len(channels)
    total_pages = max(1, math.ceil(total / per_page))
    page = max(0, min(page, total_pages - 1))
    slice_items = channels[page * per_page : (page + 1) * per_page]

    for ch in slice_items:
        t_label = type_labels.get(ch["channel_type"], ch["channel_type"])
        short_id = _truncate_label(ch["channel_identifier"], max_len=20)
        builder.row(
            InlineKeyboardButton(
                text=f"🗑 {short_id} ({t_label})",
                callback_data=f"admin:confirm_del_src:{ch['id']}",
            )
        )

    nav_buttons: list[InlineKeyboardButton] = []
    if page > 0:
        nav_buttons.append(
            InlineKeyboardButton(text="⬅️ قبلی", callback_data=f"admin:sources:{page - 1}")
        )
    if total_pages > 1:
        nav_buttons.append(
            InlineKeyboardButton(text=f"📄 {page + 1}/{total_pages}", callback_data="noop")
        )
    if page + 1 < total_pages:
        nav_buttons.append(
            InlineKeyboardButton(text="بعدی ➡️", callback_data=f"admin:sources:{page + 1}")
        )
    if nav_buttons:
        builder.row(*nav_buttons)

    builder.row(
        InlineKeyboardButton(text="➕ افزودن کانال منبع جدید", callback_data="admin:add_src"),
    )
    builder.row(
        InlineKeyboardButton(text="🔙 بازگشت به پنل مدیریت", callback_data="admin:back"),
    )
    return builder.as_markup()


def get_confirm_delete_keyboard(confirm_callback: str, cancel_callback: str) -> InlineKeyboardMarkup:
    """کیبورد تایید دو مرحله‌ای برای جلوگیری از حذف تصادفی کانال‌ها"""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="✅ بله، حذف شود", callback_data=confirm_callback),
        InlineKeyboardButton(text="❌ انصراف", callback_data=cancel_callback),
    )
    return builder.as_markup()


def get_source_type_select_keyboard() -> InlineKeyboardMarkup:
    """انتخاب نوع محتوای کانال منبع هنگام افزودن توسط ادمین"""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="🛡 منبع پروکسی", callback_data="admin:src_type:proxy"),
        InlineKeyboardButton(text="🚀 منبع کانفیگ", callback_data="admin:src_type:config"),
    )
    builder.row(
        InlineKeyboardButton(text="🎁 منبع کد تخفیف", callback_data="admin:src_type:discount"),
    )
    builder.row(
        InlineKeyboardButton(text="🔙 بازگشت", callback_data="admin:sources:0"),
    )
    return builder.as_markup()


def get_sponsor_channels_keyboard(
    sponsors: list[dict],
    page: int = 0,
    per_page: int = 8,
) -> InlineKeyboardMarkup:
    """نمایش صفحه‌بندی‌شده کانال‌های اسپانسر همراه با دکمه حذف و افزودن کانال جدید"""
    builder = InlineKeyboardBuilder()

    total = len(sponsors)
    total_pages = max(1, math.ceil(total / per_page))
    page = max(0, min(page, total_pages - 1))
    slice_items = sponsors[page * per_page : (page + 1) * per_page]

    for sp in slice_items:
        short_title = _truncate_label(sp["title"], max_len=24)
        builder.row(
            InlineKeyboardButton(
                text=f"🗑 {short_title}",
                callback_data=f"admin:confirm_del_sp:{sp['id']}",
            )
        )

    nav_buttons: list[InlineKeyboardButton] = []
    if page > 0:
        nav_buttons.append(
            InlineKeyboardButton(text="⬅️ قبلی", callback_data=f"admin:sponsors:{page - 1}")
        )
    if total_pages > 1:
        nav_buttons.append(
            InlineKeyboardButton(text=f"📄 {page + 1}/{total_pages}", callback_data="noop")
        )
    if page + 1 < total_pages:
        nav_buttons.append(
            InlineKeyboardButton(text="بعدی ➡️", callback_data=f"admin:sponsors:{page + 1}")
        )
    if nav_buttons:
        builder.row(*nav_buttons)

    builder.row(
        InlineKeyboardButton(text="➕ افزودن کانال اسپانسر جدید", callback_data="admin:add_sp"),
    )
    builder.row(
        InlineKeyboardButton(text="🔙 بازگشت به پنل مدیریت", callback_data="admin:back"),
    )
    return builder.as_markup()


def get_broadcast_confirm_keyboard() -> InlineKeyboardMarkup:
    """دکمه‌های تایید نهایی یا لغو پیش از ارسال پیام همگانی به تمام کاربران"""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="✅ تایید و ارسال همگانی", callback_data="admin:broadcast_confirm"),
        InlineKeyboardButton(text="❌ لغو ارسال", callback_data="admin:back"),
    )
    return builder.as_markup()


def get_back_to_admin_keyboard() -> InlineKeyboardMarkup:
    """دکمه بازگشت سریع به منوی اصلی پنل مدیریت"""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="🔙 بازگشت به پنل مدیریت", callback_data="admin:back"),
    )
    return builder.as_markup()

