import time
import logging
from typing import Any, Awaitable, Callable, Dict
from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Message, CallbackQuery

from config import ADMIN_IDS
from database.repositories import register_user_if_new

logger = logging.getLogger(__name__)

# کش ۵ دقیقه‌ای برای جلوگیری از تراکنش‌های مکرر نوشتن در SQLite روی هر کلیک کاربر
_user_sync_cache: dict[int, float] = {}
USER_SYNC_TTL = 300.0


class AuthMiddleware(BaseMiddleware):
    """
    میدلور بهینه‌شده احراز هویت و ثبت پایه کاربران:
    1. تشخیص ادمین بودن کاربر از روی ADMIN_IDS و تزریق is_admin به هندلرها
    2. ثبت یا به‌روزرسانی اطلاعات پایه کاربر در چت خصوصی با کش ۵ دقیقه‌ای (حذف بار اضافی SQLite)
    3. محافظت کامل از دستورها و کال‌بک‌های پنل مدیریت در برابر کاربران غیر ادمین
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

        # نادیده گرفتن آپدیت‌های سیستمی یا ربات‌ها
        if user is None or user.is_bot:
            return await handler(event, data)

        # پاسخ فوری به دکمه‌های نمایشی غیرفعال (مثل شماره‌گذار صفحه)
        if isinstance(event, CallbackQuery) and event.data == "noop":
            await event.answer()
            return None

        is_admin = user.id in ADMIN_IDS
        data["is_admin"] = is_admin

        # جلوگیری از دسترسی کاربران عادی به بخش‌های مدیریتی در سطح میدلور
        if not is_admin:
            if isinstance(event, Message) and event.text:
                txt_lower = event.text.strip().lower()
                if txt_lower == "⚙️ پنل مدیریت" or txt_lower.startswith("/admin"):
                    return None
            elif isinstance(event, CallbackQuery) and event.data:
                if event.data.startswith("admin:"):
                    await event.answer("⛔ شما دسترسی مدیریت ندارید.", show_alert=True)
                    return None

        # ثبت/به‌روزرسانی اطلاعات پایه کاربر فقط در چت خصوصی و با کش ۵ دقیقه‌ای
        # توجه: دستور /start مستقیماً در هندلر start.py با پارامتر دعوت‌کننده ثبت می‌شود
        is_start_command = (
            isinstance(event, Message)
            and event.text is not None
            and event.text.strip().lower().startswith("/start")
        )

        if chat_type == "private" and not is_start_command:
            now = time.monotonic()
            last_sync = _user_sync_cache.get(user.id, 0.0)
            if now - last_sync >= USER_SYNC_TTL:
                try:
                    await register_user_if_new(
                        user_id=user.id,
                        full_name=user.full_name,
                        username=user.username,
                        referred_by=None,
                    )
                    _user_sync_cache[user.id] = now
                except Exception as e:
                    logger.error(f"خطا در ثبت/به‌روزرسانی کاربر {user.id} در AuthMiddleware: {e}")

        return await handler(event, data)

    