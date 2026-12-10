import time
import html
import logging
from aiogram import Router, F, Bot
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from config import ADMIN_IDS
from database.repositories import get_user_referral_stats
from bot.states import UserSupportStates
from bot.keyboards.user_kb import (
    get_main_menu_keyboard,
    get_cancel_keyboard,
    get_vip_support_keyboard,
)

logger = logging.getLogger(__name__)
router = Router(name="vip_router")

# محدودیت ارسال تیکت: هر کاربر هر ۳۰ ثانیه حداکثر یک پیام پشتیبانی می‌تواند بفرستد
_support_cooldown: dict[int, float] = {}
SUPPORT_COOLDOWN_SECONDS = 30.0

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


async def _prompt_support_message(target_message: Message, state: FSMContext) -> None:
    """فعال‌سازی وضعیت دریافت پیام پشتیبانی و نمایش راهنما"""
    await state.set_state(UserSupportStates.waiting_for_support_message)
    await target_message.answer(
        "💬 <b>ارتباط با پشتیبانی و مدیریت</b>\n\n"
        "لطفاً پیام، سوال، گزارش خرابی یا درخواست اشتراک VIP خود را در قالب <b>یک پیام</b> (متن، تصویر یا فایل) ارسال کنید.\n"
        "پیام شما مستقیماً برای مدیریت ارسال خواهد شد.\n\n"
        "<i>برای بازگشت به منوی اصلی، دکمه «❌ انصراف» را بزنید:</i>",
        reply_markup=get_cancel_keyboard(),
    )


@router.message(F.text == "💎 حساب کاربری و VIP")
async def show_user_account_and_vip(
    message: Message,
    state: FSMContext,
    is_admin: bool = False,
) -> None:
    """نمایش وضعیت حساب کاربری، آمار و شرایط اشتراک ویژه (VIP)"""
    if message.chat.type != "private" or not message.from_user:
        return

    await state.clear()

    user = message.from_user
    stats = await get_user_referral_stats(user.id)

    total_refs = int(stats.get("referral_count", 0))
    claimed_emergency = int(stats.get("emergency_configs_claimed", 0))
    available_quota = int(stats.get("available_emergency_quota", 0))

    role_label = "👑 مدیر ربات (Admin)" if is_admin else "👤 کاربر عادی (رایگان)"
    safe_name = html.escape(user.full_name or "کاربر")

    text = (
        "💎 <b>حساب کاربری و اشتراک ویژه (VIP)</b>\n\n"
        f"• نام کاربری: <b>{safe_name}</b>\n"
        f"• شناسه عددی (ID): <code>{user.id}</code>\n"
        f"• سطح دسترسی: <b>{role_label}</b>\n"
        f"• زیرمجموعه‌های معتبر: <b>{total_refs}</b> نفر\n"
        f"• کانفیگ‌های اضطراری دریافت‌شده: <b>{claimed_emergency}</b> عدد\n"
        f"• سهمیه اضطراری آماده دریافت: <b>{available_quota}</b> عدد\n\n"
        "────────────────────\n"
        "🌟 <b>مزایای اشتراک اختصاصی VIP:</b>\n"
        "• دریافت کانفیگ‌های اختصاصی پرسرعت بدون محدودیت حجم و افت سرعت\n"
        "• پشتیبانی از تمامی اپراتورها (همراه اول، ایرانسل، رایتل و مخابرات)\n"
        "• اتصال پایدار در زمان اختلالات شدید شبکه\n\n"
        "👇 برای تهیه اشتراک VIP یا ارتباط مستقیم با مدیریت، روی دکمه زیر کلیک کنید:"
    )

    await message.answer(
        text,
        reply_markup=get_vip_support_keyboard(),
        disable_web_page_preview=True,
    )


