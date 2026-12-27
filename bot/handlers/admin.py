import asyncio
import html
import logging
import re
from typing import Optional

from aiogram import Router, F, Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from config import ADMIN_IDS
from database.repositories import (
    get_admin_stats,
    get_source_channels,
    add_source_channel,
    remove_source_channel,
    get_sponsor_channels,
    add_sponsor_channel,
    remove_sponsor_channel,
    add_emergency_configs,
    claim_pending_rewards_for_users,
    get_all_user_ids,
)
from bot.states import AdminStates
from bot.keyboards.user_kb import get_main_menu_keyboard, get_cancel_keyboard
from bot.keyboards.admin_kb import (
    get_admin_panel_keyboard,
    get_source_channels_keyboard,
    get_confirm_delete_keyboard,
    get_source_type_select_keyboard,
    get_sponsor_channels_keyboard,
    get_broadcast_confirm_keyboard,
    get_back_to_admin_keyboard,
)
from bot.middlewares.force_join import clear_all_sponsor_cache

logger = logging.getLogger(__name__)
router = Router(name="admin_router")

# قفل امنیتی کل روتر روی آیدی‌های ادمین
router.message.filter(F.chat.type == "private", F.from_user.id.in_(ADMIN_IDS))
router.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))

# قفل جلوگیری از اجرای هم‌زمان دو ارسال همگانی
_broadcast_in_progress: bool = False

VALID_CONFIG_PREFIXES = (
    "vless://",
    "vmess://",
    "trojan://",
    "ss://",
    "ssr://",
    "hy2://",
    "hysteria2://",
    "tuic://",
)

SOURCE_TYPE_NAMES = {
    "proxy": "🛡 پروکسی",
    "config": "🚀 کانفیگ",
}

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

_CHANNEL_ID_REGEX = re.compile(r"^-?\d+\Z")
_CHANNEL_USERNAME_REGEX = re.compile(r"^@[A-Za-z0-9_]{3,64}\Z")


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


def _normalize_channel_identifier(raw_input: str) -> str | None:
    """
    تبدیل لینک یا یوزرنیم/آیدی کانال به فرمت استاندارد (@username یا -100...).
    - در صورت ارسال لینک دعوت خصوصی (+... یا joinchat) مقدار None برمی‌گرداند.
    - در صورت نامعتبر بودن فرمت، رشته خالی "" برمی‌گرداند.
    """
    text = (raw_input or "").strip()
    for prefix in (
        "https://t.me/",
        "http://t.me/",
        "t.me/",
        "https://telegram.me/",
        "http://telegram.me/",
        "telegram.me/",
    ):
        if text.lower().startswith(prefix):
            text = text[len(prefix) :].split("/", 1)[0].split("?", 1)[0].strip()
            break

    if not text:
        return ""
    if text.startswith("+") or text.lower().startswith("joinchat"):
        return None

    if _CHANNEL_ID_REGEX.fullmatch(text):
        return text
    if not text.startswith("@"):
        text = f"@{text}"
    if not _CHANNEL_USERNAME_REGEX.fullmatch(text):
        return ""
    return text


def _build_admin_home_text() -> str:
    return (
        "⚙️ <b>پنل مدیریت ربات فرا نت (FaraNet)</b>\n\n"
        "از طریق دکمه‌های زیر می‌توانید آمار لحظه‌ای کاربران و فروش، سفارش‌های در انتظار بررسی، "
        "تعرفه‌ها و شماره کارت‌ها، کانال‌های منبع اسکرپر، قفل عضویت اسپانسر، مخزن کانفیگ‌های اضطراری "
        "و ارسال پیام همگانی را مدیریت کنید:"
    )


async def _abort_if_menu_button(message: Message, state: FSMContext) -> bool:
    """اگر ادمین وسط استیت یکی از دکمه‌های منوی اصلی را زد، عملیات لغو شود"""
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
) -> None:
    if isinstance(callback.message, Message):
        await callback.message.answer(
            text,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    elif callback.from_user:
        await bot.send_message(
            chat_id=callback.from_user.id,
            text=text,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )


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
            logger.debug(f"عدم امکان ویرایش پیام در پنل مدیریت: {e}")

    await _send_safe_message(callback=callback, bot=bot, text=text, reply_markup=reply_markup)


# ==============================================================================
# ۱. ورود و بازگشت به پنل اصلی مدیریت
# ==============================================================================

@router.message(Command("admin"))
@router.message(F.text == "⚙️ پنل مدیریت")
async def open_admin_panel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        _build_admin_home_text(),
        reply_markup=get_admin_panel_keyboard(),
    )


