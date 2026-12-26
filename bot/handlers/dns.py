import html
import logging
from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from database.repositories import get_dns_servers
from bot.keyboards.user_kb import get_dns_categories_keyboard

logger = logging.getLogger(__name__)
router = Router(name="dns_router")

CATEGORY_TITLES: dict[str, str] = {
    "anti_sanction": "🛡 رفع تحریم",
    "gaming": "🎮 گیمینگ",
    "general": "🌐 عمومی و ضدتبلیغ",
}


def _build_dns_text(category: str, dns_list: list[dict]) -> str:
    """ساخت متن حاوی سرورهای DNS با قابلیت کپی تک‌لمسی و نمایش وضعیت پینگ"""
    cat_title = CATEGORY_TITLES.get(category, category)

    valid_rows: list[str] = []
    last_updated: str = ""

    for item in dns_list:
        name = (item.get("name") or "").strip()
        primary_ip = (item.get("primary_ip") or "").strip()
        secondary_ip = (item.get("secondary_ip") or "").strip()
        if not primary_ip:
            continue

        ping_ms = int(item.get("ping_ms") or 0)
        if not last_updated and item.get("updated_at"):
            last_updated = str(item["updated_at"]).strip()

        idx = len(valid_rows) + 1
        ping_label = f"⚡ <b>{ping_ms}ms</b>" if ping_ms > 0 else "✅ <b>معتبر</b>"
        display_name = html.escape(name) if name else f"DNS #{idx}"

        block = [
            f"<b>{idx}. {display_name}</b>  |  {ping_label}",
            f"   🔹 DNS اول: <code>{html.escape(primary_ip)}</code>",
        ]
        if secondary_ip:
            block.append(f"   🔸 DNS دوم: <code>{html.escape(secondary_ip)}</code>")

        valid_rows.append("\n".join(block))

    if not valid_rows:
        return ""

    header_lines = [
        f"🔎 <b>لیست سرورهای DNS — {cat_title}</b>\n",
        "✅ به‌روزرسانی خودکار از منابع معتبر گیت‌هاب.",
    ]
    if last_updated:
        header_lines.append(f"🕒 آخرین به‌روزرسانی: <code>{html.escape(last_updated)}</code>")

    header_lines.extend([
        "💡 <i>برای کپی شدن هر آی‌پی DNS، روی آن ضربه بزنید:</i>",
        "────────────────────",
    ])

    footer = "\n🔄 <i>برای مشاهده دسته‌بندی دیگر، از دکمه‌های زیر استفاده کنید:</i>"
    return "\n".join(header_lines) + "\n" + "\n\n".join(valid_rows) + "\n" + footer


@router.message(F.text == "🔎 DNS یاب")
async def show_dns_menu(message: Message, state: FSMContext) -> None:
    """نمایش منوی انتخاب دسته‌بندی برای دریافت سرورهای DNS"""
    if message.chat.type != "private":
        return

    await state.clear()

    await message.answer(
        "🔎 <b>بخش DNS یاب (رفع تحریم، گیمینگ و عمومی)</b>\n\n"
        "لطفاً دسته‌بندی مورد نظر خود را انتخاب کنید تا لیست DNSهای معتبر برای شما نمایش داده شود:",
        reply_markup=get_dns_categories_keyboard(),
    )


@router.callback_query(F.data.startswith("dns_cat:"))
async def show_category_dns_servers(callback: CallbackQuery) -> None:
    """نمایش لیست سرورهای DNS مربوط به دسته‌بندی انتخاب‌شده"""
    if not callback.data or not callback.message:
        return

    category = callback.data.split(":", maxsplit=1)[1].strip().lower()
    if category not in CATEGORY_TITLES:
        await callback.answer("❌ دسته‌بندی انتخاب‌شده نامعتبر است.", show_alert=True)
        return

    dns_list = await get_dns_servers(category=category)
    text = _build_dns_text(category=category, dns_list=dns_list)

    if not text:
        await callback.answer(
            "⏳ هنوز سروری برای این دسته‌بندی ثبت نشده است؛ چند دقیقه دیگر امتحان کنید.",
            show_alert=True,
        )
        return

    kb = get_dns_categories_keyboard()

    try:
        await callback.message.edit_text(
            text,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as e:
        logger.debug(f"عدم نیاز یا خطای ویرایش پیام DNS: {e}")

    await callback.answer()

    