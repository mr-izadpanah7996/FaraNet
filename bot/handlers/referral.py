import html
import logging
from aiogram import Router, F, Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from config import REFERRAL_TARGET
from database.repositories import (
    get_user,
    get_referral_details_for_user,
    claim_pending_rewards_for_users,
)
from bot.keyboards.user_kb import get_referral_keyboard

logger = logging.getLogger(__name__)
router = Router(name="referral_router")

_cached_bot_username: str | None = None
_active_claim_users: set[int] = set()


async def _get_bot_username(bot: Bot) -> str:
    """دریافت و کش کردن یوزرنیم ربات برای ساخت لینک اختصاصی دعوت"""
    global _cached_bot_username
    if _cached_bot_username:
        return _cached_bot_username
    me = await bot.get_me()
    _cached_bot_username = me.username or ""
    return _cached_bot_username


async def _collect_user_referral_snapshot(user_id: int) -> dict:
    """ترکیب اطلاعات جدول users و جزئیات دعوت‌های تاییدشده/منتظر تایید"""
    user_row = await get_user(user_id) or {}
    details = await get_referral_details_for_user(referrer_id=user_id)

    verified_total = int(user_row.get("total_invites_count", 0))
    current_cycle_invites = int(user_row.get("valid_invites_count", 0))
    pending_rewards = int(user_row.get("pending_rewards", 0))
    total_clicked = int(details.get("total_joined_via_link", 0))
    unverified = int(details.get("unverified_count", 0))

    unlocked_total = verified_total // REFERRAL_TARGET
    claimed_count = max(0, unlocked_total - pending_rewards)
    remaining_for_next = max(1, REFERRAL_TARGET - (current_cycle_invites % REFERRAL_TARGET))

    return {
        "verified_total": verified_total,
        "total_clicked": total_clicked,
        "unverified": unverified,
        "unlocked_total": unlocked_total,
        "claimed_count": claimed_count,
        "pending_rewards": pending_rewards,
        "remaining_for_next": remaining_for_next,
    }


def _build_referral_dashboard_text(snap: dict, invite_link: str) -> str:
    """ساخت متن داشبورد زیرمجموعه‌گیری و وضعیت سهمیه کانفیگ اضطراری"""
    return (
        "👥 <b>سیستم زیرمجموعه‌گیری و دریافت کانفیگ اضطراری ویژه</b>\n\n"
        f"🎁 با دعوت هر <b>{REFERRAL_TARGET} نفر</b> از دوستان خود به ربات، یک <b>کانفیگ اضطراری پرسرعت و اختصاصی</b> "
        "(مخصوص مواقع اختلال شدید اینترنت) هدیه بگیرید!\n\n"
        "📊 <b>وضعیت حساب دعوت شما:</b>\n"
        f"• کل ورودها با لینک شما: <b>{snap['total_clicked']}</b> نفر\n"
        f"• دعوت‌های موفق و تاییدشده: <b>{snap['verified_total']}</b> نفر\n"
        f"• در انتظار تایید عضویت اسپانسر: <b>{snap['unverified']}</b> نفر\n"
        f"• کل کانفیگ‌های جایزه آزادشده: <b>{snap['unlocked_total']}</b> عدد\n"
        f"• کانفیگ‌های تحویل‌شده تاکنون: <b>{snap['claimed_count']}</b> عدد\n"
        f"• ⚡ <b>سهمیه محفوظ در صف تحویل: {snap['pending_rewards']} عدد</b>\n"
        f"• 🎯 دعوت باقی‌مانده تا جایزه بعدی: <b>{snap['remaining_for_next']}</b> نفر\n\n"
        "📌 <i>نکته: فقط کاربرانی که برای اولین بار وارد ربات می‌شوند و در کانال‌های اسپانسر عضو شوند به عنوان زیرمجموعه معتبر ثبت می‌گردند.</i>\n\n"
        "🔗 <b>لینک دعوت اختصاصی شما (برای کپی ضربه بزنید):</b>\n"
        f"<code>{html.escape(invite_link)}</code>"
    )


