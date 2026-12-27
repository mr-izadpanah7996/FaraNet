import time
import html
import logging
from aiogram import Router, F, Bot
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from config import ADMIN_IDS
from bot.states import UserSupportStates
from bot.keyboards.user_kb import (
    get_main_menu_keyboard,
    get_cancel_keyboard,
)

logger = logging.getLogger(__name__)
router = Router(name="support_router")

# محدودیت ارسال تیکت: هر کاربر هر ۳۰ ثانیه حداکثر یک پیام پشتیبانی می‌تواند بفرستد
_support_cooldown: dict[int, float] = {}
SUPPORT_COOLDOWN_SECONDS = 30.0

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


async def _prompt_support_message(target_message: Message, state: FSMContext) -> None:
    """فعال‌سازی وضعیت دریافت پیام پشتیبانی و نمایش راهنما"""
    await state.set_state(UserSupportStates.waiting_for_support_message)
    await target_message.answer(
        "💬 <b>ارتباط با پشتیبانی و مدیریت</b>\n\n"
        "لطفاً پیام، سوال، گزارش خرابی یا پیگیری سفارش خود را در قالب <b>یک پیام</b> (متن، تصویر یا فایل) ارسال کنید.\n"
        "پیام شما مستقیماً برای مدیریت ارسال خواهد شد.\n\n"
        "<i>برای بازگشت به منوی اصلی، دکمه «❌ انصراف» را بزنید:</i>",
        reply_markup=get_cancel_keyboard(),
    )


@router.message(F.text == "💬 پشتیبانی")
async def start_support_from_menu(message: Message, state: FSMContext) -> None:
    """ورود به حالت ارسال پیام پشتیبانی از طریق منوی اصلی"""
    if message.chat.type != "private" or not message.from_user:
        return

    await _prompt_support_message(message, state)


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
                combined = f"{admin_header}\n{html.escape(message.text)}"
                if len(combined) <= 4096:
                    await bot.send_message(chat_id=admin_id, text=combined, disable_web_page_preview=True)
                else:
                    await bot.send_message(chat_id=admin_id, text=admin_header)
                    await message.copy_to(chat_id=admin_id)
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

        