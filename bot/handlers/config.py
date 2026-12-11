import html
import logging
from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from config import CONFIGS_PER_PAGE
from database.repositories import get_active_configs
from bot.keyboards.user_kb import get_pagination_keyboard

logger = logging.getLogger(__name__)
router = Router(name="config_router")

MAX_TELEGRAM_MESSAGE_LEN = 3950


def _detect_protocol_badge(uri: str) -> str:
    """تشخیص نوع پروتکل کانفیگ برای نمایش خوانا به کاربر"""
    lower = uri.lower()
    if lower.startswith("vless://"):
        return "VLESS"
    if lower.startswith("vmess://"):
        return "VMess"
    if lower.startswith("trojan://"):
        return "Trojan"
    if lower.startswith(("ss://", "ssr://")):
        return "Shadowsocks"
    if lower.startswith(("hy2://", "hysteria2://")):
        return "Hysteria2"
    if lower.startswith("tuic://"):
        return "TUIC"
    return "V2Ray"


def _build_configs_message_text(configs: list[dict], total_count: int, page: int) -> str:
    """ساخت متن پیام حاوی ۴ کانفیگ به همراه کپی تک‌لمسی و محافظت در برابر سرریز ۴۰۹۶ کاراکتر"""
    start_idx = page * CONFIGS_PER_PAGE + 1
    end_idx = page * CONFIGS_PER_PAGE + len(configs)

    header = (
        "🚀 <b>کانفیگ‌های پرسرعت و فعال V2Ray</b>\n\n"
        "✅ تمامی کانفیگ‌ها تست اتصال شده‌اند و به ترتیب <b>کمترین پینگ</b> چیده شده‌اند.\n"
        f"📊 تعداد کل کانفیگ‌های فعال: <b>{total_count}</b> عدد | "
        f"نمایش: <b>{start_idx} تا {end_idx}</b>\n"
        "💡 <i>برای کپی شدن خودکار، روی متن هر کانفیگ ضربه بزنید:</i>\n"
        "────────────────────\n"
    )

    blocks: list[str] = [header]
    current_len = len(header)
    added_count = 0

    for idx, cfg in enumerate(configs, start=start_idx):
        raw_uri = (cfg.get("uri") or "").strip()
        if not raw_uri:
            continue

        ping_ms = cfg.get("ping_ms", 0)
        proto = _detect_protocol_badge(raw_uri)
        escaped_uri = html.escape(raw_uri)

        item_block = (
            f"<b>{idx}. [{proto}]</b> | ⚡ پینگ: <b>{ping_ms}ms</b>\n"
            f"<code>{escaped_uri}</code>\n\n"
        )

        # جلوگیری از رد شدن پیام توسط تلگرام در صورت بسیار طولانی بودن یک کانفیگ خاص
        if added_count > 0 and current_len + len(item_block) > MAX_TELEGRAM_MESSAGE_LEN:
            blocks.append("⚠️ <i>به‌دلیل طولانی بودن لینک کانفیگ‌ها، مابقی در صفحه بعد قابل مشاهده است.</i>")
            break

        blocks.append(item_block)
        current_len += len(item_block)
        added_count += 1

    return "".join(blocks).strip()


@router.message(F.text == "🚀 دریافت کانفیگ")
async def show_configs_first_page(message: Message, state: FSMContext) -> None:
    """نمایش صفحه اول (۴ کانفیگ برتر) هنگام انتخاب دکمه دریافت کانفیگ"""
    if message.chat.type != "private":
        return

    await state.clear()

    configs, total_count = await get_active_configs(
        offset=0,
        limit=CONFIGS_PER_PAGE,
    )

    if not configs or total_count == 0:
        await message.answer(
            "⏳ در حال حاضر کانفیگ فعالی در دیتابیس موجود نیست.\n"
            "اسکرپر به صورت ۲۴ ساعته در حال جمع‌آوری و تست کانفیگ‌های جدید است؛ لطفاً چند دقیقه دیگر مجدداً امتحان کنید."
        )
        return

    text = _build_configs_message_text(configs=configs, total_count=total_count, page=0)
    kb = get_pagination_keyboard(
        prefix="configs_page",
        page=0,
        total_count=total_count,
        per_page=CONFIGS_PER_PAGE,
    )
    await message.answer(text, reply_markup=kb, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("configs_page:"))
async def paginate_configs(callback: CallbackQuery) -> None:
    """جابه‌جایی بین صفحات کانفیگ‌ها با دکمه‌های صفحه بعد و صفحه قبل"""
    if not callback.data or not callback.message:
        return

    raw_page = callback.data.split(":", maxsplit=1)[1]
    if not raw_page.isdigit():
        await callback.answer("خطا در شماره صفحه.", show_alert=False)
        return

    page = int(raw_page)
    configs, total_count = await get_active_configs(
        offset=page * CONFIGS_PER_PAGE,
        limit=CONFIGS_PER_PAGE,
    )

    if total_count == 0:
        await callback.answer("کانفیگ فعالی یافت نشد.", show_alert=True)
        return

    if not configs and page > 0:
        page = max(0, (total_count - 1) // CONFIGS_PER_PAGE)
        configs, total_count = await get_active_configs(
            offset=page * CONFIGS_PER_PAGE,
            limit=CONFIGS_PER_PAGE,
        )

    if not configs:
        await callback.answer("در این صفحه کانفیگی یافت نشد.", show_alert=True)
        return

    text = _build_configs_message_text(configs=configs, total_count=total_count, page=page)
    kb = get_pagination_keyboard(
        prefix="configs_page",
        page=page,
        total_count=total_count,
        per_page=CONFIGS_PER_PAGE,
    )

    try:
        await callback.message.edit_text(
            text,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as e:
        logger.debug(f"عدم نیاز یا خطای ویرایش پیام کانفیگ‌ها: {e}")

    await callback.answer()

    