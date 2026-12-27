import math
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

_DURATION_LABELS: dict[int, str] = {
    1: "۱ ماهه",
    2: "۲ ماهه",
    3: "۳ ماهه",
}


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
        InlineKeyboardButton(text="🧾 سفارش‌های در انتظار", callback_data="adm_ord:list:0"),
        InlineKeyboardButton(text="💰 تعرفه‌ها و شماره کارت", callback_data="adm_shop:menu"),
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
    type_labels = {"proxy": "پروکسی", "config": "کانفیگ"}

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
    """کیبورد تایید دو مرحله‌ای برای جلوگیری از حذف تصادفی کانال‌ها یا تعرفه‌ها"""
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


# ==================== کیبوردهای بخش مدیریت سفارش‌ها، تعرفه‌ها و کارت ====================

def get_order_review_keyboard(
    order_id: int,
    back_page: int | None = None,
) -> InlineKeyboardMarkup:
    """دکمه‌های تایید و تحویل سرویس یا رد سفارش (متصل به شناسه یکتای هر سفارش)"""
    safe_order_id = int(order_id)
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=f"✅ تایید و ارسال سرویس (#{safe_order_id})",
            callback_data=f"adm_ord:deliver:{safe_order_id}",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text=f"❌ رد سفارش (#{safe_order_id})",
            callback_data=f"adm_ord:reject:{safe_order_id}",
        )
    )
    if back_page is not None:
        safe_page = max(0, int(back_page))
        builder.row(
            InlineKeyboardButton(
                text="🔙 بازگشت به لیست سفارش‌ها",
                callback_data=f"adm_ord:list:{safe_page}",
            )
        )
    return builder.as_markup()


def get_pending_orders_keyboard(
    orders: list[dict],
    page: int = 0,
    total_count: int = 0,
    per_page: int = 8,
) -> InlineKeyboardMarkup:
    """لیست صفحه‌بندی‌شده سفارش‌های در انتظار بررسی ادمین"""
    builder = InlineKeyboardBuilder()
    safe_per_page = max(1, int(per_page))
    safe_total = max(0, int(total_count))
    total_pages = max(1, math.ceil(safe_total / safe_per_page))
    safe_page = max(0, min(int(page), total_pages - 1))

    for order in orders:
        raw_id = order.get("id")
        if raw_id is None:
            continue
        oid = int(raw_id)
        service_name = _truncate_label(str(order.get("service_name") or "-"), max_len=12)
        duration = int(order.get("duration_months") or 0)
        price_toman = int(order.get("price_toman") or 0)
        builder.row(
            InlineKeyboardButton(
                text=f"#{oid} | {service_name} ({duration}م) — {price_toman:,}ت",
                callback_data=f"adm_ord:view:{oid}:{safe_page}",
            )
        )

    nav_buttons: list[InlineKeyboardButton] = []
    if safe_page > 0:
        nav_buttons.append(
            InlineKeyboardButton(text="⬅️ قبلی", callback_data=f"adm_ord:list:{safe_page - 1}")
        )
    if total_pages > 1:
        nav_buttons.append(
            InlineKeyboardButton(text=f"📄 {safe_page + 1}/{total_pages}", callback_data="noop")
        )
    if (safe_page + 1) * safe_per_page < safe_total:
        nav_buttons.append(
            InlineKeyboardButton(text="بعدی ➡️", callback_data=f"adm_ord:list:{safe_page + 1}")
        )
    if nav_buttons:
        builder.row(*nav_buttons)

    builder.row(
        InlineKeyboardButton(text="🔄 بروزرسانی لیست", callback_data=f"adm_ord:list:{safe_page}"),
    )
    builder.row(
        InlineKeyboardButton(text="🔙 بازگشت به پنل مدیریت", callback_data="admin:back"),
    )
    return builder.as_markup()


def get_cancel_inline_keyboard(
    callback_data: str = "adm_ord:cancel_fsm",
    text: str = "❌ انصراف از عملیات",
) -> InlineKeyboardMarkup:
    """دکمه شیشه‌ای انصراف از مرحله جاری پنل مدیریت"""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text=text, callback_data=callback_data),
    )
    return builder.as_markup()