@router.message(F.text == "💬 پشتیبانی")
async def start_support_from_menu(message: Message, state: FSMContext) -> None:
    """ورود به حالت ارسال پیام پشتیبانی از طریق منوی اصلی"""
    if message.chat.type != "private" or not message.from_user:
        return

    await _prompt_support_message(message, state)


@router.callback_query(F.data == "contact_support")
async def start_support_from_inline(callback: CallbackQuery, state: FSMContext) -> None:
    """ورود به حالت ارسال پیام پشتیبانی از طریق دکمه شیشه‌ای بخش VIP"""
    if not callback.from_user or not callback.message:
        return

    await callback.answer()
    await _prompt_support_message(callback.message, state)


@router.message(UserSupportStates.waiting_for_support_message)
async def receive_and_forward_support_message(
    message: Message,
    state: FSMContext,
    bot: Bot,
    is_admin: bool = False,
) -> None:
    """دریافت پیام پشتیبانی کاربر و ارسال آن به ادمین‌ها"""
    if message.chat.type != "private" or not message.from_user:
        return

    # اگر کاربر وسط حالت پشتیبانی یکی از دکمه‌های منوی اصلی را زد، عملیات لغو شود
    if message.text and message.text.strip() in MAIN_MENU_LABELS:
        await state.clear()
        await message.answer(
            "🏠 عملیات پشتیبانی لغو شد. لطفاً مجدداً گزینه مورد نظر خود را از منو انتخاب کنید:",
            reply_markup=get_main_menu_keyboard(is_admin=is_admin),
        )
        return

    user = message.from_user
    now = time.monotonic()
    last_sent = _support_cooldown.get(user.id, 0.0)
    if not is_admin and (now - last_sent) < SUPPORT_COOLDOWN_SECONDS:
        remaining = int(SUPPORT_COOLDOWN_SECONDS - (now - last_sent)) + 1
        await state.clear()
        await message.answer(
            f"⏳ شما به تازگی یک پیام پشتیبانی ارسال کرده‌اید. لطفاً <b>{remaining} ثانیه</b> دیگر مجدداً تلاش کنید.",
            reply_markup=get_main_menu_keyboard(is_admin=is_admin),
        )
        return

    safe_name = html.escape(user.full_name or "بدون نام")
    username_str = f"@{html.escape(user.username)}" if user.username else "ندارد"

    admin_header = (
        "📩 <b>پیام جدید پشتیبانی از طرف کاربر</b>\n\n"
        f"👤 نام: <b>{safe_name}</b>\n"
        f"🆔 شناسه عددی: <code>{user.id}</code>\n"
        f"🔗 یوزرنیم: {username_str}\n"
        "────────────────────"
    )

    sent_count = 0
    for admin_id in ADMIN_IDS:
        try:
            if message.text:
                # ادغام مشخصات فرستنده و متن کاربر در یک پیام واحد
                combined = f"{admin_header}\n{html.escape(message.text)}"
                await bot.send_message(chat_id=admin_id, text=combined, disable_web_page_preview=True)
            else:
                await bot.send_message(chat_id=admin_id, text=admin_header)
                await message.copy_to(chat_id=admin_id)
            sent_count += 1
        except Exception as e:
            logger.error(f"خطا در ارسال پیام پشتیبانی کاربر {user.id} به ادمین {admin_id}: {e}")

    await state.clear()

    if sent_count > 0:
        _support_cooldown[user.id] = now
        await message.answer(
            "✅ <b>پیام شما با موفقیت برای مدیریت ارسال شد.</b>\n"
            "در صورت نیاز، پاسخ به زودی برای شما ارسال خواهد شد.",
            reply_markup=get_main_menu_keyboard(is_admin=is_admin),
        )
    else:
        await message.answer(
            "⚠️ در حال حاضر امکان ارسال پیام به پشتیبانی وجود ندارد. لطفاً ساعتی دیگر مجدداً تلاش کنید.",
            reply_markup=get_main_menu_keyboard(is_admin=is_admin),
        )

        