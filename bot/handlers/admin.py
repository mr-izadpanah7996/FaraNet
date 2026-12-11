import asyncio
import html
import logging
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
    "discount": "🎁 کد تخفیف",
}

MAIN_MENU_LABELS = frozenset({
    "🛡 دریافت پروکسی",
    "🚀 دریافت کانفیگ",
    "🌐 آی‌پی کلودفلر",
    "🎁 کدهای تخفیف",
    "👥 زیرمجموعه‌گیری و کانفیگ ویژه",
    "💎 حساب کاربری و VIP",
    "💬 پشتیبانی",
    "⚙️ پنل مدیریت",
})


def _normalize_channel_identifier(raw_input: str) -> str | None:
    """
    تبدیل لینک یا یوزرنیم/آیدی کانال به فرمت استاندارد (@username یا -100...).
    در صورت ارسال لینک دعوت خصوصی (+...) مقدار None برمی‌گرداند تا ادمین راهنمایی شود.
    """
    text = (raw_input or "").strip()
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if text.lower().startswith(prefix):
            text = text[len(prefix) :].split("/")[0].split("?")[0]
            break

    if text.startswith("+") or text.lower().startswith("joinchat"):
        return None

    if text.lstrip("-").isdigit():
        return text
    if not text.startswith("@"):
        return f"@{text}"
    return text


