import html
import logging
import math
import re
import time
from typing import Optional

from aiogram import Router, F, Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from config import ADMIN_IDS
from database.repositories import (
    get_pending_orders,
    get_order,
    approve_order,
    revert_order_to_pending,
    reject_order,
    get_payment_cards_text,
    set_payment_cards_text,
    get_subscription_plans,
    get_subscription_plan,
    create_subscription_plan,
    update_subscription_plan_price,
    update_subscription_plan_name,
    toggle_subscription_plan_active,
    delete_subscription_plan,
)
from bot.states import AdminOrderStates
from bot.keyboards.user_kb import get_main_menu_keyboard, get_cancel_keyboard
from bot.keyboards.admin_kb import (
    get_admin_panel_keyboard,
    get_order_review_keyboard,
    get_pending_orders_keyboard,
    get_cancel_inline_keyboard,
    get_shop_management_keyboard,
    get_admin_plans_keyboard,
    get_admin_plan_actions_keyboard,
    get_new_plan_duration_keyboard,
    get_confirm_delete_keyboard,
)

logger = logging.getLogger(__name__)
router = Router(name="orders_router")

# قفل امنیتی کل روتر روی آیدی‌های ادمین در چت خصوصی
router.message.filter(F.chat.type == "private", F.from_user.id.in_(ADMIN_IDS))
router.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))

PENDING_ORDERS_PER_PAGE = 8
MAX_PLAN_NAME_LEN = 40
MAX_PRICE_TOMAN = 1_000_000_000
MAX_REJECTION_REASON_LEN = 1500
MAX_CARDS_TEXT_LEN = 3500

_DURATION_LABELS: dict[int, str] = {
    1: "۱ ماهه",
    2: "۲ ماهه",
    3: "۳ ماهه",
}

_ORDER_STATUS_LABELS: dict[str, str] = {
    "awaiting_receipt": "🕒 منتظر ارسال رسید",
    "pending_review": "⏳ در انتظار بررسی ادمین",
    "approved": "✅ تایید و تحویل‌شده",
    "rejected": "❌ ردشده",
    "canceled": "🚫 لغوشده توسط کاربر",
    "expired": "⌛ منقضی‌شده",
}

_RECEIPT_TYPE_LABELS: dict[str, str] = {
    "photo": "🖼 تصویر",
    "document": "📎 فایل (Document)",
    "text": "📝 متن",
}

_PERSIAN_ARABIC_DIGITS = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)

# مچ کردن شماره کارت ۱۶ رقمی با فاصله، تب یا خط‌تیره (بدون عبور از خط جدید)
_CARD_NUMBER_REGEX = re.compile(
    r"(?<!\d)(\d{4}[ \t-]?\d{4}[ \t-]?\d{4}[ \t-]?\d{4})(?!\d)"
)

# قفل‌های درون‌حافظه‌ای برای جلوگیری از Race Condition در تایید/رد هم‌زمان
_orders_in_flight: set[int] = set()
_admins_processing_order: set[int] = set()

# ثبت موقت آلبوم‌های ارسالی ادمین در مرحله تحویل سرویس
_processed_media_groups: dict[str, float] = {}
_MEDIA_GROUP_TTL_SECONDS = 60.0

MAIN_MENU_LABELS = frozenset({
    "🛡 دریافت پروکسی",
    "🚀 دریافت کانفیگ",
    "🌐 آی‌پی کلودفلر",
    "🔎 DNS یاب",
    "👥 زیرمجموعه‌گیری و کانفیگ ویژه",
    "🛒 خرید اشتراک V2Ray از ما",
    "💬 پشتیبانی",
    "⚙️ پنل مدیریت",
})


# ==============================================================================
# توابع کمکی اعتبارسنجی، قالب‌بندی و ارسال ایمن
# ==============================================================================

def _is_valid_int(val: object, positive: bool = False) -> bool:
    if isinstance(val, bool) or not isinstance(val, int):
        return False
    return val > 0 if positive else val != 0


def _parse_positive_int(raw_val: str) -> Optional[int]:
    if not raw_val or not raw_val.isascii() or not raw_val.isdigit():
        return None
    val = int(raw_val)
    return val if val > 0 else None


def _parse_non_negative_int(raw_val: str) -> Optional[int]:
    if not raw_val or not raw_val.isascii() or not raw_val.isdigit():
        return None
    return int(raw_val)


def _is_private_callback(callback: CallbackQuery) -> bool:
    if callback.message is None:
        return True
    chat = getattr(callback.message, "chat", None)
    return chat is None or chat.type == "private"


def _parse_price_toman(raw_text: str) -> Optional[int]:
    """
    پارس ایمن قیمت به تومان با پشتیبانی از ارقام فارسی/عربی و جداکننده‌های هزارگان.
    اعداد اعشاری، منفی یا بالاتر از سقف مجاز رد می‌شوند.
    """
    text = (raw_text or "").translate(_PERSIAN_ARABIC_DIGITS).strip()
    text = re.sub(r"[\s\u200c]*(?:تومان|تومن|ت)[\s\u200c]*$", "", text)
    text = (
        text.replace(",", "")
        .replace("،", "")
        .replace("٬", "")
        .replace("_", "")
        .replace(" ", "")
    )
    if not text or not text.isascii() or not text.isdigit():
        return None
    val = int(text)
    if val < 0 or val > MAX_PRICE_TOMAN:
        return None
    return val


def _normalize_plan_name(raw_text: str) -> str:
    return " ".join((raw_text or "").split())


def _format_duration_label(duration_months: int) -> str:
    return _DURATION_LABELS.get(duration_months, f"{duration_months} ماهه")


def _format_plan_title(duration_months: int, plan_name: str) -> str:
    dur_label = _format_duration_label(duration_months)
    clean_name = _normalize_plan_name(plan_name)
    if not clean_name:
        return dur_label
    normalized_name = clean_name.translate(_PERSIAN_ARABIC_DIGITS).replace(" ", "")
    if f"{duration_months}ماهه" in normalized_name:
        return clean_name
    return f"{dur_label} {clean_name}"


def _format_payment_cards_html(cards_text: str) -> str:
    escaped = html.escape((cards_text or "").strip())
    return _CARD_NUMBER_REGEX.sub(r"<code>\1</code>", escaped)


def _split_plain_text_for_html(raw_text: str, max_escaped_len: int = 3800) -> list[str]:
    """تقسیم متن خام به چند قطعه به‌طوری‌که خروجی html.escape از سقف تلگرام عبور نکند"""
    cleaned = raw_text or ""
    if not cleaned:
        return []

    chunks: list[str] = []
    current_lines: list[str] = []

    for line in cleaned.splitlines():
        candidate = "\n".join(current_lines + [line])
        if len(html.escape(candidate)) <= max_escaped_len:
            current_lines.append(line)
            continue

        if current_lines:
            chunks.append("\n".join(current_lines))
            current_lines = []

        if len(html.escape(line)) <= max_escaped_len:
            current_lines.append(line)
        else:
            buf: list[str] = []
            for ch in line:
                if len(html.escape("".join(buf) + ch)) > max_escaped_len:
                    chunks.append("".join(buf))
                    buf = [ch]
                else:
                    buf.append(ch)
            if buf:
                current_lines.append("".join(buf))

    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks


