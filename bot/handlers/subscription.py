import html
import logging
import re
import time
from typing import Optional

from aiogram import Router, F, Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from config import ADMIN_IDS, ORDER_EXPIRY_DAYS, SERVICE_NAME_MAX_LEN
from utils.time_helper import now_tehran_str
from database.repositories import (
    SERVICE_NAME_REGEX,
    register_user_if_new,
    get_payment_cards_text,
    get_subscription_plans,
    get_subscription_plan,
    create_order,
    get_order,
    submit_order_receipt,
    cancel_order,
)
from bot.states import SubscriptionStates
from bot.keyboards.user_kb import (
    get_main_menu_keyboard,
    get_cancel_keyboard,
    get_subscription_durations_keyboard,
    get_subscription_plans_keyboard,
    get_order_invoice_keyboard,
)
from bot.keyboards.admin_kb import get_order_review_keyboard

logger = logging.getLogger(__name__)
router = Router(name="subscription_router")

_DURATION_LABELS: dict[int, str] = {
    1: "۱ ماهه",
    2: "۲ ماهه",
    3: "۳ ماهه",
}

_PERSIAN_ARABIC_DIGITS = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)

# مچ کردن شماره کارت ۱۶ رقمی با فاصله، تب یا خط‌تیره (بدون عبور از خط جدید)
_CARD_NUMBER_REGEX = re.compile(
    r"(?<!\d)(\d{4}[ \t-]?\d{4}[ \t-]?\d{4}[ \t-]?\d{4})(?!\d)"
)

_SAFE_NAME_MAX_LEN = min(10, max(1, int(SERVICE_NAME_MAX_LEN)))

# محدودیت کوتاه برای جلوگیری از ثبت پشت‌سرهم فاکتورهای بدون رسید
_order_create_cooldown: dict[int, float] = {}
ORDER_CREATE_COOLDOWN_SECONDS = 15.0

# قفل‌های درون‌حافظه‌ای برای جلوگیری از Race Condition در ارسال هم‌زمان دو پیام
_users_creating_order: set[int] = set()
_users_submitting_receipt: set[int] = set()

# ثبت موقت آلبوم‌های ارسال‌شده (media_group_id) برای جلوگیری از پردازش پیام‌های بعدی آلبوم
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


def _parse_positive_int(raw_val: str) -> Optional[int]:
    """تبدیل ایمن رشته عددی ASCII به عدد صحیح مثبت (جلوگیری از خطای ارقام غیراستاندارد مثل ¹)"""
    if not raw_val or not raw_val.isascii() or not raw_val.isdigit():
        return None
    val = int(raw_val)
    return val if val > 0 else None


def _is_private_callback(callback: CallbackQuery) -> bool:
    """اطمینان از اجرا شدن دکمه‌های شیشه‌ای خرید فقط در چت خصوصی"""
    if callback.message is None:
        return True
    chat = getattr(callback.message, "chat", None)
    return chat is None or chat.type == "private"


def _format_duration_label(duration_months: int) -> str:
    return _DURATION_LABELS.get(duration_months, f"{duration_months} ماهه")


def _format_plan_title(duration_months: int, plan_name: str) -> str:
    dur_label = _format_duration_label(duration_months)
    clean_name = " ".join((plan_name or "").split())
    if not clean_name:
        return dur_label
    normalized_name = clean_name.translate(_PERSIAN_ARABIC_DIGITS).replace(" ", "")
    if f"{duration_months}ماهه" in normalized_name:
        return clean_name
    return f"{dur_label} {clean_name}"


def _format_payment_cards_html(cards_text: str) -> str:
    """ایمن‌سازی HTML متن شماره کارت‌ها و قابل‌کپی کردن شماره‌های ۱۶ رقمی با یک لمس"""
    escaped = html.escape((cards_text or "").strip())
    return _CARD_NUMBER_REGEX.sub(r"<code>\1</code>", escaped)