@router.callback_query(F.data == "admin:back")
async def back_to_admin_panel(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not _is_private_callback(callback):
        return
    await state.clear()
    await _edit_or_send(
        callback=callback,
        bot=bot,
        text=_build_admin_home_text(),
        reply_markup=get_admin_panel_keyboard(),
    )
    await callback.answer()


# ==============================================================================
# ۲. آمار ربات، سفارش‌ها و گزارش دعوت‌کنندگان برتر
# ==============================================================================

@router.callback_query(F.data == "admin:stats")
async def show_admin_stats(callback: CallbackQuery, bot: Bot) -> None:
    if not _is_private_callback(callback):
        return

    stats = await get_admin_stats()
    sources_list = await get_source_channels()
    sponsors_list = await get_sponsor_channels()

    users_total = int(stats.get("users_total") or 0)
    proxies_active = int(stats.get("proxies_active") or 0)
    proxies_total = int(stats.get("proxies_total") or 0)
    configs_active = int(stats.get("configs_active") or 0)
    configs_total = int(stats.get("configs_total") or 0)
    dns_total = int(stats.get("dns_total") or 0)

    emergency_avail = int(stats.get("emergency_avail") or 0)
    emergency_used = int(stats.get("emergency_used") or 0)
    pending_rewards_total = int(stats.get("pending_rewards_total") or 0)

    orders_pending = int(stats.get("orders_pending") or 0)
    orders_approved = int(stats.get("orders_approved") or 0)
    orders_rejected = int(stats.get("orders_rejected") or 0)
    orders_revenue_toman = int(stats.get("orders_revenue_toman") or 0)
    plans_active = int(stats.get("plans_active") or 0)

    top_referrers: list[dict] = stats.get("top_referrers") or []

    lines = [
        "📊 <b>آمار لحظه‌ای ربات و مخازن داده</b>\n",
        "👥 <b>آمار کاربران و زیرمجموعه‌گیری:</b>",
        f"• کل کاربران ثبت‌شده: <b>{users_total}</b> نفر",
        f"• سهمیه‌های محفوظ در انتظار شارژ: <b>{pending_rewards_total}</b> عدد\n",
        "🛒 <b>وضعیت فروشگاه و سفارش‌های V2Ray:</b>",
        f"• سفارش‌های منتظر بررسی: <b>{orders_pending}</b> سفارش",
        f"• سفارش‌های تایید و تحویل‌شده: <b>{orders_approved}</b> سفارش",
        f"• سفارش‌های ردشده: <b>{orders_rejected}</b> سفارش",
        f"• مجموع فروش تاییدشده: <b>{orders_revenue_toman:,}</b> تومان",
        f"• تعرفه‌های فعال: <b>{plans_active}</b> پلن\n",
        "📦 <b>وضعیت مخازن محتوا:</b>",
        f"• پروکسی‌ها (فعال / کل): <b>{proxies_active}</b> / <b>{proxies_total}</b> عدد",
        f"• کانفیگ‌های V2Ray (فعال / کل): <b>{configs_active}</b> / <b>{configs_total}</b> عدد",
        f"• سرورهای DNS ثبت‌شده: <b>{dns_total}</b> عدد",
        f"• کانفیگ اضطراری (موجود / مصرف‌شده): <b>{emergency_avail}</b> / <b>{emergency_used}</b>\n",
        "⚙️ <b>تنظیمات کانال‌ها:</b>",
        f"• کانال‌های منبع اسکرپر: <b>{len(sources_list)}</b> کانال",
        f"• کانال‌های قفل اسپانسر: <b>{len(sponsors_list)}</b> کانال",
    ]

    if top_referrers:
        lines.append("\n🏆 <b>برترین دعوت‌کنندگان (Top Inviters):</b>")
        for idx, inv in enumerate(top_referrers[:10], start=1):
            name = html.escape(inv.get("full_name") or "کاربر")
            uid = inv.get("user_id")
            verified_invites = int(inv.get("verified_invites") or 0)
            total_starts = int(inv.get("total_link_starts") or 0)
            lines.append(
                f"{idx}. {name} (<code>{uid}</code>) — تاییدشده: <b>{verified_invites}</b> | کل ورود: <b>{total_starts}</b>"
            )

    await _edit_or_send(
        callback=callback,
        bot=bot,
        text="\n".join(lines),
        reply_markup=get_back_to_admin_keyboard(),
    )
    await callback.answer()


# ==============================================================================
# ۳. مدیریت کانال‌های منبع اسکرپر (مشاهده، افزودن، حذف)
# ==============================================================================

@router.callback_query(F.data.startswith("admin:sources:"))
async def list_source_channels(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not _is_private_callback(callback):
        return
    await state.clear()
    parts = (callback.data or "").split(":")
    raw_page = parts[2] if len(parts) >= 3 else "0"
    page = _parse_non_negative_int(raw_page)
    if page is None:
        page = 0

    channels = await get_source_channels()
    text = (
        "📡 <b>مدیریت کانال‌های منبع اسکرپر</b>\n\n"
        f"📊 تعداد کل کانال‌های منبع ثبت‌شده: <b>{len(channels)}</b> کانال\n"
        "• اسکرپر به صورت خودکار پیام‌های این کانال‌ها را بررسی و استخراج می‌کند.\n"
        "• برای حذف هر کانال، روی نام آن کلیک کنید:"
    )
    await _edit_or_send(
        callback=callback,
        bot=bot,
        text=text,
        reply_markup=get_source_channels_keyboard(channels=channels, page=page),
    )
    await callback.answer()


@router.callback_query(F.data == "admin:add_src")
async def start_add_source_channel(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not _is_private_callback(callback):
        return
    await state.clear()
    await state.set_state(AdminStates.waiting_for_source_type)
    await _edit_or_send(
        callback=callback,
        bot=bot,
        text=(
            "📡 <b>افزودن کانال منبع جدید</b>\n\n"
            "لطفاً ابتدا نوع محتوایی که اسکرپر باید از این کانال استخراج کند را انتخاب کنید:"
        ),
        reply_markup=get_source_type_select_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin:src_type:"))
async def select_source_channel_type(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not _is_private_callback(callback):
        return
    parts = (callback.data or "").split(":")
    src_type = parts[2] if len(parts) >= 3 else ""
    if src_type not in SOURCE_TYPE_NAMES:
        await callback.answer("نوع کانال نامعتبر است.", show_alert=True)
        return

    await state.clear()
    await state.update_data(source_type=src_type)
    await state.set_state(AdminStates.waiting_for_source_identifier)
    await callback.answer()

    try:
        await _send_safe_message(
            callback=callback,
            bot=bot,
            text=(
                f"📡 <b>نوع انتخاب‌شده:</b> {SOURCE_TYPE_NAMES[src_type]}\n\n"
                "اکنون <b>یوزرنیم</b> (مثل <code>@channel_name</code>)، <b>لینک عمومی</b> یا <b>آیدی عددی کانال</b> (مثل <code>-1001234567890</code>) را ارسال کنید:\n\n"
                "<i>برای لغو عملیات، دکمه «❌ انصراف» را بزنید:</i>"
            ),
            reply_markup=get_cancel_keyboard(),
        )
    except Exception:
        await state.clear()
        raise


@router.message(AdminStates.waiting_for_source_identifier)
async def save_new_source_channel(message: Message, state: FSMContext) -> None:
    if await _abort_if_menu_button(message, state):
        return

    if not message.text:
        await message.answer("⚠️ لطفاً یوزرنیم یا شناسه کانال را به صورت متن ارسال کنید.")
        return

    identifier = _normalize_channel_identifier(message.text)
    if identifier is None:
        await message.answer(
            "⚠️ برای کانال‌های خصوصی، لینک دعوت قابل استفاده نیست.\n"
            "لطفاً <b>آیدی عددی کانال</b> (شروع‌شده با <code>-100</code>) را ارسال کنید و مطمئن شوید اکانت تلثون در آن عضو است:"
        )
        return

    if not identifier:
        await message.answer(
            "❌ شناسه کانال نامعتبر است. لطفاً یوزرنیم معتبر (مثل <code>@myproxy</code>) یا آیدی عددی بفرستید:"
        )
        return

    data = await state.get_data()
    src_type = data.get("source_type")
    if src_type not in SOURCE_TYPE_NAMES:
        await state.clear()
        await message.answer(
            "⚠️ نوع کانال منبع یافت نشد؛ لطفاً دوباره از پنل مدیریت اقدام کنید.",
            reply_markup=get_main_menu_keyboard(is_admin=True),
        )
        return

    added = await add_source_channel(
        identifier=identifier,
        channel_type=src_type,
    )
    await state.clear()

    if added:
        await message.answer(
            f"✅ کانال <code>{html.escape(identifier)}</code> با موفقیت به عنوان منبع "
            f"<b>{SOURCE_TYPE_NAMES[src_type]}</b> ثبت شد.\n"
            "<i>اسکرپر از چرخه بعدی آن را رصد خواهد کرد.</i>",
            reply_markup=get_main_menu_keyboard(is_admin=True),
        )
    else:
        await message.answer(
            f"⚠️ کانال <code>{html.escape(identifier)}</code> قبلاً در لیست کانال‌های منبع ثبت شده است.",
            reply_markup=get_main_menu_keyboard(is_admin=True),
        )

    channels = await get_source_channels()
    await message.answer(
        "📡 لیست کانال‌های منبع فعلی:",
        reply_markup=get_source_channels_keyboard(channels=channels, page=0),
    )


@router.callback_query(F.data.startswith("admin:confirm_del_src:"))
async def confirm_delete_source_channel(callback: CallbackQuery, bot: Bot) -> None:
    if not _is_private_callback(callback):
        return
    parts = (callback.data or "").split(":")
    src_id = _parse_positive_int(parts[2]) if len(parts) >= 3 else None
    if src_id is None:
        await callback.answer("شناسه نامعتبر است.", show_alert=True)
        return

    await _edit_or_send(
        callback=callback,
        bot=bot,
        text=(
            "⚠️ <b>تایید حذف کانال منبع</b>\n\n"
            "آیا از حذف این کانال از لیست اسکرپر اطمینان دارید؟"
        ),
        reply_markup=get_confirm_delete_keyboard(
            confirm_callback=f"admin:del_src:{src_id}",
            cancel_callback="admin:sources:0",
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin:del_src:"))
async def execute_delete_source_channel(callback: CallbackQuery, bot: Bot) -> None:
    if not _is_private_callback(callback):
        return
    parts = (callback.data or "").split(":")
    src_id = _parse_positive_int(parts[2]) if len(parts) >= 3 else None
    if src_id is None:
        await callback.answer("شناسه نامعتبر است.", show_alert=True)
        return

    await remove_source_channel(src_id)
    await callback.answer("✅ کانال منبع حذف شد.", show_alert=False)

    channels = await get_source_channels()
    await _edit_or_send(
        callback=callback,
        bot=bot,
        text=(
            "📡 <b>مدیریت کانال‌های منبع اسکرپر</b>\n\n"
            f"📊 تعداد کل کانال‌های منبع ثبت‌شده: <b>{len(channels)}</b> کانال"
        ),
        reply_markup=get_source_channels_keyboard(channels=channels, page=0),
    )


# ==============================================================================
# ۴. مدیریت قفل عضویت اجباری اسپانسر
# ==============================================================================

@router.callback_query(F.data.startswith("admin:sponsors:"))
async def list_sponsor_channels(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not _is_private_callback(callback):
        return
    await state.clear()
    parts = (callback.data or "").split(":")
    raw_page = parts[2] if len(parts) >= 3 else "0"
    page = _parse_non_negative_int(raw_page)
    if page is None:
        page = 0

    sponsors = await get_sponsor_channels()
    text = (
        "🔒 <b>مدیریت قفل عضویت اجباری اسپانسر</b>\n\n"
        f"📊 تعداد کانال‌های اسپانسر فعال: <b>{len(sponsors)}</b> کانال\n"
        "⚠️ <i>توجه: ربات حتماً باید در کانال اسپانسر ادمین باشد تا بتواند عضویت کاربران را بررسی کند.</i>\n"
        "• برای حذف هر اسپانسر، روی نام آن کلیک کنید:"
    )
    await _edit_or_send(
        callback=callback,
        bot=bot,
        text=text,
        reply_markup=get_sponsor_channels_keyboard(sponsors=sponsors, page=page),
    )
    await callback.answer()


@router.callback_query(F.data == "admin:add_sp")
async def start_add_sponsor_channel(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not _is_private_callback(callback):
        return
    await state.clear()
    await state.set_state(AdminStates.waiting_for_sponsor_chat_id)
    await callback.answer()
    try:
        await _send_safe_message(
            callback=callback,
            bot=bot,
            text=(
                "🔒 <b>افزودن کانال اسپانسر جدید</b>\n\n"
                "۱. ابتدا ربات را در کانال مورد نظر <b>ادمین</b> کنید.\n"
                "۲. سپس <b>یوزرنیم کانال</b> (مثل <code>@mychannel</code>) یا <b>آیدی عددی کانال</b> (مثل <code>-1001234567890</code>) را ارسال کنید:\n\n"
                "<i>برای لغو عملیات، دکمه «❌ انصراف» را بزنید:</i>"
            ),
            reply_markup=get_cancel_keyboard(),
        )
    except Exception:
        await state.clear()
        raise


@router.message(AdminStates.waiting_for_sponsor_chat_id)
async def process_sponsor_chat_id(message: Message, state: FSMContext, bot: Bot) -> None:
    if await _abort_if_menu_button(message, state):
        return

    if not message.text:
        await message.answer("⚠️ لطفاً یوزرنیم یا آیدی عددی کانال را به صورت متن ارسال کنید.")
        return

    raw_target = _normalize_channel_identifier(message.text)
    if raw_target is None:
        await message.answer(
            "⚠️ لطفاً ابتدا <b>آیدی عددی کانال</b> (شروع‌شده با <code>-100</code>) را ارسال کنید.\n"
            "در مرحله بعد لینک دعوت خصوصی از شما پرسیده خواهد شد:"
        )
        return

    if not raw_target:
        await message.answer(
            "❌ شناسه کانال نامعتبر است. لطفاً یوزرنیم معتبر (مثل <code>@mychannel</code>) یا آیدی عددی بفرستید:"
        )
        return

    chat_lookup: int | str = int(raw_target) if _CHANNEL_ID_REGEX.fullmatch(raw_target) else raw_target

    try:
        chat = await bot.get_chat(chat_lookup)
        me = await bot.get_me()
        bot_member = await bot.get_chat_member(chat_id=chat.id, user_id=me.id)
        if bot_member.status not in ("administrator", "creator"):
            await message.answer(
                "❌ ربات در این کانال <b>ادمین نیست</b>!\n"
                "لطفاً ابتدا ربات را در کانال ادمین کنید و سپس دوباره شناسه را بفرستید:"
            )
            return
    except Exception as e:
        logger.warning(f"خطا در بررسی کانال اسپانسر {raw_target}: {e}")
        await message.answer(
            "❌ کانال یافت نشد یا ربات به آن دسترسی ندارد.\n"
            "مطمئن شوید ربات در کانال عضو و ادمین است و شناسه را صحیح وارد کرده‌اید:"
        )
        return

    chat_id_str = str(chat.id)
    chat_title = chat.title or raw_target

    # اگر کانال عمومی باشد، لینک دعوت خودکار ساخته می‌شود
    if chat.username:
        invite_link = f"https://t.me/{chat.username}"
        await add_sponsor_channel(
            chat_id=chat_id_str,
            invite_link=invite_link,
            title=chat_title,
        )
        clear_all_sponsor_cache()
        await state.clear()

        await message.answer(
            f"✅ کانال اسپانسر <b>{html.escape(chat_title)}</b> با موفقیت ثبت شد!\n"
            f"🔗 لینک: {invite_link}",
            reply_markup=get_main_menu_keyboard(is_admin=True),
            disable_web_page_preview=True,
        )
        sponsors = await get_sponsor_channels()
        await message.answer(
            "🔒 لیست کانال‌های اسپانسر فعال:",
            reply_markup=get_sponsor_channels_keyboard(sponsors=sponsors, page=0),
        )
        return

    # اگر کانال خصوصی باشد، لینک دعوت را از ادمین می‌پرسیم
    await state.update_data(sponsor_chat_id=chat_id_str, sponsor_title=chat_title)
    await state.set_state(AdminStates.waiting_for_sponsor_invite_link)
    await message.answer(
        f"✅ کانال خصوصی <b>{html.escape(chat_title)}</b> شناسایی شد.\n\n"
        "🔗 اکنون <b>لینک دعوت (Invite Link)</b> این کانال را ارسال کنید (مثلاً <code>https://t.me/+AbCdEfGhIjK</code>):"
    )


@router.message(AdminStates.waiting_for_sponsor_invite_link)
async def process_sponsor_private_invite_link(message: Message, state: FSMContext) -> None:
    if await _abort_if_menu_button(message, state):
        return

    if not message.text:
        await message.answer("⚠️ لطفاً لینک دعوت را به صورت متن ارسال کنید.")
        return

    link = message.text.strip()
    if not link.startswith(("https://t.me/", "http://t.me/", "tg://")) or " " in link:
        await message.answer("❌ لینک دعوت نامعتبر است. لینک باید بدون فاصله و با <code>https://t.me/</code> شروع شود:")
        return

    data = await state.get_data()
    chat_id_str = str(data.get("sponsor_chat_id") or "").strip()
    chat_title = str(data.get("sponsor_title") or "کانال اسپانسر").strip()

    if not chat_id_str:
        await state.clear()
        await message.answer(
            "⚠️ اطلاعات کانال اسپانسر یافت نشد؛ لطفاً دوباره از پنل مدیریت اقدام کنید.",
            reply_markup=get_main_menu_keyboard(is_admin=True),
        )
        return

    await add_sponsor_channel(
        chat_id=chat_id_str,
        invite_link=link,
        title=chat_title,
    )
    clear_all_sponsor_cache()
    await state.clear()

    await message.answer(
        f"✅ کانال خصوصی <b>{html.escape(chat_title)}</b> با موفقیت به قفل اسپانسر اضافه شد.",
        reply_markup=get_main_menu_keyboard(is_admin=True),
    )
    sponsors = await get_sponsor_channels()
    await message.answer(
        "🔒 لیست کانال‌های اسپانسر فعال:",
        reply_markup=get_sponsor_channels_keyboard(sponsors=sponsors, page=0),
    )


@router.callback_query(F.data.startswith("admin:confirm_del_sp:"))
async def confirm_delete_sponsor_channel(callback: CallbackQuery, bot: Bot) -> None:
    if not _is_private_callback(callback):
        return
    parts = (callback.data or "").split(":")
    sp_id = _parse_positive_int(parts[2]) if len(parts) >= 3 else None
    if sp_id is None:
        await callback.answer("شناسه نامعتبر است.", show_alert=True)
        return

    await _edit_or_send(
        callback=callback,
        bot=bot,
        text=(
            "⚠️ <b>تایید حذف کانال اسپانسر</b>\n\n"
            "آیا از حذف این کانال از قفل عضویت اجباری اطمینان دارید؟"
        ),
        reply_markup=get_confirm_delete_keyboard(
            confirm_callback=f"admin:del_sp:{sp_id}",
            cancel_callback="admin:sponsors:0",
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin:del_sp:"))
async def execute_delete_sponsor_channel(callback: CallbackQuery, bot: Bot) -> None:
    if not _is_private_callback(callback):
        return
    parts = (callback.data or "").split(":")
    sp_id = _parse_positive_int(parts[2]) if len(parts) >= 3 else None
    if sp_id is None:
        await callback.answer("شناسه نامعتبر است.", show_alert=True)
        return

    await remove_sponsor_channel(sp_id)
    clear_all_sponsor_cache()
    await callback.answer("✅ کانال اسپانسر حذف شد.", show_alert=False)

    sponsors = await get_sponsor_channels()
    await _edit_or_send(
        callback=callback,
        bot=bot,
        text=(
            "🔒 <b>مدیریت قفل عضویت اجباری اسپانسر</b>\n\n"
            f"📊 تعداد کانال‌های اسپانسر فعال: <b>{len(sponsors)}</b> کانال"
        ),
        reply_markup=get_sponsor_channels_keyboard(sponsors=sponsors, page=0),
    )


# ==============================================================================
# ۵. شارژ مخزن کانفیگ‌های اضطراری (ویژه پاداش زیرمجموعه‌گیری)
# ==============================================================================

@router.callback_query(F.data == "admin:add_emergency")
async def start_add_emergency_configs(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not _is_private_callback(callback):
        return
    await state.clear()
    await state.set_state(AdminStates.waiting_for_emergency_configs)
    await callback.answer()
    try:
        await _send_safe_message(
            callback=callback,
            bot=bot,
            text=(
                "⚡ <b>شارژ مخزن کانفیگ‌های اضطراری ویژه</b>\n\n"
                "لطفاً کانفیگ‌های اختصاصی را ارسال کنید (می‌توانید چندین کانفیگ را <b>هر کدام در یک خط</b> بفرستید).\n"
                "• پروتکل‌های مجاز: <code>vless://</code>, <code>vmess://</code>, <code>trojan://</code>, <code>ss://</code>, <code>hy2://</code>, <code>tuic://</code>\n\n"
                "<i>برای لغو عملیات، دکمه «❌ انصراف» را بزنید:</i>"
            ),
            reply_markup=get_cancel_keyboard(),
        )
    except Exception:
        await state.clear()
        raise


@router.message(AdminStates.waiting_for_emergency_configs)
async def save_emergency_configs(message: Message, state: FSMContext, bot: Bot) -> None:
    if await _abort_if_menu_button(message, state):
        return

    if not message.text:
        await message.answer("⚠️ لطفاً کانفیگ‌ها را به صورت متن ارسال کنید.")
        return

    valid_uris: list[str] = []
    for raw_line in message.text.splitlines():
        line = raw_line.strip()
        if line and line.lower().startswith(VALID_CONFIG_PREFIXES) and " " not in line:
            valid_uris.append(line)

    if not valid_uris:
        await message.answer(
            "❌ هیچ کانفیگ معتبری در پیام شما شناسایی نشد!\n"
            "مطمئن شوید هر کانفیگ با پروتکل استاندارد (مثل <code>vless://</code> یا <code>vmess://</code>) شروع شده و در یک خط مجزا قرار دارد:"
        )
        return

    inserted_count = await add_emergency_configs(valid_uris)
    duplicate_count = len(valid_uris) - inserted_count
    await state.clear()

    # تحویل خودکار سهمیه‌های محفوظ کاربران در انتظار
    delivered_list = await claim_pending_rewards_for_users()
    delivered_sent = 0
    for target_uid, cfg_uri in delivered_list:
        try:
            await bot.send_message(
                chat_id=target_uid,
                text=(
                    "⚡ <b>سهمیه محفوظ کانفیگ اضطراری شما آزاد شد!</b>\n\n"
                    f"<code>{html.escape(cfg_uri.strip())}</code>"
                ),
            )
            delivered_sent += 1
        except Exception as e:
            logger.warning(f"عدم امکان ارسال کانفیگ اضطراری محفوظ به کاربر {target_uid}: {e}")

    failed_deliveries = len(delivered_list) - delivered_sent
    report_lines = [
        "⚡ <b>نتیجه شارژ مخزن کانفیگ‌های اضطراری:</b>\n",
        f"✅ تعداد کانفیگ جدید اضافه‌شده: <b>{inserted_count}</b> عدد",
        f"♻️ تعداد کانفیگ تکراری نادیده‌گرفته‌شده: <b>{duplicate_count}</b> عدد",
        f"📤 تحویل خودکار موفق به کاربران دارای سهمیه محفوظ: <b>{delivered_sent}</b> نفر",
    ]
    if failed_deliveries > 0:
        report_lines.append(
            f"⚠️ ناموفق در ارسال اعلان (احتمالاً بلاک ربات): <b>{failed_deliveries}</b> نفر"
        )

    await message.answer(
        "\n".join(report_lines),
        reply_markup=get_main_menu_keyboard(is_admin=True),
    )


# ==============================================================================
# ۶. ارسال پیام همگانی به تمام کاربران
# ==============================================================================

@router.callback_query(F.data == "admin:broadcast")
async def start_broadcast_prompt(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    global _broadcast_in_progress
    if not _is_private_callback(callback):
        return
    if _broadcast_in_progress:
        await callback.answer("⏳ یک ارسال همگانی هم‌اکنون در حال اجراست؛ لطفاً تا پایان آن صبر کنید.", show_alert=True)
        return

    await state.clear()
    await state.set_state(AdminStates.waiting_for_broadcast_content)
    await callback.answer()
    try:
        await _send_safe_message(
            callback=callback,
            bot=bot,
            text=(
                "📨 <b>ارسال پیام همگانی به تمام کاربران</b>\n\n"
                "لطفاً پیام مورد نظر خود را (متن، تصویر، ویدیو، فایل یا پیام فورواردشده) ارسال کنید.\n"
                "پس از ارسال، پیش‌نمایش و دکمه تایید نهایی نمایش داده می‌شود.\n\n"
                "<i>برای لغو، روی «❌ انصراف» بزنید:</i>"
            ),
            reply_markup=get_cancel_keyboard(),
        )
    except Exception:
        await state.clear()
        raise


@router.message(AdminStates.waiting_for_broadcast_content)
async def preview_broadcast_message(message: Message, state: FSMContext) -> None:
    if await _abort_if_menu_button(message, state):
        return

    await state.update_data(
        broadcast_from_chat_id=message.chat.id,
        broadcast_message_id=message.message_id,
    )
    await state.set_state(AdminStates.waiting_for_broadcast_confirm)

    user_ids = await get_all_user_ids()
    await message.answer(
        f"📋 <b>پیش‌نمایش پیام همگانی آماده شد.</b>\n"
        f"👥 تعداد گیرندگان: <b>{len(user_ids)}</b> کاربر\n\n"
        "آیا ارسال همگانی آغاز شود؟",
        reply_markup=get_broadcast_confirm_keyboard(),
    )


async def _run_broadcast_background(
    bot: Bot,
    admin_chat_id: int,
    from_chat_id: int,
    message_id: int,
) -> None:
    """اجرای غیرمسدودکننده ارسال همگانی در پس‌زمینه با رعایت نرخ مجاز تلگرام"""
    global _broadcast_in_progress
    try:
        user_ids = await get_all_user_ids()
        success = 0
        failed = 0

        for uid in user_ids:
            try:
                await bot.copy_message(
                    chat_id=uid,
                    from_chat_id=from_chat_id,
                    message_id=message_id,
                )
                success += 1
                await asyncio.sleep(0.05)  # حداکثر ۲۰ پیام در ثانیه برای جلوگیری از FloodWait
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 0.5)
                try:
                    await bot.copy_message(
                        chat_id=uid,
                        from_chat_id=from_chat_id,
                        message_id=message_id,
                    )
                    success += 1
                except Exception:
                    failed += 1
            except (TelegramForbiddenError, TelegramBadRequest):
                failed += 1
            except Exception as e:
                logger.debug(f"خطای غیرمنتظره ارسال همگانی به {uid}: {e}")
                failed += 1

        try:
            await bot.send_message(
                chat_id=admin_chat_id,
                text=(
                    "✅ <b>عملیات ارسال پیام همگانی به پایان رسید!</b>\n\n"
                    f"📤 ارسال موفق: <b>{success}</b> کاربر\n"
                    f"🚫 ناموفق / بلاک‌شده: <b>{failed}</b> کاربر"
                ),
                reply_markup=get_main_menu_keyboard(is_admin=True),
            )
        except Exception as e:
            logger.error(f"خطا در ارسال گزارش نهایی همگانی به ادمین {admin_chat_id}: {e}")
    finally:
        _broadcast_in_progress = False


@router.callback_query(AdminStates.waiting_for_broadcast_confirm, F.data == "admin:broadcast_confirm")
async def execute_broadcast(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    global _broadcast_in_progress
    if not _is_private_callback(callback):
        return
    if _broadcast_in_progress:
        await callback.answer("⏳ ارسال همگانی هم‌اکنون در حال انجام است.", show_alert=True)
        return

    data = await state.get_data()
    from_chat_id = data.get("broadcast_from_chat_id")
    message_id = data.get("broadcast_message_id")
    await state.clear()

    if (
        not _is_valid_int(from_chat_id)
        or not _is_valid_int(message_id, positive=True)
        or not callback.from_user
    ):
        await callback.answer("❌ اطلاعات پیام همگانی منقضی شده است.", show_alert=True)
        return

    # قفل هم‌زمان پیش از ایجاد تسک پس‌زمینه برای جلوگیری از دو کلیک سریع
    _broadcast_in_progress = True
    try:
        await callback.answer("🚀 ارسال همگانی در پس‌زمینه آغاز شد!", show_alert=False)
        await _edit_or_send(
            callback=callback,
            bot=bot,
            text=(
                "🚀 <b>ارسال پیام همگانی در پس‌زمینه آغاز شد...</b>\n"
                "پس از اتمام ارسال به تمام کاربران، گزارش نهایی برای شما ارسال خواهد شد."
            ),
        )
        asyncio.create_task(
            _run_broadcast_background(
                bot=bot,
                admin_chat_id=callback.from_user.id,
                from_chat_id=int(from_chat_id),
                message_id=int(message_id),
            )
        )
    except Exception:
        _broadcast_in_progress = False
        raise

    