def _build_admin_order_summary_text(order: dict, include_review_hint: bool = True) -> str:
    order_id = int(order["id"])
    service_name = html.escape(str(order.get("service_name") or "-"))
    duration_months = int(order.get("duration_months") or 1)
    dur_label = _format_duration_label(duration_months)
    plan_title = html.escape(_format_plan_title(duration_months, str(order.get("plan_name") or "")))
    price_toman = int(order.get("price_toman") or 0)
    status = str(order.get("status") or "")
    status_label = _ORDER_STATUS_LABELS.get(status, html.escape(status))

    full_name = html.escape(str(order.get("user_full_name") or "بدون نام").strip())
    raw_username = order.get("user_username")
    username_str = f"@{html.escape(str(raw_username).lstrip('@'))}" if raw_username else "ندارد"
    user_id = int(order["user_id"])
    receipt_type_fa = _RECEIPT_TYPE_LABELS.get(str(order.get("receipt_type") or ""), "ثبت‌نشده")
    created_at = html.escape(str(order.get("created_at") or "-"))

    lines = [
        f"🧾 <b>مشخصات سفارش #{order_id}</b>\n",
        f"📌 وضعیت: <b>{status_label}</b>",
        f"🏷 اسم سرویس: <code>{service_name}</code>",
        f"⏳ مدت زمان سرویس: <b>{dur_label}</b>",
        f"📦 نوع پلن: <b>{plan_title}</b>",
        f"💵 قیمت: <b>{price_toman:,} تومان</b>",
        "────────────────────",
        f"👤 خریدار: <b>{full_name}</b>",
        f"🆔 شناسه عددی: <code>{user_id}</code>",
        f"🔗 یوزرنیم: {username_str}",
        f"🧾 نوع رسید: <b>{receipt_type_fa}</b>",
        f"🕒 زمان ثبت: <code>{created_at}</code>",
    ]

    rejection_reason = order.get("rejection_reason")
    if status == "rejected" and rejection_reason:
        safe_reason = html.escape(str(rejection_reason).strip()[:800])
        lines.append(f"📝 دلیل رد: {safe_reason}")

    if status == "pending_review" and include_review_hint:
        lines.append("\n👇 پس از بررسی رسید، از دکمه‌های زیر استفاده کنید:")

    return "\n".join(lines)


def _order_status_alert(status: str) -> str:
    label = _ORDER_STATUS_LABELS.get(status, status)
    return f"ℹ️ این سفارش دیگر در صف انتظار نیست ({label})."


def _has_deliverable_content(message: Message) -> bool:
    return bool(
        message.text
        or message.caption
        or message.photo
        or message.voice
        or message.document
        or message.video
        or message.audio
        or message.video_note
        or message.animation
        or message.sticker
    )


def _prune_media_groups(now: float) -> None:
    if len(_processed_media_groups) > 500:
        expired_keys = [
            key for key, ts in _processed_media_groups.items()
            if (now - ts) >= _MEDIA_GROUP_TTL_SECONDS
        ]
        for key in expired_keys:
            _processed_media_groups.pop(key, None)


async def _abort_if_menu_button(message: Message, state: FSMContext) -> bool:
    if message.text and message.text.strip() in MAIN_MENU_LABELS:
        await state.clear()
        await message.answer(
            "🏠 عملیات جاری لغو شد. لطفاً مجدداً گزینه مورد نظر خود را از منو انتخاب کنید:",
            reply_markup=get_main_menu_keyboard(is_admin=True),
        )
        return True
    return False