def _split_raw_cards_for_telegram(raw_cards: str, max_html_len: int = 3800) -> list[str]:
    """تقسیم ایمن متن شماره کارت‌ها بر اساس خطوط تا هیچ تگ HTML یا شماره کارتی نصف نشود"""
    cleaned = (raw_cards or "").strip()
    if not cleaned:
        return []

    chunks: list[str] = []
    current_lines: list[str] = []

    for line in cleaned.splitlines():
        candidate = "\n".join(current_lines + [line])
        if len(_format_payment_cards_html(candidate)) <= max_html_len:
            current_lines.append(line)
            continue

        if current_lines:
            chunks.append("\n".join(current_lines))
            current_lines = []

        if len(_format_payment_cards_html(line)) <= max_html_len:
            current_lines.append(line)
        else:
            # fallback برای یک خط غیرعادی خیلی بلند
            start = 0
            while start < len(line):
                piece = line[start : start + 800]
                chunks.append(piece)
                start += 800

    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks


def _build_order_summary_lines(order: dict) -> list[str]:
    """خطوط مشخصات مشترک فاکتور کاربر و گزارش سفارش ادمین"""
    order_id = int(order["id"])
    service_name = html.escape(str(order.get("service_name") or "-"))
    duration_months = int(order.get("duration_months") or 1)
    dur_label = _format_duration_label(duration_months)
    plan_title = html.escape(_format_plan_title(duration_months, str(order.get("plan_name") or "")))
    price_toman = int(order.get("price_toman") or 0)

    return [
        f"🔖 شماره سفارش: <b>#{order_id}</b>",
        f"🏷 اسم سرویس: <code>{service_name}</code>",
        f"⏳ مدت زمان سرویس: <b>{dur_label}</b>",
        f"📦 نوع پلن: <b>{plan_title}</b>",
        f"💵 قیمت: <b>{price_toman:,} تومان</b>",
    ]


def _build_user_invoice_text(order: dict, cards_text: str) -> str:
    summary_lines = _build_order_summary_lines(order)
    formatted_cards = _format_payment_cards_html(cards_text)

    lines = [
        "🧾 <b>فاکتور نهایی سفارش اشتراک V2Ray</b>\n",
        *summary_lines,
        "\n────────────────────",
        "💳 <b>برای خرید، لطفاً مبلغ سرویس را به شماره کارت‌های زیر واریز کنید:</b>\n",
        formatted_cards,
        "\n────────────────────",
        "⚠️ توجه کنید که حتماً <b>مبلغ دقیق</b> را واریز کنید.",
        f"🕒 این فاکتور تا <b>{ORDER_EXPIRY_DAYS} روز</b> معتبر است.",
        "👇 پس از واریز روی دکمه <b>«📤 ارسال رسید واریزی»</b> بزنید یا در صورت انصراف روی دکمه <b>«❌ انصراف»</b> کلیک کنید:",
    ]
    return "\n".join(lines)


async def _send_user_invoice(message: Message, order: dict, cards_text: str) -> None:
    """ارسال فاکتور نهایی (با تقسیم خودکار در صورت طولانی بودن غیرعادی متن شماره کارت‌ها)"""
    invoice_kb = get_order_invoice_keyboard(int(order["id"]))
    invoice_text = _build_user_invoice_text(order=order, cards_text=cards_text)

    if len(invoice_text) <= 4096:
        await message.answer(
            invoice_text,
            reply_markup=invoice_kb,
            disable_web_page_preview=True,
        )
        return

    header = "\n".join([
        "🧾 <b>فاکتور نهایی سفارش اشتراک V2Ray</b>\n",
        *_build_order_summary_lines(order),
        "\n────────────────────",
        "💳 <b>شماره کارت‌های واریز:</b>",
    ])
    await message.answer(header, disable_web_page_preview=True)

    card_chunks = _split_raw_cards_for_telegram(cards_text, max_html_len=3800)
    for chunk in card_chunks:
        await message.answer(
            _format_payment_cards_html(chunk),
            disable_web_page_preview=True,
        )

    footer = (
        "⚠️ توجه کنید که حتماً <b>مبلغ دقیق</b> را واریز کنید.\n"
        f"🕒 این فاکتور تا <b>{ORDER_EXPIRY_DAYS} روز</b> معتبر است.\n"
        "👇 پس از واریز روی دکمه <b>«📤 ارسال رسید واریزی»</b> بزنید یا در صورت انصراف روی دکمه <b>«❌ انصراف»</b> کلیک کنید:"
    )
    await message.answer(
        footer,
        reply_markup=invoice_kb,
        disable_web_page_preview=True,
    )


