import html
import logging
from aiogram import Router, F, Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from database.repositories import register_user_if_new, confirm_referral_and_check_reward
from bot.keyboards.user_kb import (
    get_main_menu_keyboard,
    get_sponsor_join_keyboard,
)
from bot.middlewares.force_join import check_user_missing_sponsors

logger = logging.getLogger(__name__)
router = Router(name="start_router")


def _is_private_callback(callback: CallbackQuery) -> bool:
    """اطمینان از اجرا شدن دکمه بررسی عضویت فقط در چت خصوصی"""
    if callback.message is None:
        return True
    chat = getattr(callback.message, "chat", None)
    return chat is None or chat.type == "private"


def _extract_inviter_id(args: str | None, current_user_id: int) -> int | None:
    """استخراج ایمن آیدی دعوت‌کننده از آرگومان /start و جلوگیری از دعوت خود"""
    if not args:
        return None
    clean_arg = args.strip()
    if clean_arg.startswith("ref_"):
        clean_arg = clean_arg[4:]
    if not clean_arg.isascii() or not clean_arg.isdigit():
        return None

    inviter_id = int(clean_arg)
    if inviter_id <= 0 or inviter_id == current_user_id:
        return None
    return inviter_id


def _build_welcome_text(full_name: str) -> str:
    safe_name = html.escape(full_name or "کاربر عزیز")
    return (
        f"👋 سلام <b>{safe_name}</b>، به ربات <b>کانفیگ یاب و پروکسی یاب</b> خوش آمدید!\n\n"
        "🚀 در این ربات می‌توانید به صورت خودکار به جدیدترین موارد زیر دسترسی داشته باشید:\n"
        "• <b>🛡 پروکسی‌های پرسرعت تلگرام</b> (تست‌شده و مرتب بر اساس کمترین پینگ)\n"
        "• <b>🚀 کانفیگ‌های V2Ray رایگان</b> (بررسی‌شده از نظر سلامت اتصال و مرتب بر اساس کمترین پینگ)\n"
        "• <b>🌐 آی‌پی‌های تمیز کلودفلر</b> (تفکیک‌شده برای همراه اول، ایرانسل و مخابرات)\n"
        "• <b>🔎 DNS یاب</b> (رفع تحریم، گیمینگ و عمومی با کپی تک‌لمسی)\n"

        "👇 یکی از گزینه‌های منوی زیر را انتخاب کنید:"
    )


async def _process_referral_verification(bot: Bot, user_id: int) -> None:
    """بررسی تایید نهایی زیرمجموعه و اطلاع‌رسانی پاداش به دعوت‌کننده"""
    try:
        ref_result = await confirm_referral_and_check_reward(user_id)
    except Exception as e:
        logger.error(f"خطا در تایید نهایی زیرمجموعه کاربر {user_id}: {e}", exc_info=True)
        return

    if not ref_result:
        return

    referrer_id = ref_result["referrer_id"]
    new_invites = ref_result["new_invites"]
    reward_granted = ref_result["reward_granted"]
    config_text = ref_result["config_text"]
    out_of_stock = ref_result["out_of_stock"]

    if reward_granted and config_text:
        notify_text = (
            "🎉 <b>تبریک! حدنصاب دعوت شما تکمیل شد!</b>\n\n"
            "⚡ یک عدد <b>کانفیگ اضطراری اختصاصی</b> برای شما صادر شد:\n"
            f"<code>{html.escape(config_text)}</code>"
        )
    elif out_of_stock:
        notify_text = (
            "🎉 <b>حدنصاب دعوت شما تکمیل شد!</b>\n\n"
            "⏳ در حال حاضر مخزن کانفیگ‌های اضطراری در حال شارژ است؛ "
            "<b>۱ سهمیه محفوظ</b> برای شما ثبت شد و به محض شارژ به صورت خودکار برایتان ارسال می‌شود."
        )
    else:
        notify_text = (
            "🎉 <b>یک زیرمجموعه جدید با لینک دعوت شما تایید شد!</b>\n"
            f"👥 پیشرفت فعلی شما در این دوره: <b>{new_invites}</b> دعوت موفق"
        )

    try:
        await bot.send_message(chat_id=referrer_id, text=notify_text)
    except Exception as e:
        logger.debug(f"عدم امکان ارسال اعلان زیرمجموعه برای {referrer_id}: {e}")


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

    await register_user_if_new(
        user_id=user.id,
        full_name=user.full_name or "",
        username=user.username,
        referred_by=inviter_id,
    )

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

    # در صورت عضویت کامل در اسپانسر (یا نبود اسپانسر)، تایید نهایی زیرمجموعه انجام می‌شود
    await _process_referral_verification(bot, user.id)

    await message.answer(
        _build_welcome_text(user.full_name or ""),
        reply_markup=get_main_menu_keyboard(is_admin=is_admin),
    )


@router.callback_query(F.data == "check_sponsor_sub")
async def callback_check_sponsor_sub(
    callback: CallbackQuery,
    bot: Bot,
    is_admin: bool = False,
) -> None:
    """تایید مجدد عضویت اسپانسر (لایه دوم امنیتی مستقیم علاوه بر ForceJoinMiddleware)"""
    if not callback.from_user or not _is_private_callback(callback):
        return

    if not is_admin:
        missing_sponsors = await check_user_missing_sponsors(
            bot=bot,
            user_id=callback.from_user.id,
            bypass_cache=True,
        )
        if missing_sponsors:
            await callback.answer("❌ هنوز در تمام کانال‌های اسپانسر عضو نشده‌اید!", show_alert=True)
            join_text = (
                "🔒 <b>قفل عضویت اسپانسر</b>\n\n"
                "برای استفاده رایگان از امکانات ربات، ابتدا در کانال‌های زیر عضو شوید و سپس روی دکمه "
                "<b>«✅ عضو شدم | بررسی مجدد»</b> بزنید:"
            )
            kb = get_sponsor_join_keyboard(missing_sponsors)
            if isinstance(callback.message, Message):
                try:
                    await callback.message.edit_text(join_text, reply_markup=kb)
                except TelegramBadRequest:
                    pass
            return

    await _process_referral_verification(bot, callback.from_user.id)
    await callback.answer("✅ عضویت شما تایید شد! خوش آمدید.", show_alert=False)

    welcome_text = _build_welcome_text(callback.from_user.full_name or "")
    menu_kb = get_main_menu_keyboard(is_admin=is_admin)

    if isinstance(callback.message, Message):
        try:
            await callback.message.delete()
        except Exception:
            try:
                await callback.message.edit_text("✅ عضویت شما در کانال‌های اسپانسر تایید شد.")
            except Exception:
                pass
        await callback.message.answer(welcome_text, reply_markup=menu_kb)
    else:
        await bot.send_message(
            chat_id=callback.from_user.id,
            text=welcome_text,
            reply_markup=menu_kb,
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

