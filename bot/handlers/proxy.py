import html
import logging
from typing import Optional
from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from config import PROXIES_PER_PAGE, PING_INTERVAL_MINUTES
from database.repositories import get_active_proxies, get_latest_proxy_check_time
from bot.keyboards.user_kb import get_proxies_inline_keyboard

logger = logging.getLogger(__name__)
router = Router(name="proxy_router")


def _filter_valid_proxy_items(proxies: list[dict]) -> list[dict]:
    """فیلتر کردن پروکسی‌هایی که URL آن‌ها کاملاً استاندارد و بدون فاصله یا کاراکتر خراب است"""
    valid_items: list[dict] = []
    for item in proxies:
        url = (item.get("url") or "").strip()
        if not url or " " in url or "\n" in url:
            continue
        if url.startswith(("https://t.me/proxy?", "http://t.me/proxy?", "tg://proxy?")):
            valid_items.append({**item, "url": url})
    return valid_items


def _format_check_time(ts_str: Optional[str]) -> str:
    """استخراج ساعت و دقیقه خوانا (HH:MM) از زمان آخرین تست سلامت"""
    if not ts_str or not ts_str.strip():
        return ""
    clean = ts_str.strip()
    parts = clean.split(" ")
    if len(parts) >= 2 and len(parts[1]) >= 5:
        return parts[1][:5]
    return clean[:16]


def _build_proxy_message_text(
    total_count: int,
    page: int,
    last_check_time: Optional[str] = None,
) -> str:
    start_idx = page * PROXIES_PER_PAGE + 1
    end_idx = min((page + 1) * PROXIES_PER_PAGE, total_count)

    time_display = _format_check_time(last_check_time)
    time_line = (
        f"🕒 آخرین تست سلامت: <b>{html.escape(time_display)}</b> (به وقت تهران)\n"
        if time_display
        else ""
    )

    return (
        "🛡 <b>پروکسی‌های فعال و تست‌شده تلگرام</b>\n\n"
        f"✅ تمامی پروکسی‌ها هر <b>{PING_INTERVAL_MINUTES} دقیقه</b> یک‌بار تست سلامت می‌شوند و پروکسی‌های غیرفعال به‌صورت خودکار حذف می‌گردند.\n"
        f"{time_line}"
        f"📊 تعداد کل پروکسی‌های فعال: <b>{total_count}</b> عدد | "
        f"نمایش: <b>{start_idx} تا {end_idx}</b>\n\n"
        "👇 برای اتصال فوری، روی هر دکمه کلیک کنید:"
    )


@router.message(F.text == "🛡 دریافت پروکسی")
async def show_proxies_first_page(message: Message, state: FSMContext) -> None:
    """نمایش صفحه اول (۲۰ پروکسی فعال) هنگام انتخاب دکمه دریافت پروکسی"""
    if message.chat.type != "private":
        return

    # پاکسازی هرگونه استیت معلق قبلی هنگام جابه‌جایی در منوی اصلی
    await state.clear()

    raw_proxies, total_count = await get_active_proxies(
        offset=0,
        limit=PROXIES_PER_PAGE,
    )
    proxies = _filter_valid_proxy_items(raw_proxies)

    if not proxies or total_count == 0:
        await message.answer(
            "⏳ در حال حاضر پروکسی فعالی در دیتابیس موجود نیست.\n"
            "اسکرپر به صورت ۲۴ ساعته در حال جمع‌آوری و تست پروکسی‌های جدید است؛ لطفاً چند دقیقه دیگر مجدداً امتحان کنید."
        )
        return

    last_check = await get_latest_proxy_check_time()
    text = _build_proxy_message_text(
        total_count=total_count,
        page=0,
        last_check_time=last_check,
    )
    kb = get_proxies_inline_keyboard(
        proxies=proxies,
        page=0,
        total_count=total_count,
        per_page=PROXIES_PER_PAGE,
    )
    await message.answer(text, reply_markup=kb, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("proxies_page:"))
async def paginate_proxies(callback: CallbackQuery) -> None:
    """جابه‌جایی بین صفحات پروکسی‌ها با دکمه‌های صفحه بعد و صفحه قبل"""
    if not callback.data or not callback.message:
        return

    raw_page = callback.data.split(":", maxsplit=1)[1]
    if not raw_page.isdigit():
        await callback.answer("خطا در شماره صفحه.", show_alert=False)
        return

    page = int(raw_page)
    raw_proxies, total_count = await get_active_proxies(
        offset=page * PROXIES_PER_PAGE,
        limit=PROXIES_PER_PAGE,
    )

    if total_count == 0:
        await callback.answer("پروکسی فعالی یافت نشد.", show_alert=True)
        return

    # اگر در فاصله کلیک کاربر برخی پروکسی‌ها حذف شده باشند و شماره صفحه از محدوده خارج شود
    if not raw_proxies and page > 0:
        page = max(0, (total_count - 1) // PROXIES_PER_PAGE)
        raw_proxies, total_count = await get_active_proxies(
            offset=page * PROXIES_PER_PAGE,
            limit=PROXIES_PER_PAGE,
        )

    proxies = _filter_valid_proxy_items(raw_proxies)
    if not proxies:
        await callback.answer("در این صفحه پروکسی معتبری یافت نشد.", show_alert=True)
        return

    last_check = await get_latest_proxy_check_time()
    text = _build_proxy_message_text(
        total_count=total_count,
        page=page,
        last_check_time=last_check,
    )
    kb = get_proxies_inline_keyboard(
        proxies=proxies,
        page=page,
        total_count=total_count,
        per_page=PROXIES_PER_PAGE,
    )

    try:
        await callback.message.edit_text(
            text,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as e:
        logger.debug(f"عدم نیاز یا خطای ویرایش پیام پروکسی‌ها: {e}")

    await callback.answer()

    