def _build_admin_order_text(
    order: dict,
    user_full_name: str,
    username: Optional[str],
) -> str:
    safe_name = html.escape((user_full_name or "بدون نام").strip())
    username_str = f"@{html.escape(username.lstrip('@'))}" if username else "ندارد"
    user_id = int(order["user_id"])
    created_at = html.escape(str(order.get("created_at") or "-"))
    receipt_type_fa = {
        "photo": "🖼 تصویر",
        "document": "📎 فایل (Document)",
        "text": "📝 متن",
    }.get(str(order.get("receipt_type") or ""), "نامشخص")

    summary_lines = _build_order_summary_lines(order)
    lines = [
        "🆕 <b>سفارش جدید خرید اشتراک V2Ray</b>\n",
        *summary_lines,
        "\n────────────────────",
        f"👤 خریدار: <b>{safe_name}</b>",
        f"🆔 شناسه عددی: <code>{user_id}</code>",
        f"🔗 یوزرنیم: {username_str}",
        f"🧾 نوع رسید: <b>{receipt_type_fa}</b>",
        f"🕒 زمان ثبت: <code>{created_at}</code>",
        "\n👇 رسید واریزی این کاربر در پیام بعدی ارسال شده است. پس از بررسی از دکمه‌های زیر استفاده کنید:",
    ]
    return "\n".join(lines)


def _order_status_message(status: str) -> str:
    messages = {
        "canceled": "❌ این سفارش قبلاً لغو شده است.",
        "expired": f"⌛ مهلت {ORDER_EXPIRY_DAYS} روزه این سفارش به پایان رسیده است؛ لطفاً سفارش جدید ثبت کنید.",
        "pending_review": "⏳ رسید این سفارش قبلاً ثبت شده و در حال بررسی توسط ادمین‌هاست.",
        "approved": "✅ این سفارش قبلاً تایید و سرویس آن ارسال شده است.",
        "rejected": "🚫 این سفارش قبلاً رد شده است؛ لطفاً سفارش جدید ثبت کنید.",
    }
    return messages.get(status, "⚠️ این سفارش دیگر در وضعیت مجاز نیست.")


def _check_and_prune_cooldown(user_id: int) -> int:
    """بررسی محدودیت ثبت فاکتور پشت‌سرهم؛ خروجی: ثانیه باقی‌مانده (0 یعنی مجاز)"""
    now = time.monotonic()
    if len(_order_create_cooldown) > 2000:
        expired_keys = [
            uid for uid, ts in _order_create_cooldown.items()
            if (now - ts) >= ORDER_CREATE_COOLDOWN_SECONDS
        ]
        for uid in expired_keys:
            _order_create_cooldown.pop(uid, None)

    last_ts = _order_create_cooldown.get(user_id, 0.0)
    elapsed = now - last_ts
    if elapsed < ORDER_CREATE_COOLDOWN_SECONDS:
        return int(ORDER_CREATE_COOLDOWN_SECONDS - elapsed) + 1
    return 0


def _prune_media_groups(now: float) -> None:
    if len(_processed_media_groups) > 500:
        expired_keys = [
            key for key, ts in _processed_media_groups.items()
            if (now - ts) >= _MEDIA_GROUP_TTL_SECONDS
        ]
        for key in expired_keys:
            _processed_media_groups.pop(key, None)


async def _abort_if_menu_button(
    message: Message,
    state: FSMContext,
    is_admin: bool,
) -> bool:
    """اگر کاربر وسط مراحل خرید یکی از دکمه‌های منوی اصلی را زد، عملیات لغو شود"""
    if message.text and message.text.strip() in MAIN_MENU_LABELS:
        await state.clear()
        await message.answer(
            "🏠 عملیات خرید لغو شد. لطفاً مجدداً گزینه مورد نظر خود را از منو انتخاب کنید:",
            reply_markup=get_main_menu_keyboard(is_admin=is_admin),
        )
        return True
    return False


async def _send_safe_to_user(
    callback: CallbackQuery,
    bot: Bot,
    text: str,
    reply_markup=None,
) -> None:
    """ارسال ایمن پیام حتی اگر پیام اینلاین قدیمی (InaccessibleMessage) شده باشد"""
    if isinstance(callback.message, Message):
        await callback.message.answer(text, reply_markup=reply_markup)
    elif callback.from_user:
        await bot.send_message(
            chat_id=callback.from_user.id,
            text=text,
            reply_markup=reply_markup,
        )


