import html
import logging
from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from database.repositories import get_latest_discounts
from bot.keyboards.user_kb import get_pagination_keyboard

logger = logging.getLogger(__name__)
router = Router(name="discount_router")

DISCOUNTS_PER_PAGE = 5
MAX_TELEGRAM_MESSAGE_LEN = 3950


def _smart_truncate(text: str, max_len: int = 420) -> str:
    """برش هوشمند متن روی مرز کلمات برای جلوگیری از نصفه ماندن کلمات یا لینک‌ها"""
    if len(text) <= max_len:
        return text
    cut = text[:max_len].rsplit(" ", 1)[0]
    return (cut if cut else text[:max_len]).rstrip() + "..."


def _build_discounts_message_text(discounts: list[dict], total_count: int, page: int) -> str:
    """ساخت متن پیام حاوی کدهای تخفیف روزانه با اسکیپ ایمن HTML و کنترل طول پیام"""
    start_idx = page * DISCOUNTS_PER_PAGE + 1
    end_idx = page * DISCOUNTS_PER_PAGE + len(discounts)

    header = (
        "🎁 <b>کدهای تخفیف روزانه و فعال</b>\n\n"
        f"📊 تعداد کل کدهای تخفیف فعال: <b>{total_count}</b> عدد | "
        f"نمایش: <b>{start_idx} تا {end_idx}</b>\n"
        "💡 <i>برای کپی شدن کد تخفیف، روی متن ضربه بزنید:</i>\n"
        "────────────────────\n"
    )

    blocks: list[str] = [header]
    current_len = len(header)
    added_count = 0

    for idx, item in enumerate(discounts, start=start_idx):
        raw_code = (item.get("code") or "").strip()
        raw_desc = (
            item.get("clean_text")
            or item.get("description")
            or item.get("raw_text")
            or item.get("text")
            or ""
        ).strip()
        created_at = str(item.get("created_at") or "").strip()

        if not raw_code and not raw_desc:
            continue

        clean_desc = _smart_truncate(raw_desc, max_len=420) if raw_desc else ""

        item_lines = [f"<b>{idx}.</b>"]
        if raw_code:
            item_lines.append(f"🏷 کد تخفیف: <code>{html.escape(raw_code)}</code>")
        if clean_desc:
            item_lines.append(f"📝 {html.escape(clean_desc)}")
        if created_at:
            item_lines.append(f"🕒 ثبت: <code>{html.escape(created_at)}</code>")

        item_block = "\n".join(item_lines) + "\n\n"

        if added_count > 0 and current_len + len(item_block) > MAX_TELEGRAM_MESSAGE_LEN:
            blocks.append("⚠️ <i>به‌دلیل طولانی بودن توضیحات، مابقی کدها در صفحه بعد قابل مشاهده است.</i>")
            break

        blocks.append(item_block)
        current_len += len(item_block)
        added_count += 1

    if added_count == 0:
        return ""

    return "".join(blocks).strip()


@router.message(F.text == "🎁 کدهای تخفیف")
async def show_discounts_first_page(message: Message, state: FSMContext) -> None:
    """نمایش صفحه اول کدهای تخفیف فعال هنگام انتخاب دکمه کدهای تخفیف"""
    if message.chat.type != "private":
        return

    # پاکسازی هرگونه استیت معلق قبلی هنگام جابه‌جایی در منوی اصلی
    await state.clear()

    discounts, total_count = await get_latest_discounts(
        offset=0,
        limit=DISCOUNTS_PER_PAGE,
    )

    if not discounts or total_count == 0:
        await message.answer(
            "⏳ در حال حاضر کد تخفیف فعالی ثبت نشده است.\n"
            "ربات به صورت خودکار کانال‌های تخفیف را رصد می‌کند و کدهای جدید را اینجا قرار می‌دهد."
        )
        return

    text = _build_discounts_message_text(discounts=discounts, total_count=total_count, page=0)
    if not text:
        await message.answer("⏳ در حال حاضر کد تخفیف معتبری برای نمایش وجود ندارد.")
        return

    kb = get_pagination_keyboard(
        prefix="discounts_page",
        page=0,
        total_count=total_count,
        per_page=DISCOUNTS_PER_PAGE,
    )
    await message.answer(text, reply_markup=kb, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("discounts_page:"))
async def paginate_discounts(callback: CallbackQuery) -> None:
    """جابه‌جایی بین صفحات کدهای تخفیف با دکمه‌های صفحه بعد و صفحه قبل"""
    if not callback.data or not callback.message:
        return

    raw_page = callback.data.split(":", maxsplit=1)[1]
    if not raw_page.isdigit():
        await callback.answer("خطا در شماره صفحه.", show_alert=False)
        return

    page = int(raw_page)
    discounts, total_count = await get_latest_discounts(
        offset=page * DISCOUNTS_PER_PAGE,
        limit=DISCOUNTS_PER_PAGE,
    )

    if total_count == 0:
        await callback.answer("کد تخفیف فعالی یافت نشد.", show_alert=True)
        return

    # اصلاح خودکار صفحه در صورت حذف شدن برخی کدهای منقضی‌شده هنگام ورق زدن کاربر
    if not discounts and page > 0:
        page = max(0, (total_count - 1) // DISCOUNTS_PER_PAGE)
        discounts, total_count = await get_latest_discounts(
            offset=page * DISCOUNTS_PER_PAGE,
            limit=DISCOUNTS_PER_PAGE,
        )

    if not discounts:
        await callback.answer("در این صفحه کد تخفیفی یافت نشد.", show_alert=True)
        return

    text = _build_discounts_message_text(discounts=discounts, total_count=total_count, page=page)
    if not text:
        await callback.answer("در این صفحه کد تخفیف معتبری یافت نشد.", show_alert=True)
        return

    kb = get_pagination_keyboard(
        prefix="discounts_page",
        page=page,
        total_count=total_count,
        per_page=DISCOUNTS_PER_PAGE,
    )

    try:
        await callback.message.edit_text(
            text,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as e:
        logger.debug(f"عدم نیاز یا خطای ویرایش پیام کدهای تخفیف: {e}")

    await callback.answer()

    