async def _send_safe_message(
    callback: CallbackQuery,
    bot: Bot,
    text: str,
    reply_markup=None,
) -> Optional[Message]:
    if isinstance(callback.message, Message):
        return await callback.message.answer(
            text,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    if callback.from_user:
        return await bot.send_message(
            chat_id=callback.from_user.id,
            text=text,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    return None


async def _edit_or_send(
    callback: CallbackQuery,
    bot: Bot,
    text: str,
    reply_markup=None,
) -> None:
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(
                text,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                return
            logger.debug(f"عدم امکان ویرایش پیام در پنل سفارش‌ها: {e}")

    await _send_safe_message(callback=callback, bot=bot, text=text, reply_markup=reply_markup)


async def _remove_markup_safe(bot: Bot, message_or_chat: object, message_id: Optional[int] = None) -> None:
    if isinstance(message_or_chat, Message):
        try:
            await message_or_chat.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
    elif _is_valid_int(message_or_chat) and _is_valid_int(message_id, positive=True):
        try:
            await bot.edit_message_reply_markup(
                chat_id=int(message_or_chat),
                message_id=int(message_id),
                reply_markup=None,
            )
        except TelegramBadRequest:
            pass


async def _update_order_card_after_action(
    bot: Bot,
    order: dict,
    admin_id: int,
    chat_id: Optional[int],
    message_id: Optional[int],
    outcome_line: str,
) -> None:
    if not _is_valid_int(chat_id) or not _is_valid_int(message_id, positive=True):
        return

    updated_text = (
        _build_admin_order_summary_text(order, include_review_hint=False)
        + f"\n────────────────────\n{outcome_line}\n👮‍♂️ بررسی‌کننده: <code>{admin_id}</code>"
    )
    try:
        await bot.edit_message_text(
            chat_id=int(chat_id),
            message_id=int(message_id),
            text=updated_text,
            reply_markup=None,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest:
        await _remove_markup_safe(bot, int(chat_id), int(message_id))


async def _notify_other_admins(bot: Bot, actor_admin_id: int, text: str) -> None:
    """اطلاع‌رسانی کوتاه به سایر ادمین‌ها پس از تعیین تکلیف یک سفارش (فقط در صورت چند ادمین)"""
    if len(ADMIN_IDS) <= 1:
        return
    for other_id in ADMIN_IDS:
        if other_id == actor_admin_id:
            continue
        try:
            await bot.send_message(chat_id=other_id, text=text, disable_web_page_preview=True)
        except Exception as e:
            logger.debug(f"خطا در اطلاع‌رسانی سفارش به ادمین {other_id}: {e}")


async def _send_receipt_copy_to_admin(
    bot: Bot,
    admin_id: int,
    order: dict,
    reply_to_message_id: Optional[int] = None,
) -> None:
    """نمایش مجدد رسید واریزی ثبت‌شده یک سفارش برای ادمین"""
    order_id = int(order["id"])
    receipt_type = str(order.get("receipt_type") or "")
    receipt_header = f"🧾 <b>رسید واریزی سفارش #{order_id}</b>"

    try:
        if receipt_type == "text":
            raw_text = str(order.get("receipt_text") or "").strip()
            if not raw_text:
                await bot.send_message(
                    chat_id=admin_id,
                    text=f"⚠️ متن رسید سفارش <b>#{order_id}</b> یافت نشد.",
                    reply_to_message_id=reply_to_message_id,
                )
                return

            combined = f"{receipt_header}\n────────────────────\n{html.escape(raw_text)}"
            if len(combined) <= 4096:
                await bot.send_message(
                    chat_id=admin_id,
                    text=combined,
                    reply_to_message_id=reply_to_message_id,
                    disable_web_page_preview=True,
                )
            else:
                await bot.send_message(
                    chat_id=admin_id,
                    text=receipt_header,
                    reply_to_message_id=reply_to_message_id,
                )
                for chunk in _split_plain_text_for_html(raw_text, max_escaped_len=3800):
                    await bot.send_message(
                        chat_id=admin_id,
                        text=html.escape(chunk),
                        disable_web_page_preview=True,
                    )
        elif receipt_type in ("photo", "document"):
            src_chat_id = order.get("receipt_chat_id")
            src_msg_id = order.get("receipt_message_id")
            if not _is_valid_int(src_chat_id) or not _is_valid_int(src_msg_id, positive=True):
                await bot.send_message(
                    chat_id=admin_id,
                    text=f"⚠️ اطلاعات پیام رسید سفارش <b>#{order_id}</b> ناقص است.",
                    reply_to_message_id=reply_to_message_id,
                )
                return

            await bot.copy_message(
                chat_id=admin_id,
                from_chat_id=int(src_chat_id),
                message_id=int(src_msg_id),
                reply_to_message_id=reply_to_message_id,
            )
        else:
            await bot.send_message(
                chat_id=admin_id,
                text=f"ℹ️ برای سفارش <b>#{order_id}</b> هنوز رسیدی ثبت نشده است.",
                reply_to_message_id=reply_to_message_id,
            )
    except Exception as e:
        logger.warning(f"خطا در نمایش رسید سفارش #{order_id} برای ادمین {admin_id}: {e}")
        try:
            await bot.send_message(
                chat_id=admin_id,
                text=(
                    f"⚠️ امکان بازنمایی خودکار رسید سفارش <b>#{order_id}</b> وجود نداشت "
                    "(ممکن است پیام اصلی توسط کاربر حذف شده باشد)."
                ),
                reply_to_message_id=reply_to_message_id,
            )
        except Exception:
            pass


async def _show_shop_menu_message(target_message: Message) -> None:
    cards_text = await get_payment_cards_text()
    all_plans = await get_subscription_plans(active_only=False)

    counts = {1: 0, 2: 0, 3: 0}
    active_counts = {1: 0, 2: 0, 3: 0}
    for p in all_plans:
        dur = int(p.get("duration_months") or 0)
        if dur in counts:
            counts[dur] += 1
            if int(p.get("is_active") or 0) == 1:
                active_counts[dur] += 1

    card_status = "✅ تنظیم‌شده" if cards_text else "⚠️ تنظیم‌نشده (فروش متوقف است)"
    text = (
        "💰 <b>مدیریت تعرفه‌های اشتراک و شماره کارت‌ها</b>\n\n"
        f"• پلن‌های ۱ ماهه: <b>{active_counts[1]}</b> فعال از <b>{counts[1]}</b> کل\n"
        f"• پلن‌های ۲ ماهه: <b>{active_counts[2]}</b> فعال از <b>{counts[2]}</b> کل\n"
        f"• پلن‌های ۳ ماهه: <b>{active_counts[3]}</b> فعال از <b>{counts[3]}</b> کل\n"
        f"• وضعیت شماره کارت‌ها: <b>{card_status}</b>\n\n"
        "👇 بخش مورد نظر را برای ویرایش انتخاب کنید:"
    )
    await target_message.answer(text, reply_markup=get_shop_management_keyboard())


async def _build_shop_menu_text() -> str:
    cards_text = await get_payment_cards_text()
    all_plans = await get_subscription_plans(active_only=False)

    counts = {1: 0, 2: 0, 3: 0}
    active_counts = {1: 0, 2: 0, 3: 0}
    for p in all_plans:
        dur = int(p.get("duration_months") or 0)
        if dur in counts:
            counts[dur] += 1
            if int(p.get("is_active") or 0) == 1:
                active_counts[dur] += 1

    card_status = "✅ تنظیم‌شده" if cards_text else "⚠️ تنظیم‌نشده (فروش متوقف است)"
    return (
        "💰 <b>مدیریت تعرفه‌های اشتراک و شماره کارت‌ها</b>\n\n"
        f"• پلن‌های ۱ ماهه: <b>{active_counts[1]}</b> فعال از <b>{counts[1]}</b> کل\n"
        f"• پلن‌های ۲ ماهه: <b>{active_counts[2]}</b> فعال از <b>{counts[2]}</b> کل\n"
        f"• پلن‌های ۳ ماهه: <b>{active_counts[3]}</b> فعال از <b>{counts[3]}</b> کل\n"
        f"• وضعیت شماره کارت‌ها: <b>{card_status}</b>\n\n"
        "👇 بخش مورد نظر را برای ویرایش انتخاب کنید:"
    )


def _build_plan_detail_text(plan: dict) -> str:
    plan_id = int(plan["id"])
    duration = int(plan["duration_months"])
    dur_label = _format_duration_label(duration)
    name = html.escape(str(plan.get("name") or "-"))
    price = int(plan.get("price_toman") or 0)
    is_active = int(plan.get("is_active") or 0) == 1
    status_label = "✅ فعال (نمایش برای کاربران)" if is_active else "⏸ غیرفعال (مخفی از کاربران)"
    updated_at = html.escape(str(plan.get("updated_at") or "-"))

    return (
        f"📦 <b>مدیریت تعرفه #{plan_id}</b>\n\n"
        f"• مدت‌زمان: <b>{dur_label}</b>\n"
        f"• نام پلن: <b>{name}</b>\n"
        f"• قیمت: <b>{price:,} تومان</b>\n"
        f"• وضعیت: <b>{status_label}</b>\n"
        f"• آخرین ویرایش: <code>{updated_at}</code>\n\n"
        "👇 عملیات مورد نظر را انتخاب کنید:"
    )


# ==============================================================================
# ۱. لغو وضعیت FSM ادمین از طریق دکمه شیشه‌ای
# ==============================================================================

@router.callback_query(F.data == "adm_ord:cancel_fsm")
async def cancel_admin_order_fsm(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    if not _is_private_callback(callback):
        return

    await state.clear()
    await _remove_markup_safe(bot, callback.message)
    await callback.answer("✅ عملیات لغو شد.", show_alert=False)
    await _send_safe_message(
        callback=callback,
        bot=bot,
        text="🏠 عملیات لغو شد و به منوی اصلی بازگشتید.",
        reply_markup=get_main_menu_keyboard(is_admin=True),
    )


# ==============================================================================
# ۲. صف سفارش‌های در انتظار و مشاهده جزئیات هر سفارش
# ==============================================================================

@router.callback_query(F.data.startswith("adm_ord:list:"))
async def list_pending_orders(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    if not _is_private_callback(callback):
        return

    await state.clear()
    parts = (callback.data or "").split(":")
    raw_page = parts[2] if len(parts) >= 3 else "0"
    page = _parse_non_negative_int(raw_page)
    if page is None:
        page = 0

    orders, total = await get_pending_orders(
        offset=page * PENDING_ORDERS_PER_PAGE,
        limit=PENDING_ORDERS_PER_PAGE,
    )
    total_pages = max(1, math.ceil(total / PENDING_ORDERS_PER_PAGE))
    safe_page = max(0, min(page, total_pages - 1))
    if safe_page != page:
        orders, total = await get_pending_orders(
            offset=safe_page * PENDING_ORDERS_PER_PAGE,
            limit=PENDING_ORDERS_PER_PAGE,
        )

    if total == 0:
        text = (
            "🧾 <b>سفارش‌های در انتظار بررسی</b>\n\n"
            "✅ در حال حاضر هیچ سفارش منتظر بررسی وجود ندارد."
        )
    else:
        text = (
            "🧾 <b>سفارش‌های در انتظار بررسی</b>\n\n"
            f"📊 تعداد کل سفارش‌های منتظر: <b>{total}</b> سفارش (مرتب‌شده از قدیمی‌ترین به جدیدترین)\n"
            "👇 برای مشاهده مشخصات کامل و رسید، روی سفارش مورد نظر کلیک کنید:"
        )

    await _edit_or_send(
        callback=callback,
        bot=bot,
        text=text,
        reply_markup=get_pending_orders_keyboard(
            orders=orders,
            page=safe_page,
            total_count=total,
            per_page=PENDING_ORDERS_PER_PAGE,
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm_ord:view:"))
async def view_pending_order_detail(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    if not _is_private_callback(callback) or not callback.from_user:
        return

    await state.clear()
    parts = (callback.data or "").split(":")
    order_id = _parse_positive_int(parts[2]) if len(parts) >= 3 else None
    back_page = _parse_non_negative_int(parts[3]) if len(parts) >= 4 else 0
    if back_page is None:
        back_page = 0

    if order_id is None:
        await callback.answer("❌ شناسه سفارش نامعتبر است.", show_alert=True)
        return

    order = await get_order(order_id)
    if not order:
        await callback.answer("❌ سفارش مورد نظر یافت نشد.", show_alert=True)
        return

    is_pending = str(order.get("status") or "") == "pending_review"
    kb = (
        get_order_review_keyboard(order_id, back_page=back_page)
        if is_pending
        else get_cancel_inline_keyboard(
            callback_data=f"adm_ord:list:{back_page}",
            text="🔙 بازگشت به لیست سفارش‌ها",
        )
    )

    await callback.answer()
    info_msg = await _send_safe_message(
        callback=callback,
        bot=bot,
        text=_build_admin_order_summary_text(order, include_review_hint=is_pending),
        reply_markup=kb,
    )
    await _send_receipt_copy_to_admin(
        bot=bot,
        admin_id=callback.from_user.id,
        order=order,
        reply_to_message_id=info_msg.message_id if info_msg else None,
    )


# ==============================================================================
# ۳. تایید سفارش، قفل FSM روی همان order_id و تحویل مستقیم سرویس به کاربر
# ==============================================================================

@router.callback_query(F.data.startswith("adm_ord:deliver:"))
async def start_order_delivery(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    if not _is_private_callback(callback) or not callback.from_user:
        return

    parts = (callback.data or "").split(":")
    order_id = _parse_positive_int(parts[2]) if len(parts) >= 3 else None
    if order_id is None:
        await callback.answer("❌ شناسه سفارش نامعتبر است.", show_alert=True)
        return

    if order_id in _orders_in_flight:
        await callback.answer("⏳ این سفارش هم‌اکنون در حال پردازش است.", show_alert=True)
        return

    order = await get_order(order_id)
    if not order:
        await callback.answer("❌ سفارش یافت نشد.", show_alert=True)
        return

    status = str(order.get("status") or "")
    if status != "pending_review":
        await callback.answer(_order_status_alert(status), show_alert=True)
        await _remove_markup_safe(bot, callback.message)
        return

    state_data: dict[str, int] = {
        "order_id": order_id,
        "order_user_id": int(order["user_id"]),
    }
    if isinstance(callback.message, Message):
        state_data["order_msg_chat_id"] = callback.message.chat.id
        state_data["order_msg_id"] = callback.message.message_id

    await state.clear()
    await state.update_data(**state_data)
    await state.set_state(AdminOrderStates.waiting_for_service_delivery)
    await callback.answer()

    service_name = html.escape(str(order.get("service_name") or "-"))
    duration = int(order.get("duration_months") or 1)
    plan_title = html.escape(_format_plan_title(duration, str(order.get("plan_name") or "")))
    price_toman = int(order.get("price_toman") or 0)
    user_id = int(order["user_id"])

    prompt_text = (
        f"📤 <b>آماده ارسال سرویس برای سفارش #{order_id}</b>\n\n"
        f"🏷 اسم سرویس: <code>{service_name}</code>\n"
        f"📦 پلن: <b>{plan_title}</b> ({price_toman:,} تومان)\n"
        f"🆔 گیرنده: <code>{user_id}</code>\n"
        "────────────────────\n"
        "لطفاً الان پیام تحویل سرویس (<b>لینک سابکریشن</b>، <b>متن کانفیگ</b>، <b>عکس QR Code</b>، <b>ویس</b> یا <b>فایل</b>) را ارسال کنید.\n"
        "پیام شما مستقیماً فقط برای همین کاربر ارسال می‌شود و پس از آن این وضعیت بسته خواهد شد.\n\n"
        "<i>برای لغو بدون تغییر وضعیت سفارش، روی «❌ انصراف» بزنید:</i>"
    )
    try:
        await _send_safe_message(
            callback=callback,
            bot=bot,
            text=prompt_text,
            reply_markup=get_cancel_keyboard(),
        )
    except Exception:
        await state.clear()
        raise


@router.message(AdminOrderStates.waiting_for_service_delivery)
async def execute_order_delivery(
    message: Message,
    state: FSMContext,
    bot: Bot,
) -> None:
    if not message.from_user:
        return

    if await _abort_if_menu_button(message, state):
        return

    admin_id = message.from_user.id

    # جلوگیری از ارسال تصادفی پیام‌های بعدی یک آلبوم
    now_mono = time.monotonic()
    _prune_media_groups(now_mono)
    mg_key: Optional[str] = None
    if message.media_group_id:
        mg_key = f"{admin_id}:{message.media_group_id}"
        if mg_key in _processed_media_groups:
            return

    if not _has_deliverable_content(message):
        await message.answer(
            "⚠️ این نوع پیام قابل ارسال به‌عنوان سرویس نیست.\n"
            "لطفاً متن، لینک سابکریشن، عکس QR Code، ویس یا فایل ارسال کنید:"
        )
        return

    if message.text and message.text.strip().startswith("/"):
        await message.answer(
            "⚠️ دستورات ربات برای کاربر ارسال نمی‌شوند.\n"
            "لطفاً لینک سابکریشن، متن کانفیگ، عکس QR Code یا ویس را ارسال کنید یا «❌ انصراف» را بزنید:"
        )
        return

    data = await state.get_data()
    order_id = data.get("order_id")
    cached_user_id = data.get("order_user_id")
    order_msg_chat_id = data.get("order_msg_chat_id")
    order_msg_id = data.get("order_msg_id")

    if not _is_valid_int(order_id, positive=True):
        await state.clear()
        await message.answer(
            "⚠️ سفارش قفل‌شده یافت نشد. لطفاً مجدداً از دکمه تایید زیر سفارش استفاده کنید.",
            reply_markup=get_main_menu_keyboard(is_admin=True),
        )
        return

    if admin_id in _admins_processing_order or order_id in _orders_in_flight:
        await message.answer("⏳ سفارش قبلی شما هنوز در حال ارسال است؛ لطفاً چند لحظه صبر کنید.")
        return

    if mg_key:
        _processed_media_groups[mg_key] = now_mono

    _admins_processing_order.add(admin_id)
    _orders_in_flight.add(order_id)
    try:
        approved_order = await approve_order(order_id=order_id, admin_id=admin_id)
        if not approved_order:
            await state.clear()
            existing = await get_order(order_id)
            err_msg = (
                _order_status_alert(str(existing["status"]))
                if existing
                else f"❌ سفارش #{order_id} یافت نشد."
            )
            await message.answer(err_msg, reply_markup=get_main_menu_keyboard(is_admin=True))
            return

        target_user_id = int(approved_order["user_id"])
        if _is_valid_int(cached_user_id, positive=True) and int(cached_user_id) != target_user_id:
            await revert_order_to_pending(order_id=order_id, admin_id=admin_id)
            await state.clear()
            logger.error(
                f"مغایرت امنیتی آیدی کاربر سفارش #{order_id}: cache={cached_user_id}, db={target_user_id}"
            )
            await message.answer(
                f"❌ مغایرت در شناسه کاربر سفارش <b>#{order_id}</b> تشخیص داده شد؛ ارسال لغو و سفارش به صف انتظار برگشت.",
                reply_markup=get_main_menu_keyboard(is_admin=True),
            )
            return

        service_name = html.escape(str(approved_order.get("service_name") or "-"))
        duration = int(approved_order.get("duration_months") or 1)
        plan_title = html.escape(_format_plan_title(duration, str(approved_order.get("plan_name") or "")))

        user_header = (
            f"✅ <b>سفارش #{order_id} تایید شد!</b>\n"
            f"🏷 اسم سرویس: <code>{service_name}</code>\n"
            f"📦 پلن: <b>{plan_title}</b>\n\n"
            "👇 اطلاعات سرویس اختصاصی شما:"
        )

        header_msg: Optional[Message] = None
        try:
            header_msg = await bot.send_message(
                chat_id=target_user_id,
                text=user_header,
                disable_web_page_preview=True,
            )
        except TelegramForbiddenError:
            await revert_order_to_pending(order_id=order_id, admin_id=admin_id)
            await state.clear()
            await message.answer(
                f"❌ کاربر <code>{target_user_id}</code> ربات را بلاک کرده است؛ پیام ارسال نشد و سفارش <b>#{order_id}</b> در صف انتظار باقی ماند.",
                reply_markup=get_main_menu_keyboard(is_admin=True),
            )
            return
        except Exception as e:
            await revert_order_to_pending(order_id=order_id, admin_id=admin_id)
            await state.clear()
            logger.error(f"خطا در ارسال هدر تایید سفارش #{order_id} به کاربر {target_user_id}: {e}", exc_info=True)
            await message.answer(
                f"⚠️ ارسال پیام به کاربر <code>{target_user_id}</code> با خطای تلگرام مواجه شد؛ سفارش <b>#{order_id}</b> به صف انتظار برگشت تا دوباره تلاش کنید.",
                reply_markup=get_main_menu_keyboard(is_admin=True),
            )
            return

        try:
            await bot.copy_message(
                chat_id=target_user_id,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
                reply_to_message_id=header_msg.message_id,
            )
        except Exception as e:
            await revert_order_to_pending(order_id=order_id, admin_id=admin_id)
            await state.clear()
            logger.error(f"خطا در کپی سرویس سفارش #{order_id} به کاربر {target_user_id}: {e}", exc_info=True)
            await message.answer(
                f"⚠️ پیام تایید ارسال شد اما کپی فایل/متن سرویس برای کاربر <code>{target_user_id}</code> با خطا مواجه شد.\n"
                f"سفارش <b>#{order_id}</b> به صف انتظار برگشت؛ لطفاً مجدداً ارسال کنید.",
                reply_markup=get_main_menu_keyboard(is_admin=True),
            )
            return

        await state.clear()

        await _update_order_card_after_action(
            bot=bot,
            order=approved_order,
            admin_id=admin_id,
            chat_id=order_msg_chat_id,
            message_id=order_msg_id,
            outcome_line="✅ وضعیت نهایی: <b>تایید و سرویس به کاربر تحویل داده شد</b>",
        )
        await _notify_other_admins(
            bot=bot,
            actor_admin_id=admin_id,
            text=f"ℹ️ سفارش <b>#{order_id}</b> (سرویس: <code>{service_name}</code>) توسط ادمین <code>{admin_id}</code> تایید و تحویل داده شد.",
        )

        confirm_lines = [
            f"✅ <b>سرویس سفارش #{order_id} با موفقیت برای کاربر ارسال شد!</b>\n",
            f"🏷 اسم سرویس: <code>{service_name}</code>",
            f"🆔 شناسه گیرنده: <code>{target_user_id}</code>",
            "🔒 وضعیت ارسال برای این سفارش بسته شد.",
        ]
        if message.media_group_id:
            confirm_lines.append(
                "\nℹ️ <i>چون پیام به‌صورت آلبوم ارسال شد، فقط مورد اول ارسال گردید.</i>"
            )

        await message.answer(
            "\n".join(confirm_lines),
            reply_markup=get_main_menu_keyboard(is_admin=True),
        )
    finally:
        _admins_processing_order.discard(admin_id)
        _orders_in_flight.discard(order_id)


# ==============================================================================
# ۴. رد سفارش همراه با دریافت دلیل و ارسال برای همان کاربر
# ==============================================================================

@router.callback_query(F.data.startswith("adm_ord:reject:"))
async def start_order_rejection(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    if not _is_private_callback(callback) or not callback.from_user:
        return

    parts = (callback.data or "").split(":")
    order_id = _parse_positive_int(parts[2]) if len(parts) >= 3 else None
    if order_id is None:
        await callback.answer("❌ شناسه سفارش نامعتبر است.", show_alert=True)
        return

    if order_id in _orders_in_flight:
        await callback.answer("⏳ این سفارش هم‌اکنون در حال پردازش است.", show_alert=True)
        return

    order = await get_order(order_id)
    if not order:
        await callback.answer("❌ سفارش یافت نشد.", show_alert=True)
        return

    status = str(order.get("status") or "")
    if status != "pending_review":
        await callback.answer(_order_status_alert(status), show_alert=True)
        await _remove_markup_safe(bot, callback.message)
        return

    state_data: dict[str, int] = {
        "order_id": order_id,
        "order_user_id": int(order["user_id"]),
    }
    if isinstance(callback.message, Message):
        state_data["order_msg_chat_id"] = callback.message.chat.id
        state_data["order_msg_id"] = callback.message.message_id

    await state.clear()
    await state.update_data(**state_data)
    await state.set_state(AdminOrderStates.waiting_for_rejection_reason)
    await callback.answer()

    service_name = html.escape(str(order.get("service_name") or "-"))
    user_id = int(order["user_id"])

    prompt_text = (
        f"❌ <b>رد سفارش #{order_id}</b>\n\n"
        f"🏷 اسم سرویس: <code>{service_name}</code>\n"
        f"🆔 خریدار: <code>{user_id}</code>\n"
        "────────────────────\n"
        "لطفاً <b>دلیل رد سفارش</b> را به‌صورت متن بنویسید تا عیناً برای این کاربر ارسال شود:\n\n"
        "<i>برای لغو بدون تغییر وضعیت سفارش، روی «❌ انصراف» بزنید:</i>"
    )
    try:
        await _send_safe_message(
            callback=callback,
            bot=bot,
            text=prompt_text,
            reply_markup=get_cancel_keyboard(),
        )
    except Exception:
        await state.clear()
        raise


@router.message(AdminOrderStates.waiting_for_rejection_reason)
async def execute_order_rejection(
    message: Message,
    state: FSMContext,
    bot: Bot,
) -> None:
    if not message.from_user:
        return

    if await _abort_if_menu_button(message, state):
        return

    if not message.text or not message.text.strip():
        await message.answer("⚠️ لطفاً دلیل رد سفارش را به‌صورت <b>متن</b> ارسال کنید:")
        return

    reason = message.text.strip()
    if reason.startswith("/"):
        await message.answer(
            "⚠️ دستورات ربات به‌عنوان دلیل رد ثبت نمی‌شوند. لطفاً متن دلیل را بنویسید یا «❌ انصراف» را بزنید:"
        )
        return

    if len(reason) > MAX_REJECTION_REASON_LEN:
        await message.answer(
            f"⚠️ دلیل رد سفارش خیلی طولانی است (حداکثر <b>{MAX_REJECTION_REASON_LEN} کاراکتر</b>). لطفاً کوتاه‌تر بنویسید:"
        )
        return

    data = await state.get_data()
    order_id = data.get("order_id")
    cached_user_id = data.get("order_user_id")
    order_msg_chat_id = data.get("order_msg_chat_id")
    order_msg_id = data.get("order_msg_id")
    admin_id = message.from_user.id

    if not _is_valid_int(order_id, positive=True):
        await state.clear()
        await message.answer(
            "⚠️ سفارش قفل‌شده یافت نشد. لطفاً مجدداً از دکمه رد زیر سفارش استفاده کنید.",
            reply_markup=get_main_menu_keyboard(is_admin=True),
        )
        return

    if admin_id in _admins_processing_order or order_id in _orders_in_flight:
        await message.answer("⏳ یک عملیات دیگر روی سفارش در حال انجام است؛ لطفاً چند لحظه صبر کنید.")
        return

    _admins_processing_order.add(admin_id)
    _orders_in_flight.add(order_id)
    try:
        # تطبیق امنیتی پیش از تغییر وضعیت
        existing = await get_order(order_id)
        if not existing:
            await state.clear()
            await message.answer(f"❌ سفارش #{order_id} یافت نشد.", reply_markup=get_main_menu_keyboard(is_admin=True))
            return
        if _is_valid_int(cached_user_id, positive=True) and int(existing["user_id"]) != int(cached_user_id):
            await state.clear()
            logger.error(f"مغایرت امنیتی آیدی کاربر در رد سفارش #{order_id}: cache={cached_user_id}, db={existing['user_id']}")
            await message.answer(
                f"❌ مغایرت در شناسه کاربر سفارش <b>#{order_id}</b> تشخیص داده شد؛ عملیات لغو شد.",
                reply_markup=get_main_menu_keyboard(is_admin=True),
            )
            return

        rejected_order = await reject_order(order_id=order_id, admin_id=admin_id, reason=reason)
        await state.clear()

        if not rejected_order:
            latest = await get_order(order_id)
            err_msg = (
                _order_status_alert(str(latest["status"]))
                if latest
                else f"❌ سفارش #{order_id} یافت نشد."
            )
            await message.answer(err_msg, reply_markup=get_main_menu_keyboard(is_admin=True))
            return

        target_user_id = int(rejected_order["user_id"])
        service_name = html.escape(str(rejected_order.get("service_name") or "-"))
        duration = int(rejected_order.get("duration_months") or 1)
        plan_title = html.escape(_format_plan_title(duration, str(rejected_order.get("plan_name") or "")))
        safe_reason = html.escape(reason)

        user_notify_text = (
            f"❌ <b>متاسفانه سفارش #{order_id} رد شد.</b>\n\n"
            f"🏷 اسم سرویس: <code>{service_name}</code>\n"
            f"📦 پلن: <b>{plan_title}</b>\n"
            f"📝 <b>دلیل رد:</b> {safe_reason}\n\n"
            "💬 در صورت نیاز به پیگیری یا ارسال مجدد اطلاعات، از بخش «پشتیبانی» ربات پیام دهید."
        )

        notified_user = False
        try:
            await bot.send_message(
                chat_id=target_user_id,
                text=user_notify_text,
                disable_web_page_preview=True,
            )
            notified_user = True
        except Exception as e:
            logger.warning(f"عدم امکان ارسال پیام رد سفارش #{order_id} به کاربر {target_user_id}: {e}")

        await _update_order_card_after_action(
            bot=bot,
            order=rejected_order,
            admin_id=admin_id,
            chat_id=order_msg_chat_id,
            message_id=order_msg_id,
            outcome_line=f"❌ وضعیت نهایی: <b>رد شد</b>\n📝 دلیل: {safe_reason[:800]}",
        )
        await _notify_other_admins(
            bot=bot,
            actor_admin_id=admin_id,
            text=f"ℹ️ سفارش <b>#{order_id}</b> توسط ادمین <code>{admin_id}</code> رد شد.\n📝 دلیل: {safe_reason[:500]}",
        )

        notify_status = (
            "📨 پیام رد همراه با دلیل برای کاربر ارسال شد."
            if notified_user
            else "⚠️ سفارش در دیتابیس رد شد اما پیام به کاربر ارسال نشد (احتمالاً ربات را بلاک کرده است)."
        )
        await message.answer(
            f"✅ سفارش <b>#{order_id}</b> رد شد و وضعیت آن بسته گردید.\n{notify_status}",
            reply_markup=get_main_menu_keyboard(is_admin=True),
        )
    finally:
        _admins_processing_order.discard(admin_id)
        _orders_in_flight.discard(order_id)


# ==============================================================================
# ۵. مدیریت پویای تعرفه‌ها (مشاهده، تغییر قیمت/نام، فعال/غیرفعال، افزودن و حذف)
# ==============================================================================

@router.callback_query(F.data == "adm_shop:menu")
async def show_shop_management_menu(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    if not _is_private_callback(callback):
        return

    await state.clear()
    text = await _build_shop_menu_text()
    await _edit_or_send(
        callback=callback,
        bot=bot,
        text=text,
        reply_markup=get_shop_management_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm_shop:durs:"))
async def list_admin_plans_by_duration(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    if not _is_private_callback(callback):
        return

    await state.clear()
    parts = (callback.data or "").split(":")
    duration = _parse_positive_int(parts[2]) if len(parts) >= 3 else None
    if duration is None or duration not in _DURATION_LABELS:
        await callback.answer("❌ مدت‌زمان نامعتبر است.", show_alert=True)
        return

    # نمایش همه پلن‌ها (فعال و غیرفعال) تا ادمین تسلط کامل داشته باشد
    plans = await get_subscription_plans(duration_months=duration, active_only=False)
    dur_label = _DURATION_LABELS[duration]

    if not plans:
        text = (
            f"📅 <b>مدیریت تعرفه‌های {dur_label}</b>\n\n"
            "هیچ پلنی برای این دوره ثبت نشده است. از دکمه زیر برای افزودن پلن جدید استفاده کنید:"
        )
    else:
        text = (
            f"📅 <b>مدیریت تعرفه‌های {dur_label}</b>\n\n"
            "• <b>✅</b> = فعال و قابل خرید برای کاربران\n"
            "• <b>⏸</b> = غیرفعال و مخفی\n\n"
            "👇 برای تغییر قیمت، نام، وضعیت یا حذف هر پلن، روی آن کلیک کنید:"
        )

    await _edit_or_send(
        callback=callback,
        bot=bot,
        text=text,
        reply_markup=get_admin_plans_keyboard(plans=plans, duration_months=duration),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm_shop:plan:"))
async def show_admin_plan_detail(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    if not _is_private_callback(callback):
        return

    await state.clear()
    parts = (callback.data or "").split(":")
    plan_id = _parse_positive_int(parts[2]) if len(parts) >= 3 else None
    if plan_id is None:
        await callback.answer("❌ شناسه پلن نامعتبر است.", show_alert=True)
        return

    plan = await get_subscription_plan(plan_id)
    if not plan:
        await callback.answer("❌ این پلن یافت نشد یا حذف شده است.", show_alert=True)
        return

    await _edit_or_send(
        callback=callback,
        bot=bot,
        text=_build_plan_detail_text(plan),
        reply_markup=get_admin_plan_actions_keyboard(
            plan_id=plan_id,
            duration_months=int(plan["duration_months"]),
            is_active=int(plan.get("is_active") or 0) == 1,
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm_shop:edit_price:"))
async def prompt_edit_plan_price(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    if not _is_private_callback(callback):
        return

    parts = (callback.data or "").split(":")
    plan_id = _parse_positive_int(parts[2]) if len(parts) >= 3 else None
    if plan_id is None:
        await callback.answer("❌ شناسه پلن نامعتبر است.", show_alert=True)
        return

    plan = await get_subscription_plan(plan_id)
    if not plan:
        await callback.answer("❌ این پلن یافت نشد.", show_alert=True)
        return

    await state.clear()
    await state.update_data(plan_id=plan_id)
    await state.set_state(AdminOrderStates.waiting_for_plan_price)
    await callback.answer()

    dur_label = _format_duration_label(int(plan["duration_months"]))
    plan_name = html.escape(str(plan.get("name") or "-"))
    current_price = int(plan.get("price_toman") or 0)

    await _send_safe_message(
        callback=callback,
        bot=bot,
        text=(
            f"💵 <b>تغییر قیمت پلن {dur_label} — {plan_name}</b>\n\n"
            f"قیمت فعلی: <b>{current_price:,} تومان</b>\n"
            "لطفاً قیمت جدید را به <b>تومان</b> (عدد صحیح) ارسال کنید:\n"
            "💡 <i>مثال:</i> <code>55000</code> یا <code>55,000</code>"
        ),
        reply_markup=get_cancel_inline_keyboard(callback_data="adm_ord:cancel_fsm"),
    )


@router.message(AdminOrderStates.waiting_for_plan_price)
async def save_edited_plan_price(message: Message, state: FSMContext) -> None:
    if await _abort_if_menu_button(message, state):
        return

    if not message.text:
        await message.answer("⚠️ لطفاً قیمت جدید را به‌صورت عدد ارسال کنید:")
        return

    new_price = _parse_price_toman(message.text)
    if new_price is None:
        await message.answer(
            "❌ قیمت واردشده نامعتبر است!\n"
            f"لطفاً فقط یک عدد صحیح بین <code>0</code> تا <code>{MAX_PRICE_TOMAN:,}</code> تومان بفرستید:"
        )
        return

    data = await state.get_data()
    plan_id = data.get("plan_id")
    if not _is_valid_int(plan_id, positive=True):
        await state.clear()
        await message.answer("⚠️ شناسه پلن یافت نشد.", reply_markup=get_main_menu_keyboard(is_admin=True))
        return

    updated = await update_subscription_plan_price(plan_id=plan_id, new_price_toman=new_price)
    await state.clear()

    if not updated:
        await message.answer("❌ پلن مورد نظر یافت نشد یا حذف شده است.", reply_markup=get_main_menu_keyboard(is_admin=True))
        return

    plan = await get_subscription_plan(plan_id)
    await message.answer(
        f"✅ قیمت تعرفه با موفقیت به <b>{new_price:,} تومان</b> تغییر یافت (بلافاصله روی دکمه‌های کاربران اعمال شد).",
        reply_markup=get_main_menu_keyboard(is_admin=True),
    )
    if plan:
        await message.answer(
            _build_plan_detail_text(plan),
            reply_markup=get_admin_plan_actions_keyboard(
                plan_id=plan_id,
                duration_months=int(plan["duration_months"]),
                is_active=int(plan.get("is_active") or 0) == 1,
            ),
        )


@router.callback_query(F.data.startswith("adm_shop:edit_name:"))
async def prompt_edit_plan_name(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    if not _is_private_callback(callback):
        return

    parts = (callback.data or "").split(":")
    plan_id = _parse_positive_int(parts[2]) if len(parts) >= 3 else None
    if plan_id is None:
        await callback.answer("❌ شناسه پلن نامعتبر است.", show_alert=True)
        return

    plan = await get_subscription_plan(plan_id)
    if not plan:
        await callback.answer("❌ این پلن یافت نشد.", show_alert=True)
        return

    await state.clear()
    await state.update_data(plan_id=plan_id)
    await state.set_state(AdminOrderStates.waiting_for_plan_name)
    await callback.answer()

    await _send_safe_message(
        callback=callback,
        bot=bot,
        text=(
            f"✏️ <b>تغییر نام پلن</b>\n\n"
            f"نام فعلی: <b>{html.escape(str(plan.get('name') or '-'))}</b>\n"
            f"لطفاً نام جدید را ارسال کنید (حداکثر {MAX_PLAN_NAME_LEN} کاراکتر):\n"
            "💡 <i>مثال:</i> <code>15 گیگ</code> یا <code>نامحدود تک‌کاربره</code>"
        ),
        reply_markup=get_cancel_inline_keyboard(callback_data="adm_ord:cancel_fsm"),
    )


@router.message(AdminOrderStates.waiting_for_plan_name)
async def save_edited_plan_name(message: Message, state: FSMContext) -> None:
    if await _abort_if_menu_button(message, state):
        return

    if not message.text:
        await message.answer("⚠️ لطفاً نام جدید پلن را به‌صورت متن ارسال کنید:")
        return

    clean_name = _normalize_plan_name(message.text)
    if not clean_name or clean_name.startswith("/") or len(clean_name) > MAX_PLAN_NAME_LEN:
        await message.answer(
            f"❌ نام پلن نامعتبر است (باید متن غیرخالی، بدون شروع با / و حداکثر {MAX_PLAN_NAME_LEN} کاراکتر باشد):"
        )
        return

    data = await state.get_data()
    plan_id = data.get("plan_id")
    if not _is_valid_int(plan_id, positive=True):
        await state.clear()
        await message.answer("⚠️ شناسه پلن یافت نشد.", reply_markup=get_main_menu_keyboard(is_admin=True))
        return

    existing_plan = await get_subscription_plan(plan_id)
    if not existing_plan:
        await state.clear()
        await message.answer("❌ این پلن یافت نشد یا حذف شده است.", reply_markup=get_main_menu_keyboard(is_admin=True))
        return

    updated = await update_subscription_plan_name(plan_id=plan_id, new_name=clean_name)
    if not updated:
        await message.answer(
            "⚠️ پلن دیگری (فعال یا غیرفعال) با این نام در همین دوره وجود دارد؛ لطفاً نام دیگری ارسال کنید:"
        )
        return

    await state.clear()
    plan = await get_subscription_plan(plan_id)
    await message.answer(
        f"✅ نام پلن به <b>{html.escape(clean_name)}</b> تغییر یافت.",
        reply_markup=get_main_menu_keyboard(is_admin=True),
    )
    if plan:
        await message.answer(
            _build_plan_detail_text(plan),
            reply_markup=get_admin_plan_actions_keyboard(
                plan_id=plan_id,
                duration_months=int(plan["duration_months"]),
                is_active=int(plan.get("is_active") or 0) == 1,
            ),
        )


@router.callback_query(F.data.startswith("adm_shop:toggle:"))
async def toggle_plan_status(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    if not _is_private_callback(callback):
        return

    parts = (callback.data or "").split(":")
    plan_id = _parse_positive_int(parts[2]) if len(parts) >= 3 else None
    if plan_id is None:
        await callback.answer("❌ شناسه پلن نامعتبر است.", show_alert=True)
        return

    new_state = await toggle_subscription_plan_active(plan_id)
    if new_state is None:
        await callback.answer("❌ این پلن یافت نشد.", show_alert=True)
        return

    plan = await get_subscription_plan(plan_id)
    status_msg = "✅ پلن فعال شد." if new_state else "⏸ پلن غیرفعال شد."
    await callback.answer(status_msg, show_alert=False)

    if plan:
        await _edit_or_send(
            callback=callback,
            bot=bot,
            text=_build_plan_detail_text(plan),
            reply_markup=get_admin_plan_actions_keyboard(
                plan_id=plan_id,
                duration_months=int(plan["duration_months"]),
                is_active=new_state,
            ),
        )


@router.callback_query(F.data.startswith("adm_shop:confirm_del:"))
async def confirm_delete_plan(callback: CallbackQuery, bot: Bot) -> None:
    if not _is_private_callback(callback):
        return

    parts = (callback.data or "").split(":")
    plan_id = _parse_positive_int(parts[2]) if len(parts) >= 3 else None
    if plan_id is None:
        await callback.answer("❌ شناسه پلن نامعتبر است.", show_alert=True)
        return

    plan = await get_subscription_plan(plan_id)
    if not plan:
        await callback.answer("❌ این پلن یافت نشد.", show_alert=True)
        return

    dur_label = _format_duration_label(int(plan["duration_months"]))
    plan_name = html.escape(str(plan.get("name") or "-"))
    await _edit_or_send(
        callback=callback,
        bot=bot,
        text=(
            "⚠️ <b>تایید حذف تعرفه</b>\n\n"
            f"آیا از حذف پلن <b>{dur_label} — {plan_name}</b> مطمئن هستید؟\n"
            "<i>سفارش‌های قبلی ثبت‌شده با این پلن دست‌نخورده باقی می‌مانند.</i>"
        ),
        reply_markup=get_confirm_delete_keyboard(
            confirm_callback=f"adm_shop:del_plan:{plan_id}",
            cancel_callback=f"adm_shop:plan:{plan_id}",
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm_shop:del_plan:"))
async def execute_delete_plan(callback: CallbackQuery, bot: Bot) -> None:
    if not _is_private_callback(callback):
        return

    parts = (callback.data or "").split(":")
    plan_id = _parse_positive_int(parts[2]) if len(parts) >= 3 else None
    if plan_id is None:
        await callback.answer("❌ شناسه پلن نامعتبر است.", show_alert=True)
        return

    plan = await get_subscription_plan(plan_id)
    duration = int(plan["duration_months"]) if plan else None

    deleted = await delete_subscription_plan(plan_id)
    if not deleted:
        await callback.answer("⚠️ این پلن قبلاً حذف شده است.", show_alert=True)
        return

    await callback.answer("✅ پلن حذف شد.", show_alert=False)

    if duration in _DURATION_LABELS:
        plans = await get_subscription_plans(duration_months=duration, active_only=False)
        dur_label = _DURATION_LABELS[duration]
        await _edit_or_send(
            callback=callback,
            bot=bot,
            text=f"📅 <b>مدیریت تعرفه‌های {dur_label}</b>\n\n✅ پلن مورد نظر حذف شد.",
            reply_markup=get_admin_plans_keyboard(plans=plans, duration_months=duration),
        )
    else:
        text = await _build_shop_menu_text()
        await _edit_or_send(
            callback=callback,
            bot=bot,
            text=text,
            reply_markup=get_shop_management_keyboard(),
        )


# ==================== افزودن پلن جدید ====================

@router.callback_query(F.data == "adm_shop:add_plan")
async def start_add_plan_choose_duration(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    if not _is_private_callback(callback):
        return

    await state.clear()
    await state.set_state(AdminOrderStates.waiting_for_new_plan_duration)
    await _edit_or_send(
        callback=callback,
        bot=bot,
        text="➕ <b>افزودن تعرفه جدید</b>\n\nابتدا مدت‌زمان پلن جدید را انتخاب کنید:",
        reply_markup=get_new_plan_duration_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm_shop:new_dur:"))
@router.callback_query(F.data.startswith("adm_shop:add_plan:"))
async def start_add_plan_with_duration(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    if not _is_private_callback(callback):
        return

    parts = (callback.data or "").split(":")
    duration = _parse_positive_int(parts[2]) if len(parts) >= 3 else None
    if duration is None or duration not in _DURATION_LABELS:
        await callback.answer("❌ مدت‌زمان نامعتبر است.", show_alert=True)
        return

    await state.clear()
    await state.update_data(new_plan_duration=duration)
    await state.set_state(AdminOrderStates.waiting_for_new_plan_name)
    await callback.answer()

    dur_label = _DURATION_LABELS[duration]
    await _send_safe_message(
        callback=callback,
        bot=bot,
        text=(
            f"➕ <b>افزودن تعرفه {dur_label} جدید</b>\n\n"
            f"لطفاً نام پلن (مثلاً حجم آن) را ارسال کنید (حداکثر {MAX_PLAN_NAME_LEN} کاراکتر):\n"
            "💡 <i>مثال:</i> <code>15 گیگ</code> یا <code>50 گیگ VIP</code>"
        ),
        reply_markup=get_cancel_inline_keyboard(callback_data="adm_ord:cancel_fsm"),
    )


@router.message(AdminOrderStates.waiting_for_new_plan_name)
async def receive_new_plan_name(message: Message, state: FSMContext) -> None:
    if await _abort_if_menu_button(message, state):
        return

    if not message.text:
        await message.answer("⚠️ لطفاً نام پلن جدید را به‌صورت متن ارسال کنید:")
        return

    clean_name = _normalize_plan_name(message.text)
    if not clean_name or clean_name.startswith("/") or len(clean_name) > MAX_PLAN_NAME_LEN:
        await message.answer(
            f"❌ نام پلن نامعتبر است (باید متن غیرخالی، بدون شروع با / و حداکثر {MAX_PLAN_NAME_LEN} کاراکتر باشد):"
        )
        return

    data = await state.get_data()
    duration = data.get("new_plan_duration")
    if not _is_valid_int(duration, positive=True) or duration not in _DURATION_LABELS:
        await state.clear()
        await message.answer("⚠️ اطلاعات دوره پلن یافت نشد؛ لطفاً دوباره شروع کنید.", reply_markup=get_main_menu_keyboard(is_admin=True))
        return

    # بررسی زودهنگام تکراری بودن نام (حتی در میان پلن‌های غیرفعال)
    existing_plans = await get_subscription_plans(duration_months=duration, active_only=False)
    lower_name = clean_name.lower()
    if any(_normalize_plan_name(str(p.get("name") or "")).lower() == lower_name for p in existing_plans):
        await message.answer(
            f"⚠️ پلنی با نام <b>{html.escape(clean_name)}</b> در دوره {_DURATION_LABELS[duration]} از قبل وجود دارد (ممکن است غیرفعال باشد).\n"
            "لطفاً نام دیگری ارسال کنید یا آن را از لیست پلن‌ها ویرایش نمایید:"
        )
        return

    await state.update_data(new_plan_name=clean_name)
    await state.set_state(AdminOrderStates.waiting_for_new_plan_price)
    await message.answer(
        f"✅ نام پلن: <b>{html.escape(clean_name)}</b> ({_DURATION_LABELS[duration]})\n\n"
        "اکنون قیمت پلن را به <b>تومان</b> (عدد صحیح) ارسال کنید:\n"
        "💡 <i>مثال:</i> <code>65000</code> یا <code>65,000</code>",
        reply_markup=get_cancel_inline_keyboard(callback_data="adm_ord:cancel_fsm"),
    )


@router.message(AdminOrderStates.waiting_for_new_plan_price)
async def receive_new_plan_price_and_save(message: Message, state: FSMContext) -> None:
    if await _abort_if_menu_button(message, state):
        return

    if not message.text:
        await message.answer("⚠️ لطفاً قیمت پلن جدید را به‌صورت عدد ارسال کنید:")
        return

    price_toman = _parse_price_toman(message.text)
    if price_toman is None:
        await message.answer(
            "❌ قیمت واردشده نامعتبر است!\n"
            f"لطفاً فقط یک عدد صحیح بین <code>0</code> تا <code>{MAX_PRICE_TOMAN:,}</code> تومان بفرستید:"
        )
        return

    data = await state.get_data()
    duration = data.get("new_plan_duration")
    plan_name = data.get("new_plan_name")

    if (
        not _is_valid_int(duration, positive=True)
        or duration not in _DURATION_LABELS
        or not isinstance(plan_name, str)
        or not plan_name.strip()
    ):
        await state.clear()
        await message.answer("⚠️ اطلاعات پلن جدید ناقص است؛ لطفاً دوباره شروع کنید.", reply_markup=get_main_menu_keyboard(is_admin=True))
        return

    plan_id = await create_subscription_plan(
        duration_months=duration,
        name=plan_name,
        price_toman=price_toman,
    )
    await state.clear()

    if plan_id is None:
        await message.answer(
            f"⚠️ پلنی با نام <b>{html.escape(plan_name)}</b> در دوره {_DURATION_LABELS[duration]} قبلاً ثبت شده است (احتمالاً غیرفعال).",
            reply_markup=get_main_menu_keyboard(is_admin=True),
        )
        return

    plans = await get_subscription_plans(duration_months=duration, active_only=False)
    dur_label = _DURATION_LABELS[duration]
    await message.answer(
        f"✅ تعرفه جدید با موفقیت اضافه شد!\n\n"
        f"• دوره: <b>{dur_label}</b>\n"
        f"• نام: <b>{html.escape(plan_name)}</b>\n"
        f"• قیمت: <b>{price_toman:,} تومان</b>",
        reply_markup=get_main_menu_keyboard(is_admin=True),
    )
    await message.answer(
        f"📅 لیست به‌روزشده تعرفه‌های {dur_label}:",
        reply_markup=get_admin_plans_keyboard(plans=plans, duration_months=duration),
    )


# ==============================================================================
# ۶. ویرایش پویای شماره کارت‌ها
# ==============================================================================

@router.callback_query(F.data == "adm_shop:edit_cards")
async def prompt_edit_payment_cards(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    if not _is_private_callback(callback):
        return

    current_cards = await get_payment_cards_text()
    current_display = (
        _format_payment_cards_html(current_cards)
        if current_cards
        else "<i>هنوز شماره کارتی ثبت نشده است.</i>"
    )

    await state.clear()
    await state.set_state(AdminOrderStates.waiting_for_payment_cards)
    await callback.answer()

    await _send_safe_message(
        callback=callback,
        bot=bot,
        text=(
            "💳 <b>ویرایش شماره کارت‌های واریز</b>\n\n"
            f"<b>متن فعلی:</b>\n{current_display}\n"
            "────────────────────\n"
            "لطفاً متن جدید شماره کارت‌ها و نام صاحب حساب را ارسال کنید (بلافاصله در فاکتورهای جدید جایگزین می‌شود):\n\n"
            "💡 <i>شماره‌های ۱۶ رقمی به صورت خودکار برای کاربر قابل کپی با یک لمس نمایش داده می‌شوند.</i>"
        ),
        reply_markup=get_cancel_inline_keyboard(callback_data="adm_ord:cancel_fsm"),
    )


@router.message(AdminOrderStates.waiting_for_payment_cards)
async def save_payment_cards(message: Message, state: FSMContext) -> None:
    if await _abort_if_menu_button(message, state):
        return

    if not message.text or not message.text.strip():
        await message.answer("⚠️ لطفاً متن شماره کارت‌ها را به‌صورت متن ارسال کنید:")
        return

    new_cards = message.text.strip()
    if new_cards.startswith("/"):
        await message.answer(
            "⚠️ دستورات ربات به‌عنوان شماره کارت ذخیره نمی‌شوند. لطفاً متن کارت‌ها را بفرستید یا انصراف دهید:"
        )
        return

    if len(new_cards) > MAX_CARDS_TEXT_LEN:
        await message.answer(
            f"⚠️ متن شماره کارت‌ها طولانی‌تر از سقف مجاز (<b>{MAX_CARDS_TEXT_LEN} کاراکتر</b>) است. لطفاً کوتاه‌تر ارسال کنید:"
        )
        return

    await set_payment_cards_text(new_cards)
    await state.clear()

    await message.answer(
        "✅ <b>شماره کارت‌ها با موفقیت به‌روزرسانی شد!</b>\n\n"
        "پیش‌نمایش نمایش برای کاربران:\n"
        f"{_format_payment_cards_html(new_cards)}",
        reply_markup=get_main_menu_keyboard(is_admin=True),
        disable_web_page_preview=True,
    )
    await message.answer(
        await _build_shop_menu_text(),
        reply_markup=get_shop_management_keyboard(),
    )

    