async def _notify_admins_new_order(
    bot: Bot,
    order: dict,
    receipt_message: Message,
    receipt_type: str,
    receipt_text: Optional[str],
) -> int:
    """ارسال فاکتور دقیق + رسید واریزی کاربر برای تمام ادمین‌ها"""
    if not ADMIN_IDS:
        logger.warning(f"لیست ADMIN_IDS خالی است؛ سفارش #{order['id']} در صف انتظار باقی ماند.")
        return 0

    user = receipt_message.from_user
    full_name = (user.full_name if user else None) or str(order.get("user_full_name") or "کاربر")
    username = (user.username if user else None) or order.get("user_username")

    admin_order_text = _build_admin_order_text(
        order=order,
        user_full_name=full_name,
        username=username,
    )
    review_kb = get_order_review_keyboard(int(order["id"]))

    sent_count = 0
    for admin_id in ADMIN_IDS:
        try:
            info_msg = await bot.send_message(
                chat_id=admin_id,
                text=admin_order_text,
                reply_markup=review_kb,
                disable_web_page_preview=True,
            )
        except Exception as e:
            logger.error(
                f"خطا در ارسال مشخصات سفارش #{order['id']} به ادمین {admin_id}: {e}",
                exc_info=True,
            )
            continue

        try:
            receipt_header = f"🧾 <b>رسید واریزی سفارش #{order['id']}</b>"
            if receipt_type == "text" and receipt_text:
                combined = f"{receipt_header}\n────────────────────\n{html.escape(receipt_text)}"
                if len(combined) <= 4096:
                    await bot.send_message(
                        chat_id=admin_id,
                        text=combined,
                        reply_to_message_id=info_msg.message_id,
                        disable_web_page_preview=True,
                    )
                else:
                    await bot.send_message(
                        chat_id=admin_id,
                        text=receipt_header,
                        reply_to_message_id=info_msg.message_id,
                    )
                    await receipt_message.copy_to(
                        chat_id=admin_id,
                        reply_to_message_id=info_msg.message_id,
                    )
            else:
                await receipt_message.copy_to(
                    chat_id=admin_id,
                    reply_to_message_id=info_msg.message_id,
                )

            sent_count += 1
        except Exception as e:
            logger.error(
                f"خطا در کپی رسید سفارش #{order['id']} به ادمین {admin_id}: {e}",
                exc_info=True,
            )
            try:
                await bot.send_message(
                    chat_id=admin_id,
                    text=(
                        f"⚠️ کپی خودکار رسید سفارش <b>#{order['id']}</b> با خطا مواجه شد.\n"
                        "لطفاً از بخش «🧾 سفارش‌های در انتظار» در پنل مدیریت بررسی کنید."
                    ),
                    reply_to_message_id=info_msg.message_id,
                )
            except Exception:
                pass

    return sent_count


# ==============================================================================
# ۱. ورود به بخش خرید و انتخاب مدت‌زمان (۱، ۲، ۳ ماهه)
# ==============================================================================

@router.message(F.text == "🛒 خرید اشتراک V2Ray از ما")
async def start_subscription_purchase(message: Message, state: FSMContext) -> None:
    """نمایش انتخاب مدت‌زمان اشتراک V2Ray"""
    if message.chat.type != "private" or not message.from_user:
        return

    await state.clear()
    await message.answer(
        "🛒 <b>خرید اشتراک اختصاصی V2Ray</b>\n\n"
        "لطفاً مدت‌زمان سرویس مورد نظر خود را انتخاب کنید:",
        reply_markup=get_subscription_durations_keyboard(),
    )


@router.callback_query(F.data == "sub_back:durations")
async def back_to_duration_selection(callback: CallbackQuery, state: FSMContext) -> None:
    """بازگشت به مرحله انتخاب مدت‌زمان سرویس"""
    if not _is_private_callback(callback):
        return

    await state.clear()
    text = (
        "🛒 <b>خرید اشتراک اختصاصی V2Ray</b>\n\n"
        "لطفاً مدت‌زمان سرویس مورد نظر خود را انتخاب کنید:"
    )
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(
                text,
                reply_markup=get_subscription_durations_keyboard(),
            )
        except TelegramBadRequest as e:
            logger.debug(f"خطای ویرایش پیام انتخاب مدت: {e}")
    await callback.answer()


