import html
import logging
from aiogram import Router, F, Bot
from aiogram.filters import CommandStart, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from database.repositories import register_or_get_user
from bot.keyboards.user_kb import (
    get_main_menu_keyboard,
    get_sponsor_join_keyboard,
)
from bot.middlewares.force_join import check_user_missing_sponsors

logger = logging.getLogger(__name__)
router = Router(name="start_router")


def _extract_inviter_id(args: str | None, current_user_id: int) -> int | None:
    """استخراج ایمن آیدی دعوت‌کننده از آرگومان /start و جلوگیری از دعوت خود"""
    if not args:
        return None
    clean_arg = args.strip()
    if clean_arg.startswith("ref_"):
        clean_arg = clean_arg[4:]
    if not clean_arg.isdigit():
        return None

    inviter_id = int(clean_arg)
    if inviter_id <= 0 or inviter_id == current_user_id:
        return None
    return inviter_id


def _build_welcome_text(full_name: str) -> str:
    safe_name = html.escape(full_name or "کاربر عزیز")
    return (
        f"👋 سلام <b>{safe_name}</b>، به ربات <b>فرا نت (FaraNet)</b> خوش آمدید!\n\n"
        "🚀 در این ربات می‌توانید به صورت کاملاً رایگان و خودکار به جدیدترین موارد زیر دسترسی داشته باشید:\n"
        "• <b>🛡 پروکسی‌های پرسرعت تلگرام</b> (تست‌شده و مرتب بر اساس کمترین پینگ)\n"
        "• <b>🚀 کانفیگ‌های V2Ray</b> (بررسی‌شده از نظر سلامت اتصال)\n"
        "• <b>🌐 آی‌پی‌های تمیز کلودفلر</b> (تفکیک‌شده برای همراه اول، ایرانسل و مخابرات)\n"
        "• <b>🎁 کدهای تخفیف روزانه</b>\n\n"
        "👇 یکی از گزینه‌های منوی زیر را انتخاب کنید:"
    )


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    command: CommandObject,
    bot: Bot,
    state: FSMContext,
    is_admin: bool = False,
) -> None:
    """مدیریت دستور /start، ثبت زیرمجموعه ضدتقلب و بررسی عضویت اسپانسر"""
    if message.chat.type != "private" or not message.from_user:
        return

    # پاکسازی هرگونه استیت قبلی
    await state.clear()

    user = message.from_user
    inviter_id = _extract_inviter_id(command.args, user.id)

    reg_result = await register_or_get_user(
        user_id=user.id,
        username=user.username,
        full_name=user.full_name,
        invited_by=inviter_id,
    )

    # اطلاع‌رسانی به دعوت‌کننده در صورت ثبت زیرمجموعه معتبر جدید
    if reg_result.get("referral_counted") and inviter_id:
        new_count = reg_result.get("inviter_total_referrals", 0)
        unlocked_now = reg_result.get("emergency_quota_unlocked", False)
        try:
            notify_text = (
                f"🎉 <b>یک زیرمجموعه جدید با لینک دعوت شما عضو شد!</b>\n"
                f"👥 تعداد کل دعوت‌های موفق شما: <b>{new_count}</b> نفر"
            )
            if unlocked_now:
                notify_text += (
                    "\n\n⚡ <b>تبریک!</b> سهمیه دریافت <b>کانفیگ اضطراری اختصاصی</b> برای شما فعال شد.\n"
                    "از منوی «👥 زیرمجموعه‌گیری و کانفیگ ویژه» می‌توانید آن را دریافت کنید."
                )
            await bot.send_message(chat_id=inviter_id, text=notify_text)
        except Exception as e:
            logger.debug(f"عدم امکان ارسال اعلان زیرمجموعه به {inviter_id}: {e}")

    # بررسی عضویت اجباری اسپانسر (به جز ادمین‌ها)
    if not is_admin:
        missing_sponsors = await check_user_missing_sponsors(bot, user.id, bypass_cache=True)
        if missing_sponsors:
            join_text = (
                f"👋 سلام <b>{html.escape(user.full_name or 'کاربر عزیز')}</b>!\n\n"
                "🔒 برای فعال‌سازی ربات و استفاده رایگان از پروکسی‌ها و کانفیگ‌ها، ابتدا در کانال‌های زیر عضو شوید "
                "و سپس روی دکمه <b>«✅ عضو شدم | بررسی مجدد»</b> بزنید:"
            )
            await message.answer(
                join_text,
                reply_markup=get_sponsor_join_keyboard(missing_sponsors),
            )
            return

    await message.answer(
        _build_welcome_text(user.full_name),
        reply_markup=get_main_menu_keyboard(is_admin=is_admin),
    )


@router.callback_query(F.data == "check_sponsor_sub")
async def callback_check_sponsor_sub(
    callback: CallbackQuery,
    is_admin: bool = False,
) -> None:
    """تایید مجدد عضویت اسپانسر پس از عبور از ForceJoinMiddleware"""
    if not callback.from_user:
        return

    await callback.answer("✅ عضویت شما تایید شد! خوش آمدید.", show_alert=False)

    if callback.message:
        try:
            await callback.message.delete()
        except Exception:
            try:
                await callback.message.edit_text("✅ عضویت شما در کانال‌های اسپانسر تایید شد.")
            except Exception:
                pass

        await callback.message.answer(
            _build_welcome_text(callback.from_user.full_name),
            reply_markup=get_main_menu_keyboard(is_admin=is_admin),
        )


@router.message(F.text == "❌ انصراف")
async def cancel_current_action(
    message: Message,
    state: FSMContext,
    is_admin: bool = False,
) -> None:
    """لغو عملیات جاری (FSM) و بازگشت به منوی اصلی"""
    if message.chat.type != "private":
        return

    current_state = await state.get_state()
    await state.clear()

    msg_text = "✅ عملیات لغو شد و به منوی اصلی بازگشتید." if current_state else "🏠 منوی اصلی ربات:"
    await message.answer(
        msg_text,
        reply_markup=get_main_menu_keyboard(is_admin=is_admin),
    )

    