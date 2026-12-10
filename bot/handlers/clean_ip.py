import html
import logging
from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from database.repositories import get_clean_ips_by_operator
from bot.keyboards.user_kb import get_cloudflare_operators_keyboard

logger = logging.getLogger(__name__)
router = Router(name="clean_ip_router")

OPERATOR_TITLES: dict[str, str] = {
    "mci": "📱 همراه اول (MCI)",
    "irancell": "🟡 ایرانسل (Irancell)",
    "mokhaberat": "☎️ مخابرات (Mokhaberat)",
}


def _build_clean_ip_text(operator: str, ips: list[dict]) -> str:
    """ساخت متن حاوی آی‌پی‌های تمیز کلودفلر مرتب‌شده بر اساس کمترین پینگ با قابلیت کپی تک‌لمسی"""
    op_title = OPERATOR_TITLES.get(operator, operator)

    valid_rows: list[str] = []
    last_updated: str = ""

    for item in ips:
        raw_ip = (item.get("ip_address") or item.get("ip") or "").strip()
        if not raw_ip:
            continue
        ping_ms = item.get("ping_ms", 0)
        if not last_updated and item.get("updated_at"):
            last_updated = str(item["updated_at"]).strip()

        idx = len(valid_rows) + 1
        valid_rows.append(f"<b>{idx}.</b> <code>{html.escape(raw_ip)}</code>  |  ⚡ <b>{ping_ms}ms</b>")

    if not valid_rows:
        return ""

    header_lines = [
        f"🌐 <b>آی‌پی‌های تمیز کلودفلر — {op_title}</b>\n",
        "✅ تست‌شده روی پورت <code>443</code> و مرتب‌شده بر اساس <b>کمترین پینگ</b>.",
    ]
    if last_updated:
        header_lines.append(f"🕒 آخرین بررسی سلامت: <code>{html.escape(last_updated)}</code>")

    header_lines.extend([
        "💡 <i>برای کپی شدن هر آی‌پی، روی آن ضربه بزنید و در بخش Address کانفیگ خود قرار دهید:</i>",
        "────────────────────",
    ])

    footer = "\n🔄 <i>برای مشاهده آی‌پی اپراتور دیگر، از دکمه‌های زیر استفاده کنید:</i>"
    return "\n".join(header_lines + valid_rows) + "\n" + footer


@router.message(F.text == "🌐 آی‌پی کلودفلر")
async def show_cloudflare_menu(message: Message, state: FSMContext) -> None:
    """نمایش منوی انتخاب اپراتور برای دریافت آی‌پی تمیز کلودفلر"""
    if message.chat.type != "private":
        return

    # پاکسازی هرگونه استیت معلق قبلی هنگام جابه‌جایی در منوی اصلی
    await state.clear()

    await message.answer(
        "🌐 <b>دریافت آی‌پی تمیز کلودفلر (Cloudflare Clean IP)</b>\n\n"
        "لطفاً اپراتور اینترنت خود را انتخاب کنید تا سریع‌ترین آی‌پی‌های تست‌شده برای شما نمایش داده شود:",
        reply_markup=get_cloudflare_operators_keyboard(),
    )


@router.callback_query(F.data.startswith("cf_op:"))
async def show_operator_clean_ips(callback: CallbackQuery) -> None:
    """نمایش لیست آی‌پی‌های تمیز کلودفلر مربوط به اپراتور انتخاب‌شده"""
    if not callback.data or not callback.message:
        return

    operator = callback.data.split(":", maxsplit=1)[1].strip().lower()
    if operator not in OPERATOR_TITLES:
        await callback.answer("❌ اپراتور انتخاب‌شده نامعتبر است.", show_alert=True)
        return

    ips = await get_clean_ips_by_operator(operator)
    text = _build_clean_ip_text(operator=operator, ips=ips)

    if not text:
        await callback.answer(
            "⏳ هنوز آی‌پی تمیزی برای این اپراتور ثبت نشده است؛ چند دقیقه دیگر امتحان کنید.",
            show_alert=True,
        )
        return

    kb = get_cloudflare_operators_keyboard()

    try:
        await callback.message.edit_text(
            text,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as e:
        logger.debug(f"عدم نیاز یا خطای ویرایش پیام آی‌پی کلودفلر: {e}")

    await callback.answer()

    