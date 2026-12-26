import time
import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict
from aiogram import BaseMiddleware, Bot
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import TelegramObject, Message, CallbackQuery

from database.repositories import get_sponsor_channels
from bot.keyboards.user_kb import get_sponsor_join_keyboard

logger = logging.getLogger(__name__)

# کش تایید عضویت برای جلوگیری از ارسال مکرر get_chat_member و جلوگیری از FloodWait تلگرام
_verified_member_cache: dict[int, float] = {}
VERIFIED_CACHE_TTL = 60.0


def invalidate_sponsor_cache(user_id: int) -> None:
    """پاک کردن کش تایید عضویت کاربر (مثلاً هنگام تغییر لیست اسپانسرها توسط ادمین)"""
    _verified_member_cache.pop(user_id, None)


def clear_all_sponsor_cache() -> None:
    """پاک کردن کل کش تایید عضویت پس از افزودن اسپانسر جدید توسط ادمین"""
    _verified_member_cache.clear()


def _parse_chat_target(raw_chat_id: str) -> int | str:
    """تبدیل شناسه کانال اسپانسر به عدد یا یوزرنیم استاندارد برای متد get_chat_member"""
    clean = (raw_chat_id or "").strip()
    if clean.lstrip("-").isdigit():
        return int(clean)
    if not clean.startswith("@"):
        return f"@{clean}"
    return clean


async def check_user_missing_sponsors(
    bot: Bot,
    user_id: int,
    bypass_cache: bool = False,
) -> list[dict]:
    """
    بررسی عضویت کاربر در تمام کانال‌های اسپانسر فعال.
    - در صورت عضویت کامل، نتیجه تا ۶۰ ثانیه کش می‌شود تا فشار API روی تلگرام به حداقل برسد.
    - در صورت کلیک روی دکمه بررسی مجدد (bypass_cache=True)، استعلام مستقیم انجام می‌شود.
    """
    sponsors = await get_sponsor_channels()
    if not sponsors:
        return []

    now = time.monotonic()
    if not bypass_cache:
        cached_at = _verified_member_cache.get(user_id, 0.0)
        if now - cached_at < VERIFIED_CACHE_TTL:
            return []

    async def _check_single(sp: dict) -> dict | None:
        target = _parse_chat_target(sp["chat_id"])
        try:
            member = await bot.get_chat_member(chat_id=target, user_id=user_id)
            if member.status in (
                ChatMemberStatus.CREATOR,
                ChatMemberStatus.ADMINISTRATOR,
                ChatMemberStatus.MEMBER,
            ):
                return None
            if member.status == ChatMemberStatus.RESTRICTED and getattr(member, "is_member", False):
                return None
            return sp
        except Exception as e:
            logger.warning(f"خطا در بررسی عضویت کاربر {user_id} در اسپانسر {target}: {e}")
            # در حالت امن (Fail-closed)، تا وقتی عضویت تایید نشده اجازه عبور داده نمی‌شود
            return sp

    results = await asyncio.gather(*[_check_single(sp) for sp in sponsors])
    missing = [sp for sp in results if sp is not None]

    if not missing:
        _verified_member_cache[user_id] = now
    else:
        _verified_member_cache.pop(user_id, None)

    return missing


class ForceJoinMiddleware(BaseMiddleware):
    """
    میدلور بهینه‌شده قفل عضویت اجباری اسپانسر:
    - فقط در چت خصوصی اجرا می‌شود و ادمین‌ها را معاف می‌کند.
    - برای /start اجازه می‌دهد ابتدا لینک دعوت در start.py ثبت شود.
    - در صورت عدم عضویت، بدون اسپم پیام تکراری، دکمه‌های عضویت را نمایش می‌دهد.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        user = None
        chat_type = None

        if isinstance(event, Message):
            user = event.from_user
            chat_type = event.chat.type if event.chat else None
        elif isinstance(event, CallbackQuery):
            user = event.from_user
            chat_type = event.message.chat.type if event.message and event.message.chat else "private"

        if user is None or user.is_bot or chat_type != "private":
            return await handler(event, data)

        # ادمین‌ها از قفل عضویت اجباری معاف هستند
        if data.get("is_admin", False):
            return await handler(event, data)

        # دستور /start ابتدا به هندلر start.py می‌رود تا لینک دعوت ثبت شود
        if isinstance(event, Message) and event.text:
            if event.text.strip().lower().startswith("/start"):
                return await handler(event, data)

        is_recheck_btn = (
            isinstance(event, CallbackQuery) and event.data == "check_sponsor_sub"
        )

        bot: Bot = data["bot"]
        missing_sponsors = await check_user_missing_sponsors(
            bot=bot,
            user_id=user.id,
            bypass_cache=is_recheck_btn,
        )

        if missing_sponsors:
            join_text = (
                "🔒 <b>قفل عضویت اسپانسر</b>\n\n"
                "برای استفاده رایگان از امکانات ربات، ابتدا در کانال‌های زیر عضو شوید و سپس روی دکمه "
                "<b>«✅ عضو شدم | بررسی مجدد»</b> بزنید:"
            )
            kb = get_sponsor_join_keyboard(missing_sponsors)

            if isinstance(event, CallbackQuery):
                await event.answer("❌ هنوز در تمام کانال‌های اسپانسر عضو نشده‌اید!", show_alert=True)
                if event.message:
                    try:
                        await event.message.edit_text(join_text, reply_markup=kb)
                    except TelegramBadRequest:
                        # اگر متن و دکمه‌ها دقیقاً مثل قبل باشد، پیام تکراری ارسال نمی‌شود
                        pass
            elif isinstance(event, Message):
                await event.answer(join_text, reply_markup=kb)

            return None

        return await handler(event, data)

    