# ==============================================================================
# ۲. نمایش تعرفه‌های پویا بر اساس مدت انتخاب‌شده
# ==============================================================================

@router.callback_query(F.data.startswith("sub_dur:"))
async def show_plans_for_duration(callback: CallbackQuery, state: FSMContext) -> None:
    """نمایش پویای تعرفه‌های فعال برای مدت‌زمان انتخاب‌شده"""
    if not _is_private_callback(callback):
        return

    await state.clear()
    parts = (callback.data or "").split(":", maxsplit=1)
    duration = _parse_positive_int(parts[1]) if len(parts) == 2 else None
    if duration is None or duration not in _DURATION_LABELS:
        await callback.answer("❌ مدت‌زمان انتخاب‌شده نامعتبر است.", show_alert=True)
        return

    plans = await get_subscription_plans(duration_months=duration, active_only=True)
    if not plans:
        await callback.answer(
            "⏳ در حال حاضر پلن فعالی برای این مدت‌زمان ثبت نشده است.",
            show_alert=True,
        )
        return

    dur_label = _DURATION_LABELS[duration]
    text = (
        f"📦 <b>تعرفه‌های سرویس {dur_label}</b>\n\n"
        "لطفاً یکی از پلن‌های زیر را انتخاب کنید:"
    )
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(
                text,
                reply_markup=get_subscription_plans_keyboard(plans),
            )
        except TelegramBadRequest as e:
            logger.debug(f"خطای ویرایش پیام تعرفه‌ها: {e}")
    await callback.answer()


# ==============================================================================
# ۳. انتخاب پلن و دریافت نام انگلیسی سرویس (حداکثر ۱۰ کاراکتر)
# ==============================================================================

