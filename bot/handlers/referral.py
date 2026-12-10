import html
import logging
from aiogram import Router, F, Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from database.repositories import (
    get_user_referral_stats,
    claim_emergency_config_for_user,
)
from bot.keyboards.user_kb import get_referral_keyboard

logger = logging.getLogger(__name__)
router = Router(name="referral_router")

REFERRALS_PER_REWARD = 3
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


def _build_referral_dashboard_text(stats: dict, invite_link: str) -> str:
    """ساخت متن داشبورد زیرمجموعه‌گیری و وضعیت سهمیه کانفیگ اضطراری"""
    total_refs = int(stats.get("referral_count", 0))
    claimed = int(stats.get("emergency_configs_claimed", 0))
    unlocked_total = total_refs // REFERRALS_PER_REWARD
    available = int(stats.get("available_emergency_quota", max(0, unlocked_total - claimed)))
    remaining_for_next = int(
        stats.get("next_reward_remaining", REFERRALS_PER_REWARD - (total_refs % REFERRALS_PER_REWARD))
    )

    return (
        "👥 <b>سیستم زیرمجموعه‌گیری و دریافت کانفیگ اضطراری ویژه</b>\n\n"
        f"🎁 با دعوت هر <b>{REFERRALS_PER_REWARD} نفر</b> از دوستان خود به ربات، یک <b>کانفیگ اضطراری پرسرعت و اختصاصی</b> "
        "(مخصوص مواقع اختلال شدید اینترنت) هدیه بگیرید!\n\n"
        "📊 <b>وضعیت حساب دعوت شما:</b>\n"
        f"• تعداد کل دعوت‌های موفق: <b>{total_refs}</b> نفر\n"
        f"• کل کانفیگ‌های جایزه آزادشده: <b>{unlocked_total}</b> عدد\n"
        f"• کانفیگ‌های دریافت‌شده تاکنون: <b>{claimed}</b> عدد\n"
        f"• ⚡ <b>سهمیه آماده دریافت الان: {available} عدد</b>\n"
        f"• 🎯 دعوت باقی‌مانده تا جایزه بعدی: <b>{remaining_for_next}</b> نفر\n\n"
        "📌 <i>نکته: فقط کاربرانی که برای اولین بار وارد ربات می‌شوند به عنوان زیرمجموعه معتبر شما ثبت می‌گردند.</i>\n\n"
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

    stats = await get_user_referral_stats(user_id)
    text = _build_referral_dashboard_text(stats=stats, invite_link=invite_link)

    await message.answer(
        text,
        reply_markup=get_referral_keyboard(invite_link),
        disable_web_page_preview=True,
    )


@router.callback_query(F.data == "claim_emergency_config")
async def handle_claim_emergency_config(callback: CallbackQuery, bot: Bot) -> None:
    """تحویل اتمیک کانفیگ اضطراری به کاربر در صورت داشتن سهمیه آزاد"""
    if not callback.from_user:
        return

    user_id = callback.from_user.id

    # جلوگیری از پردازش هم‌زمان کلیک‌های رگباری یک کاربر
    if user_id in _active_claim_users:
        await callback.answer("⏳ درخواست شما در حال بررسی است، لطفاً صبر کنید...", show_alert=False)
        return

    _active_claim_users.add(user_id)
    try:
        result = await claim_emergency_config_for_user(user_id=user_id)
        reason = result.get("reason")

        if reason == "no_quota":
            stats = await get_user_referral_stats(user_id)
            needed = int(stats.get("next_reward_remaining", REFERRALS_PER_REWARD))
            await callback.answer(
                f"❌ سهمیه قابل دریافت ندارید! به {needed} دعوت جدید دیگر نیاز دارید.",
                show_alert=True,
            )
            return

        if reason == "empty_pool":
            await callback.answer(
                "⏳ مخزن کانفیگ‌های اضطراری موقتاً تمام شده است و سهمیه شما کاملاً محفوظ مانده است.\n"
                "لطفاً کمی بعد مجدداً امتحان کنید یا به پشتیبانی پیام دهید.",
                show_alert=True,
            )
            return

        if result.get("success") and result.get("config_uri"):
            config_uri = html.escape(result["config_uri"].strip())
            await callback.answer("✅ کانفیگ اضطراری اختصاصی شما صادر شد!", show_alert=False)

            if callback.message:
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
                    updated_stats = await get_user_referral_stats(user_id)
                    updated_text = _build_referral_dashboard_text(
                        stats=updated_stats,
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

        await callback.answer("❌ خطایی در دریافت کانفیگ رخ داد. لطفاً مجدداً تلاش کنید.", show_alert=True)
    finally:
        _active_claim_users.discard(user_id)

        