def get_shop_management_keyboard() -> InlineKeyboardMarkup:
    """منوی مدیریت پویای تعرفه‌های اشتراک و شماره کارت‌های واریز"""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="📅 ۱ ماهه", callback_data="adm_shop:durs:1"),
        InlineKeyboardButton(text="📅 ۲ ماهه", callback_data="adm_shop:durs:2"),
        InlineKeyboardButton(text="📅 ۳ ماهه", callback_data="adm_shop:durs:3"),
    )
    builder.row(
        InlineKeyboardButton(text="➕ افزودن تعرفه جدید", callback_data="adm_shop:add_plan"),
    )
    builder.row(
        InlineKeyboardButton(text="💳 ویرایش شماره کارت‌ها", callback_data="adm_shop:edit_cards"),
    )
    builder.row(
        InlineKeyboardButton(text="🔙 بازگشت به پنل مدیریت", callback_data="admin:back"),
    )
    return builder.as_markup()


def get_admin_plans_keyboard(
    plans: list[dict],
    duration_months: int,
) -> InlineKeyboardMarkup:
    """نمایش تمام پلن‌های یک دوره (فعال و غیرفعال) برای ویرایش یا حذف توسط ادمین"""
    builder = InlineKeyboardBuilder()
    safe_duration = int(duration_months)
    dur_label = _DURATION_LABELS.get(safe_duration, f"{safe_duration} ماهه")

    for plan in plans:
        raw_id = plan.get("id")
        if raw_id is None:
            continue
        status_icon = "✅" if int(plan.get("is_active") or 0) == 1 else "⏸"
        clean_name = " ".join(str(plan.get("name") or "پلن").split())
        short_name = _truncate_label(clean_name, max_len=24)
        price_toman = int(plan.get("price_toman") or 0)
        builder.row(
            InlineKeyboardButton(
                text=f"{status_icon} {short_name} — {price_toman:,} تومان",
                callback_data=f"adm_shop:plan:{int(raw_id)}",
            )
        )

    builder.row(
        InlineKeyboardButton(
            text=f"➕ افزودن پلن {dur_label} جدید",
            callback_data=f"adm_shop:add_plan:{safe_duration}",
        )
    )
    builder.row(
        InlineKeyboardButton(text="🔙 بازگشت به مدیریت تعرفه‌ها", callback_data="adm_shop:menu"),
    )
    return builder.as_markup()


def get_admin_plan_actions_keyboard(
    plan_id: int,
    duration_months: int,
    is_active: bool,
) -> InlineKeyboardMarkup:
    """دکمه‌های ویرایش قیمت، ویرایش نام، تغییر وضعیت و حذف یک تعرفه"""
    safe_plan_id = int(plan_id)
    safe_duration = int(duration_months)
    dur_label = _DURATION_LABELS.get(safe_duration, f"{safe_duration} ماهه")
    toggle_text = "⏸ غیرفعال کردن پلن" if is_active else "✅ فعال کردن پلن"

    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="💵 تغییر قیمت", callback_data=f"adm_shop:edit_price:{safe_plan_id}"),
        InlineKeyboardButton(text="✏️ تغییر نام", callback_data=f"adm_shop:edit_name:{safe_plan_id}"),
    )
    builder.row(
        InlineKeyboardButton(text=toggle_text, callback_data=f"adm_shop:toggle:{safe_plan_id}"),
    )
    builder.row(
        InlineKeyboardButton(text="🗑 حذف پلن", callback_data=f"adm_shop:confirm_del:{safe_plan_id}"),
    )
    builder.row(
        InlineKeyboardButton(text=f"🔙 بازگشت به پلن‌های {dur_label}", callback_data=f"adm_shop:durs:{safe_duration}"),
    )
    return builder.as_markup()


def get_new_plan_duration_keyboard() -> InlineKeyboardMarkup:
    """انتخاب مدت‌زمان هنگام تعریف تعرفه جدید"""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="📅 ۱ ماهه", callback_data="adm_shop:new_dur:1"),
        InlineKeyboardButton(text="📅 ۲ ماهه", callback_data="adm_shop:new_dur:2"),
        InlineKeyboardButton(text="📅 ۳ ماهه", callback_data="adm_shop:new_dur:3"),
    )
    builder.row(
        InlineKeyboardButton(text="🔙 بازگشت", callback_data="adm_shop:menu"),
    )
    return builder.as_markup()