def _build_admin_home_text() -> str:
    return (
        "⚙️ <b>پنل مدیریت ربات فرا نت (FaraNet)</b>\n\n"
        "از طریق دکمه‌های زیر می‌توانید آمار لحظه‌ای کاربران، کانال‌های منبع اسکرپر، "
        "قفل عضویت اسپانسر، مخزن کانفیگ‌های اضطراری و ارسال پیام همگانی را مدیریت کنید:"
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
async def back_to_admin_panel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if callback.message:
        try:
            await callback.message.edit_text(
                _build_admin_home_text(),
                reply_markup=get_admin_panel_keyboard(),
            )
        except TelegramBadRequest:
            await callback.message.answer(
                _build_admin_home_text(),
                reply_markup=get_admin_panel_keyboard(),
            )
    await callback.answer()


# ==============================================================================
# ۲. آمار ربات و گزارش دعوت‌کنندگان برتر
# ==============================================================================

@router.callback_query(F.data == "admin:stats")
async def show_admin_stats(callback: CallbackQuery) -> None:
    stats = await get_admin_stats()
    sources_list = await get_source_channels()
    sponsors_list = await get_sponsor_channels()

    users_total = stats.get("users_total", 0)
    proxies_active = stats.get("proxies_active", 0)
    proxies_total = stats.get("proxies_total", 0)
    configs_active = stats.get("configs_active", 0)
    configs_total = stats.get("configs_total", 0)
    discounts_total = stats.get("discounts_total", 0)

    emergency_avail = stats.get("emergency_avail", 0)
    emergency_used = stats.get("emergency_used", 0)
    pending_rewards_total = stats.get("pending_rewards_total", 0)
    top_referrers: list[dict] = stats.get("top_referrers", [])

    lines = [
        "📊 <b>آمار لحظه‌ای ربات و مخازن داده</b>\n",
        "👥 <b>آمار کاربران و زیرمجموعه‌گیری:</b>",
        f"• کل کاربران ثبت‌شده: <b>{users_total}</b> نفر",
        f"• سهمیه‌های محفوظ در انتظار شارژ: <b>{pending_rewards_total}</b> عدد\n",
        "📦 <b>وضعیت مخازن محتوا:</b>",
        f"• پروکسی‌ها (فعال / کل): <b>{proxies_active}</b> / <b>{proxies_total}</b> عدد",
        f"• کانفیگ‌های V2Ray (فعال / کل): <b>{configs_active}</b> / <b>{configs_total}</b> عدد",
        f"• کدهای تخفیف فعال: <b>{discounts_total}</b> عدد",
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
            verified_invites = inv.get("verified_invites", 0)
            total_starts = inv.get("total_link_starts", 0)
            lines.append(
                f"{idx}. {name} (<code>{uid}</code>) — تاییدشده: <b>{verified_invites}</b> | کل ورود: <b>{total_starts}</b>"
            )

    text = "\n".join(lines)
    if callback.message:
        try:
            await callback.message.edit_text(text, reply_markup=get_back_to_admin_keyboard())
        except TelegramBadRequest:
            pass
    await callback.answer()


# ==============================================================================
# ۳. مدیریت کانال‌های منبع اسکرپر (مشاهده، افزودن، حذف)
# ==============================================================================

@router.callback_query(F.data.startswith("admin:sources:"))
async def list_source_channels(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    raw_page = callback.data.split(":")[2] if callback.data else "0"
    page = int(raw_page) if raw_page.isdigit() else 0

    channels = await get_source_channels()
    text = (
        "📡 <b>مدیریت کانال‌های منبع اسکرپر</b>\n\n"
        f"📊 تعداد کل کانال‌های منبع ثبت‌شده: <b>{len(channels)}</b> کانال\n"
        "• اسکرپر به صورت خودکار پیام‌های این کانال‌ها را بررسی و استخراج می‌کند.\n"
        "• برای حذف هر کانال، روی نام آن کلیک کنید:"
    )
    if callback.message:
        try:
            await callback.message.edit_text(
                text,
                reply_markup=get_source_channels_keyboard(channels=channels, page=page),
            )
        except TelegramBadRequest:
            pass
    await callback.answer()


@router.callback_query(F.data == "admin:add_src")
async def start_add_source_channel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.waiting_for_source_type)
    if callback.message:
        await callback.message.edit_text(
            "📡 <b>افزودن کانال منبع جدید</b>\n\n"
            "لطفاً ابتدا نوع محتوایی که اسکرپر باید از این کانال استخراج کند را انتخاب کنید:",
            reply_markup=get_source_type_select_keyboard(),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("admin:src_type:"))
async def select_source_channel_type(callback: CallbackQuery, state: FSMContext) -> None:
    src_type = callback.data.split(":")[2] if callback.data else ""
    if src_type not in SOURCE_TYPE_NAMES:
        await callback.answer("نوع کانال نامعتبر است.", show_alert=True)
        return

    await state.update_data(source_type=src_type)
    await state.set_state(AdminStates.waiting_for_source_identifier)

    if callback.message:
        await callback.message.answer(
            f"📡 <b>نوع انتخاب‌شده:</b> {SOURCE_TYPE_NAMES[src_type]}\n\n"
            "اکنون <b>یوزرنیم</b> (مثل <code>@channel_name</code>)، <b>لینک عمومی</b> یا <b>آیدی عددی کانال</b> (مثل <code>-1001234567890</code>) را ارسال کنید:\n\n"
            "<i>برای لغو عملیات، دکمه «❌ انصراف» را بزنید:</i>",
            reply_markup=get_cancel_keyboard(),
        )
    await callback.answer()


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

    if len(identifier) < 3 or " " in identifier:
        await message.answer(
            "❌ شناسه کانال نامعتبر است. لطفاً یوزرنیم معتبر (مثل <code>@myproxy</code>) یا آیدی عددی بفرستید:"
        )
        return

    data = await state.get_data()
    src_type = data.get("source_type", "proxy")

    added = await add_source_channel(
        identifier=identifier,
        channel_type=src_type,
    )
    await state.clear()

    if added:
        await message.answer(
            f"✅ کانال <code>{html.escape(identifier)}</code> با موفقیت به عنوان منبع "
            f"<b>{SOURCE_TYPE_NAMES.get(src_type, src_type)}</b> ثبت شد.\n"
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
async def confirm_delete_source_channel(callback: CallbackQuery) -> None:
    raw_id = callback.data.split(":")[2] if callback.data else ""
    if not raw_id.isdigit():
        await callback.answer("شناسه نامعتبر است.", show_alert=True)
        return

    src_id = int(raw_id)
    if callback.message:
        await callback.message.edit_text(
            "⚠️ <b>تایید حذف کانال منبع</b>\n\n"
            "آیا از حذف این کانال از لیست اسکرپر اطمینان دارید؟",
            reply_markup=get_confirm_delete_keyboard(
                confirm_callback=f"admin:del_src:{src_id}",
                cancel_callback="admin:sources:0",
            ),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("admin:del_src:"))
async def execute_delete_source_channel(callback: CallbackQuery) -> None:
    raw_id = callback.data.split(":")[2] if callback.data else ""
    if raw_id.isdigit():
        await remove_source_channel(int(raw_id))

    await callback.answer("✅ کانال منبع حذف شد.", show_alert=False)
    channels = await get_source_channels()
    if callback.message:
        await callback.message.edit_text(
            "📡 <b>مدیریت کانال‌های منبع اسکرپر</b>\n\n"
            f"📊 تعداد کل کانال‌های منبع ثبت‌شده: <b>{len(channels)}</b> کانال",
            reply_markup=get_source_channels_keyboard(channels=channels, page=0),
        )


# ==============================================================================
# ۴. مدیریت قفل عضویت اجباری اسپانسر
# ==============================================================================

@router.callback_query(F.data.startswith("admin:sponsors:"))
async def list_sponsor_channels(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    raw_page = callback.data.split(":")[2] if callback.data else "0"
    page = int(raw_page) if raw_page.isdigit() else 0

    sponsors = await get_sponsor_channels()
    text = (
        "🔒 <b>مدیریت قفل عضویت اجباری اسپانسر</b>\n\n"
        f"📊 تعداد کانال‌های اسپانسر فعال: <b>{len(sponsors)}</b> کانال\n"
        "⚠️ <i>توجه: ربات حتماً باید در کانال اسپانسر ادمین باشد تا بتواند عضویت کاربران را بررسی کند.</i>\n"
        "• برای حذف هر اسپانسر، روی نام آن کلیک کنید:"
    )
    if callback.message:
        try:
            await callback.message.edit_text(
                text,
                reply_markup=get_sponsor_channels_keyboard(sponsors=sponsors, page=page),
            )
        except TelegramBadRequest:
            pass
    await callback.answer()


@router.callback_query(F.data == "admin:add_sp")
async def start_add_sponsor_channel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.waiting_for_sponsor_chat_id)
    if callback.message:
        await callback.message.answer(
            "🔒 <b>افزودن کانال اسپانسر جدید</b>\n\n"
            "۱. ابتدا ربات را در کانال مورد نظر <b>ادمین</b> کنید.\n"
            "۲. سپس <b>یوزرنیم کانال</b> (مثل <code>@mychannel</code>) یا <b>آیدی عددی کانال</b> (مثل <code>-1001234567890</code>) را ارسال کنید:\n\n"
            "<i>برای لغو عملیات، دکمه «❌ انصراف» را بزنید:</i>",
            reply_markup=get_cancel_keyboard(),
        )
    await callback.answer()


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

    chat_lookup: int | str = int(raw_target) if raw_target.lstrip("-").isdigit() else raw_target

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
    if not link.startswith(("https://t.me/", "http://t.me/", "tg://")):
        await message.answer("❌ لینک دعوت نامعتبر است. لینک باید با <code>https://t.me/</code> شروع شود:")
        return

    data = await state.get_data()
    chat_id_str = data.get("sponsor_chat_id", "")
    chat_title = data.get("sponsor_title", "کانال اسپانسر")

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
async def confirm_delete_sponsor_channel(callback: CallbackQuery) -> None:
    raw_id = callback.data.split(":")[2] if callback.data else ""
    if not raw_id.isdigit():
        await callback.answer("شناسه نامعتبر است.", show_alert=True)
        return

    sp_id = int(raw_id)
    if callback.message:
        await callback.message.edit_text(
            "⚠️ <b>تایید حذف کانال اسپانسر</b>\n\n"
            "آیا از حذف این کانال از قفل عضویت اجباری اطمینان دارید؟",
            reply_markup=get_confirm_delete_keyboard(
                confirm_callback=f"admin:del_sp:{sp_id}",
                cancel_callback="admin:sponsors:0",
            ),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("admin:del_sp:"))
async def execute_delete_sponsor_channel(callback: CallbackQuery) -> None:
    raw_id = callback.data.split(":")[2] if callback.data else ""
    if raw_id.isdigit():
        await remove_sponsor_channel(int(raw_id))
        clear_all_sponsor_cache()

    await callback.answer("✅ کانال اسپانسر حذف شد.", show_alert=False)
    sponsors = await get_sponsor_channels()
    if callback.message:
        await callback.message.edit_text(
            "🔒 <b>مدیریت قفل عضویت اجباری اسپانسر</b>\n\n"
            f"📊 تعداد کانال‌های اسپانسر فعال: <b>{len(sponsors)}</b> کانال",
            reply_markup=get_sponsor_channels_keyboard(sponsors=sponsors, page=0),
        )


# ==============================================================================
# ۵. شارژ مخزن کانفیگ‌های اضطراری (ویژه پاداش زیرمجموعه‌گیری)
# ==============================================================================

@router.callback_query(F.data == "admin:add_emergency")
async def start_add_emergency_configs(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.waiting_for_emergency_configs)
    if callback.message:
        await callback.message.answer(
            "⚡ <b>شارژ مخزن کانفیگ‌های اضطراری ویژه</b>\n\n"
            "لطفاً کانفیگ‌های اختصاصی را ارسال کنید (می‌توانید چندین کانفیگ را <b>هر کدام در یک خط</b> بفرستید).\n"
            "• پروتکل‌های مجاز: <code>vless://</code>, <code>vmess://</code>, <code>trojan://</code>, <code>ss://</code>, <code>hy2://</code>, <code>tuic://</code>\n\n"
            "<i>برای لغو عملیات، دکمه «❌ انصراف» را بزنید:</i>",
            reply_markup=get_cancel_keyboard(),
        )
    await callback.answer()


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
    for target_uid, cfg_uri in delivered_list:
        try:
            await bot.send_message(
                chat_id=target_uid,
                text=(
                    "⚡ <b>سهمیه محفوظ کانفیگ اضطراری شما آزاد شد!</b>\n\n"
                    f"<code>{html.escape(cfg_uri.strip())}</code>"
                ),
            )
        except Exception:
            pass

    await message.answer(
        "⚡ <b>نتیجه شارژ مخزن کانفیگ‌های اضطراری:</b>\n\n"
        f"✅ تعداد کانفیگ جدید اضافه‌شده: <b>{inserted_count}</b> عدد\n"
        f"♻️ تعداد کانفیگ تکراری نادیده‌گرفته‌شده: <b>{duplicate_count}</b> عدد\n"
        f"📤 تحویل خودکار به کاربران دارای سهمیه محفوظ: <b>{len(delivered_list)}</b> نفر",
        reply_markup=get_main_menu_keyboard(is_admin=True),
    )


# ==============================================================================
# ۶. ارسال پیام همگانی به تمام کاربران
# ==============================================================================

@router.callback_query(F.data == "admin:broadcast")
async def start_broadcast_prompt(callback: CallbackQuery, state: FSMContext) -> None:
    global _broadcast_in_progress
    if _broadcast_in_progress:
        await callback.answer("⏳ یک ارسال همگانی هم‌اکنون در حال اجراست؛ لطفاً تا پایان آن صبر کنید.", show_alert=True)
        return

    await state.set_state(AdminStates.waiting_for_broadcast_content)
    if callback.message:
        await callback.message.answer(
            "📨 <b>ارسال پیام همگانی به تمام کاربران</b>\n\n"
            "لطفاً پیام مورد نظر خود را (متن، تصویر، ویدیو، فایل یا پیام فورواردشده) ارسال کنید.\n"
            "پس از ارسال، پیش‌نمایش و دکمه تایید نهایی نمایش داده می‌شود.\n\n"
            "<i>برای لغو، روی «❌ انصراف» بزنید:</i>",
            reply_markup=get_cancel_keyboard(),
        )
    await callback.answer()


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
    _broadcast_in_progress = True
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
    if _broadcast_in_progress:
        await callback.answer("⏳ ارسال همگانی هم‌اکنون در حال انجام است.", show_alert=True)
        return

    data = await state.get_data()
    from_chat_id = data.get("broadcast_from_chat_id")
    message_id = data.get("broadcast_message_id")
    await state.clear()

    if not from_chat_id or not message_id or not callback.from_user:
        await callback.answer("❌ اطلاعات پیام همگانی منقضی شده است.", show_alert=True)
        return

    await callback.answer("🚀 ارسال همگانی در پس‌زمینه آغاز شد!", show_alert=False)
    if callback.message:
        await callback.message.edit_text(
            "🚀 <b>ارسال پیام همگانی در پس‌زمینه آغاز شد...</b>\n"
            "پس از اتمام ارسال به تمام کاربران، گزارش نهایی برای شما ارسال خواهد شد."
        )

    asyncio.create_task(
        _run_broadcast_background(
            bot=bot,
            admin_chat_id=callback.from_user.id,
            from_chat_id=from_chat_id,
            message_id=message_id,
        )
    )

    