@router.message(F.text == "👥 زیرمجموعه‌گیری و کانفیگ ویژه")
async def show_referral_section(message: Message, bot: Bot, state: FSMContext) -> None:
    """نمایش داشبورد زیرمجموعه‌گیری و لینک دعوت اختصاصی کاربر"""
    if message.chat.type != "private" or not message.from_user:
        return

    # پاکسازی هرگونه استیت معلق قبلی هنگام جابه‌جایی در منوی اصلی
    await state.clear()

    user_id = message.from_user.id
    bot_username = await _get_bot_username(bot)
    invite_link = f"https://t.me/{bot_username}?start={user_id}"

    snap = await _collect_user_referral_snapshot(user_id)
    text = _build_referral_dashboard_text(snap=snap, invite_link=invite_link)

    await message.answer(
        text,
        reply_markup=get_referral_keyboard(invite_link),
        disable_web_page_preview=True,
    )


@router.callback_query(F.data == "claim_emergency_config")
async def handle_claim_emergency_config(callback: CallbackQuery, bot: Bot) -> None:
    """تحویل اتمیک کانفیگ اضطراری به کاربر در صورت داشتن سهمیه محفوظ و موجودی مخزن"""
    if not callback.from_user:
        return

    user_id = callback.from_user.id

    # جلوگیری از پردازش هم‌زمان کلیک‌های رگباری یک کاربر
    if user_id in _active_claim_users:
        await callback.answer("⏳ درخواست شما در حال بررسی است، لطفاً صبر کنید...", show_alert=False)
        return

    _active_claim_users.add(user_id)
    try:
        # آزادسازی سهمیه‌های محفوظ در صورت شارژ مخزن توسط ادمین
        delivered_pairs = await claim_pending_rewards_for_users()
        user_configs: list[str] = []

        for target_uid, cfg_uri in delivered_pairs:
            if target_uid == user_id:
                user_configs.append(cfg_uri)
            else:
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

        if user_configs:
            await callback.answer("✅ کانفیگ اضطراری اختصاصی شما صادر شد!", show_alert=False)
            if callback.message:
                for raw_uri in user_configs:
                    config_uri = html.escape(raw_uri.strip())
                    await callback.message.answer(
                        "⚡ <b>کانفیگ اضطراری اختصاصی شما آماده است!</b>\n\n"
                        "⚠️ <i>این کانفیگ منحصراً برای شما از مخزن ویژه خارج شده است؛ لطفاً آن را در جای امنی ذخیره کنید:</i>\n\n"
                        f"<code>{config_uri}</code>",
                        disable_web_page_preview=True,
                    )

                # بروزرسانی آمار داشبورد در پیام قبلی
                try:
                    bot_username = await _get_bot_username(bot)
                    invite_link = f"https://t.me/{bot_username}?start={user_id}"
                    updated_snap = await _collect_user_referral_snapshot(user_id)
                    updated_text = _build_referral_dashboard_text(
                        snap=updated_snap,
                        invite_link=invite_link,
                    )
                    await callback.message.edit_text(
                        updated_text,
                        reply_markup=get_referral_keyboard(invite_link),
                        disable_web_page_preview=True,
                    )
                except TelegramBadRequest:
                    pass
            return

        snap = await _collect_user_referral_snapshot(user_id)
        if snap["pending_rewards"] > 0:
            await callback.answer(
                "⏳ مخزن کانفیگ‌های اضطراری موقتاً تمام شده است و سهمیه شما کاملاً محفوظ مانده است.\n"
                "به محض شارژ مخزن توسط مدیریت، کانفیگ به صورت خودکار برایتان ارسال می‌شود.",
                show_alert=True,
            )
            return

        needed = snap["remaining_for_next"]
        await callback.answer(
            f"❌ سهمیه قابل دریافت ندارید! به {needed} دعوت موفق جدید نیاز دارید.",
            show_alert=True,
        )
    finally:
        _active_claim_users.discard(user_id)

        