@router.callback_query(F.data.startswith("sub_plan:"))
async def select_subscription_plan(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    """بررسی فعال بودن پلن، بررسی وجود شماره کارت و درخواست نام سرویس"""
    if not _is_private_callback(callback):
        return

    parts = (callback.data or "").split(":", maxsplit=1)
    plan_id = _parse_positive_int(parts[1]) if len(parts) == 2 else None
    if plan_id is None:
        await callback.answer("❌ پلن انتخاب‌شده نامعتبر است.", show_alert=True)
        return

    plan = await get_subscription_plan(plan_id)
    if not plan or int(plan.get("is_active") or 0) != 1:
        await callback.answer(
            "⚠️ این پلن دیگر فعال نیست. لطفاً پلن دیگری انتخاب کنید.",
            show_alert=True,
        )
        return

    cards_text = await get_payment_cards_text()
    if not cards_text:
        await callback.answer(
            "⚠️ در حال حاضر اطلاعات پرداخت ثبت نشده است. لطفاً کمی بعد تلاش کنید یا از بخش پشتیبانی پیگیری نمایید.",
            show_alert=True,
        )
        return

    duration = int(plan["duration_months"])
    plan_title = _format_plan_title(duration, str(plan.get("name") or ""))
    price_toman = int(plan["price_toman"])

    await state.clear()
    await state.update_data(plan_id=plan_id, duration_months=duration)
    await state.set_state(SubscriptionStates.waiting_for_service_name)
    await callback.answer()

    try:
        await _send_safe_to_user(
            callback=callback,
            bot=bot,
            text=(
                "لطفاً برای سرویس خودتان یک اسم انتخاب کنید؛ اسم باید از حروف و اعداد انگلیسی باشد "
                f"و طولش نهایتاً {_SAFE_NAME_MAX_LEN} کاراکتر باشد.\n\n"
                "💡 <i>مثال:</i> <code>AliVpn1</code>\n"
                "<i>برای لغو عملیات، دکمه «❌ انصراف» را بزنید:</i>"
            ),
            reply_markup=get_cancel_keyboard(),
        )
    except Exception:
        await state.clear()
        raise

    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(
                f"✅ پلن انتخابی شما: <b>{html.escape(plan_title)}</b> — <b>{price_toman:,} تومان</b>"
            )
        except TelegramBadRequest:
            pass


@router.message(SubscriptionStates.waiting_for_service_name)
async def receive_service_name_and_create_order(
    message: Message,
    state: FSMContext,
    is_admin: bool = False,
) -> None:
    """اعتبارسنجی نام سرویس، ثبت سفارش یکتا و نمایش فاکتور نهایی با شماره کارت‌ها"""
    if message.chat.type != "private" or not message.from_user:
        return

    if await _abort_if_menu_button(message, state, is_admin):
        return

    if not message.text:
        await message.answer(
            "⚠️ لطفاً اسم سرویس را به صورت <b>متن</b> (فقط حروف و اعداد انگلیسی، "
            f"حداکثر {_SAFE_NAME_MAX_LEN} کاراکتر) ارسال کنید:"
        )
        return

    service_name = message.text.strip()
    if not SERVICE_NAME_REGEX.fullmatch(service_name):
        await message.answer(
            "❌ اسم انتخاب‌شده نامعتبر است!\n"
            f"• فقط از <b>حروف انگلیسی (A-Z, a-z) و اعداد (0-9)</b> استفاده کنید.\n"
            f"• فاصله، خط تیره، ایموجی یا حروف فارسی مجاز نیست.\n"
            f"• حداکثر طول مجاز <b>{_SAFE_NAME_MAX_LEN} کاراکتر</b> است.\n\n"
            "💡 <i>مثال صحیح:</i> <code>MyVpn2026</code>\n"
            "لطفاً دوباره ارسال کنید:"
        )
        return

    user = message.from_user
    if user.id in _users_creating_order:
        await message.answer("⏳ فاکتور شما در حال ثبت است؛ لطفاً چند لحظه صبر کنید.")
        return

    if not is_admin:
        wait_sec = _check_and_prune_cooldown(user.id)
        if wait_sec > 0:
            await message.answer(
                f"⏳ لطفاً <b>{wait_sec} ثانیه</b> صبر کنید و دوباره تلاش کنید."
            )
            return

    _users_creating_order.add(user.id)
    try:
        data = await state.get_data()
        plan_id = data.get("plan_id")
        if isinstance(plan_id, bool) or not isinstance(plan_id, int) or plan_id <= 0:
            await state.clear()
            await message.answer(
                "⚠️ اطلاعات پلن انتخابی یافت نشد. لطفاً دوباره از منو گزینه خرید را انتخاب کنید.",
                reply_markup=get_main_menu_keyboard(is_admin=is_admin),
            )
            return

        cards_text = await get_payment_cards_text()
        if not cards_text:
            await state.clear()
            await message.answer(
                "⚠️ در حال حاضر اطلاعات پرداخت ثبت نشده است. لطفاً کمی بعد تلاش کنید یا از بخش پشتیبانی پیگیری نمایید.",
                reply_markup=get_main_menu_keyboard(is_admin=is_admin),
            )
            return

        # اطمینان از وجود کاربر در جدول users پیش از ثبت سفارش (رعایت کلید خارجی)
        await register_user_if_new(
            user_id=user.id,
            full_name=user.full_name or "",
            username=user.username,
        )

        order = await create_order(
            user_id=user.id,
            plan_id=plan_id,
            service_name=service_name,
        )
        await state.clear()

        if not order:
            await message.answer(
                "⚠️ متاسفانه پلن انتخابی دیگر فعال نیست. لطفاً مجدداً پلن دیگری انتخاب کنید.",
                reply_markup=get_main_menu_keyboard(is_admin=is_admin),
            )
            return

        _order_create_cooldown[user.id] = time.monotonic()

        # بازگردانی کیبورد منوی اصلی قبل از ارسال فاکتور شیشه‌ای
        await message.answer(
            f"✅ اسم سرویس <code>{html.escape(service_name)}</code> ثبت شد و فاکتور شما آماده است.",
            reply_markup=get_main_menu_keyboard(is_admin=is_admin),
        )

        await _send_user_invoice(message=message, order=order, cards_text=cards_text)
    finally:
        _users_creating_order.discard(user.id)


# ==============================================================================
# ۴. انصراف از فاکتور یا شروع مرحله ارسال رسید واریزی
# ==============================================================================

@router.callback_query(F.data.startswith("sub_cancel:"))
async def cancel_invoice_order(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
    is_admin: bool = False,
) -> None:
    """لغو سفارش پیش از ارسال رسید"""
    if not callback.from_user or not _is_private_callback(callback):
        return

    parts = (callback.data or "").split(":", maxsplit=1)
    order_id = _parse_positive_int(parts[1]) if len(parts) == 2 else None
    if order_id is None:
        await callback.answer("❌ شناسه سفارش نامعتبر است.", show_alert=True)
        return

    canceled = await cancel_order(order_id=order_id, user_id=callback.from_user.id)

    if not canceled:
        existing = await get_order(order_id)
        if existing and int(existing["user_id"]) == callback.from_user.id:
            await callback.answer(_order_status_message(str(existing["status"])), show_alert=True)
        else:
            await callback.answer("❌ سفارش یافت نشد.", show_alert=True)
        return

    # آزاد کردن کول‌داون تا کاربر پس از انصراف از فاکتور اشتباهی معطل نشود
    _order_create_cooldown.pop(callback.from_user.id, None)

    current_data = await state.get_data()
    if current_data.get("order_id") == order_id:
        await state.clear()

    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(
                f"❌ سفارش <b>#{order_id}</b> لغو شد.",
                reply_markup=None,
            )
        except TelegramBadRequest:
            pass

    await callback.answer("✅ سفارش لغو شد.", show_alert=False)
    await _send_safe_to_user(
        callback=callback,
        bot=bot,
        text="🏠 عملیات خرید لغو شد و به منوی اصلی بازگشتید.",
        reply_markup=get_main_menu_keyboard(is_admin=is_admin),
    )


@router.callback_query(F.data.startswith("sub_receipt:"))
async def prompt_receipt_upload(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    """ورود به وضعیت دریافت رسید واریزی (عکس، متن یا فایل داکیومنت)"""
    if not callback.from_user or not _is_private_callback(callback):
        return

    parts = (callback.data or "").split(":", maxsplit=1)
    order_id = _parse_positive_int(parts[1]) if len(parts) == 2 else None
    if order_id is None:
        await callback.answer("❌ شناسه سفارش نامعتبر است.", show_alert=True)
        return

    order = await get_order(order_id)
    if not order or int(order["user_id"]) != callback.from_user.id:
        await callback.answer("❌ سفارش مورد نظر یافت نشد.", show_alert=True)
        return

    status = str(order["status"])
    if status != "awaiting_receipt":
        await callback.answer(_order_status_message(status), show_alert=True)
        return

    if str(order["expires_at"]) <= now_tehran_str():
        await callback.answer(_order_status_message("expired"), show_alert=True)
        return

    state_data: dict[str, int] = {"order_id": order_id}
    if isinstance(callback.message, Message):
        state_data["invoice_chat_id"] = callback.message.chat.id
        state_data["invoice_message_id"] = callback.message.message_id

    await state.clear()
    await state.update_data(**state_data)
    await state.set_state(SubscriptionStates.waiting_for_receipt)

    await callback.answer()
    try:
        await _send_safe_to_user(
            callback=callback,
            bot=bot,
            text=(
                f"📤 لطفاً رسید واریزی خودتان را برای سفارش <b>#{order_id}</b> در قالب <b>یک پیام</b> ارسال کنید.\n\n"
                "• فرمت‌های مجاز: <b>عکس</b>، <b>متن</b> (مثلاً کد پیگیری یا پیامک واریز) یا <b>فایل (Document)</b>.\n\n"
                "<i>برای بازگشت به منوی اصلی، دکمه «❌ انصراف» را بزنید:</i>"
            ),
            reply_markup=get_cancel_keyboard(),
        )
    except Exception:
        await state.clear()
        raise


# ==============================================================================
# ۵. دریافت رسید واریزی و ارسال هم فاکتور هم رسید به ادمین‌ها
# ==============================================================================

@router.message(SubscriptionStates.waiting_for_receipt)
async def receive_order_receipt(
    message: Message,
    state: FSMContext,
    bot: Bot,
    is_admin: bool = False,
) -> None:
    """دریافت رسید در قالب عکس/متن/داکیومنت، ثبت اتمیک در دیتابیس و ارسال دقیق به ادمین‌ها"""
    if message.chat.type != "private" or not message.from_user:
        return

    if await _abort_if_menu_button(message, state, is_admin):
        return

    user_id = message.from_user.id

    # نادیده گرفتن پیام‌های بعدی یک آلبوم (Media Group) که هم‌زمان رسیده‌اند
    now_mono = time.monotonic()
    _prune_media_groups(now_mono)
    mg_key: Optional[str] = None
    if message.media_group_id:
        mg_key = f"{user_id}:{message.media_group_id}"
        if mg_key in _processed_media_groups:
            return

    if user_id in _users_submitting_receipt:
        return

    data = await state.get_data()
    order_id = data.get("order_id")
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        await state.clear()
        await message.answer(
            "⚠️ سفارش فعال یافت نشد. لطفاً دوباره از طریق دکمه «ارسال رسید واریزی» روی فاکتور اقدام کنید.",
            reply_markup=get_main_menu_keyboard(is_admin=is_admin),
        )
        return

    receipt_type: Optional[str] = None
    receipt_text: Optional[str] = None

    if message.photo:
        receipt_type = "photo"
        receipt_text = message.caption
    elif message.document and not message.animation:
        receipt_type = "document"
        receipt_text = message.caption
    elif message.text and message.text.strip():
        clean_text = message.text.strip()
        if clean_text.startswith("/"):
            await message.answer(
                "⚠️ دستورات ربات به‌عنوان رسید ثبت نمی‌شوند.\n"
                "لطفاً رسید واریزی خودتان را در قالب <b>عکس</b>، <b>متن</b> یا <b>فایل (Document)</b> ارسال کنید یا «❌ انصراف» را بزنید:"
            )
            return
        receipt_type = "text"
        receipt_text = clean_text
    else:
        await message.answer(
            "⚠️ فرمت ارسالی پشتیبانی نمی‌شود!\n"
            "لطفاً رسید واریزی خودتان را فقط در قالب <b>عکس</b>، <b>متن</b> یا <b>فایل (Document)</b> ارسال کنید:"
        )
        return

    if mg_key:
        _processed_media_groups[mg_key] = now_mono

    _users_submitting_receipt.add(user_id)
    try:
        updated_order = await submit_order_receipt(
            order_id=order_id,
            user_id=user_id,
            receipt_type=receipt_type,
            receipt_chat_id=message.chat.id,
            receipt_message_id=message.message_id,
            receipt_text=receipt_text,
        )
        await state.clear()

        # حذف دکمه‌های قدیمی زیر فاکتور تا کاربر دوباره روی آن کلیک نکند
        invoice_chat_id = data.get("invoice_chat_id")
        invoice_message_id = data.get("invoice_message_id")
        if (
            isinstance(invoice_chat_id, int)
            and not isinstance(invoice_chat_id, bool)
            and isinstance(invoice_message_id, int)
            and not isinstance(invoice_message_id, bool)
        ):
            try:
                await bot.edit_message_reply_markup(
                    chat_id=invoice_chat_id,
                    message_id=invoice_message_id,
                    reply_markup=None,
                )
            except TelegramBadRequest:
                pass

        if not updated_order:
            existing = await get_order(order_id)
            if existing and int(existing["user_id"]) == user_id:
                err_text = _order_status_message(str(existing["status"]))
            else:
                err_text = "❌ سفارش یافت نشد یا دیگر امکان ثبت رسید برای آن وجود ندارد."

            await message.answer(
                err_text,
                reply_markup=get_main_menu_keyboard(is_admin=is_admin),
            )
            return

        sent_count = await _notify_admins_new_order(
            bot=bot,
            order=updated_order,
            receipt_message=message,
            receipt_type=receipt_type,
            receipt_text=receipt_text,
        )
        if sent_count == 0:
            logger.error(f"سفارش #{updated_order['id']} ذخیره شد اما برای هیچ ادمینی کامل ارسال نشد.")

        confirm_lines = [
            "✅ <b>رسید شما دریافت شد</b> و بعد از بررسی ادمین‌ها لینک سابکریشن شما ارسال خواهد شد.",
            "در صورت مشکل لطفاً از بخش پشتیبانی ربات پیگیری نمایید.\n",
            f"🔖 شماره پیگیری سفارش: <b>#{updated_order['id']}</b>",
        ]
        if message.media_group_id:
            confirm_lines.append(
                "\nℹ️ <i>چون رسید به‌صورت آلبوم ارسال شد، فقط تصویر/فایل اول ثبت گردید؛ در صورت نیاز مابقی را از بخش پشتیبانی ارسال کنید.</i>"
            )

        await message.answer(
            "\n".join(confirm_lines),
            reply_markup=get_main_menu_keyboard(is_admin=is_admin),
        )
    finally:
        _users_submitting_receipt.discard(user_id)

        