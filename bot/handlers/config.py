import html
import logging
from typing import Optional
from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from config import CONFIGS_PER_PAGE
from database.repositories import get_active_configs, get_latest_config_check_time
from scraper.parser import get_config_transport_label
from bot.keyboards.user_kb import get_pagination_keyboard

logger = logging.getLogger(__name__)
router = Router(name="config_router")

MAX_TELEGRAM_MESSAGE_LEN = 3900

# نگاشت کد دوحرفی کشور به نام فارسی برای نمایش خوانا به کاربر
_COUNTRY_NAMES_FA: dict[str, str] = {
    "CF": "کلودفلر (CDN)",
    "DE": "آلمان",
    "NL": "هلند",
    "FI": "فنلاند",
    "FR": "فرانسه",
    "GB": "انگلیس",
    "US": "آمریکا",
    "CA": "کانادا",
    "TR": "ترکیه",
    "AE": "امارات",
    "IR": "ایران",
    "AT": "اتریش",
    "CH": "سوئیس",
    "SE": "سوئد",
    "NO": "نروژ",
    "DK": "دانمارک",
    "PL": "لهستان",
    "CZ": "چک",
    "IT": "ایتالیا",
    "ES": "اسپانیا",
    "PT": "پرتغال",
    "BE": "بلژیک",
    "LU": "لوکزامبورگ",
    "IE": "ایرلند",
    "RO": "رومانی",
    "BG": "بلغارستان",
    "HU": "مجارستان",
    "GR": "یونان",
    "UA": "اوکراین",
    "RU": "روسیه",
    "EE": "استونی",
    "LV": "لتونی",
    "LT": "لیتوانی",
    "AM": "ارمنستان",
    "AZ": "آذربایجان",
    "GE": "گرجستان",
    "QA": "قطر",
    "BH": "بحرین",
    "OM": "عمان",
    "KW": "کویت",
    "SG": "سنگاپور",
    "JP": "ژاپن",
    "KR": "کره جنوبی",
    "HK": "هنگ‌کنگ",
    "TW": "تایوان",
    "IN": "هند",
    "MY": "مالزی",
    "AU": "استرالیا",
    "BR": "برزیل",
}


def _country_code_to_flag(cc: str) -> str:
    """تبدیل کد دوحرفی ISO کشور (مثل DE) به ایموجی پرچم استاندارد"""
    if len(cc) != 2 or not cc.isalpha():
        return "🌍"
    upper = cc.upper()
    return chr(0x1F1E6 + ord(upper[0]) - ord("A")) + chr(0x1F1E6 + ord(upper[1]) - ord("A"))


def _format_server_location(country_code: Optional[str]) -> str:
    """تولید برچسب موقعیت جغرافیایی (پرچم + نام کشور) برای هر کانفیگ"""
    if not country_code or not country_code.strip():
        return "🌍 نامشخص"

    cc = country_code.strip().upper()
    if cc == "CF":
        return "☁️ کلودفلر (CDN)"

    flag = _country_code_to_flag(cc)
    name_fa = _COUNTRY_NAMES_FA.get(cc, cc)
    return f"{flag} {name_fa}"


def _format_check_time(ts_str: Optional[str]) -> str:
    """استخراج ساعت و دقیقه خوانا (HH:MM) از زمان آخرین تست سلامت"""
    if not ts_str or not ts_str.strip():
        return ""
    clean = ts_str.strip()
    parts = clean.split(" ")
    if len(parts) >= 2 and len(parts[1]) >= 5:
        return parts[1][:5]
    return clean[:16]


def _detect_protocol_badge(uri: str, protocol: Optional[str] = None) -> str:
    """تشخیص پروتکل به همراه نوع شبکه و امنیت (مثل VLESS • Reality یا VLESS • WS+TLS)"""
    lower = uri.lower()
    if lower.startswith("vless://"):
        base_proto = "VLESS"
        proto_key = "vless"
    elif lower.startswith("vmess://"):
        base_proto = "VMess"
        proto_key = "vmess"
    elif lower.startswith("trojan://"):
        base_proto = "Trojan"
        proto_key = "trojan"
    elif lower.startswith(("ss://", "ssr://")):
        base_proto = "Shadowsocks"
        proto_key = "ss"
    elif lower.startswith(("hy2://", "hysteria2://")):
        base_proto = "Hysteria2"
        proto_key = "hysteria2"
    elif lower.startswith("tuic://"):
        base_proto = "TUIC"
        proto_key = "tuic"
    else:
        base_proto = "V2Ray"
        proto_key = (protocol or "").lower().strip()

    transport = get_config_transport_label(uri, proto_key)
    if transport:
        return f"{base_proto} • {transport}"
    return base_proto


def _build_configs_message_text(
    configs: list[dict],
    total_count: int,
    page: int,
    last_check_time: Optional[str] = None,
) -> str:
    """ساخت متن پیام حاوی ۴ کانفیگ به همراه موقعیت، آی‌پی سرور، پینگ واقعی و کپی تک‌لمسی"""
    start_idx = page * CONFIGS_PER_PAGE + 1
    end_idx = page * CONFIGS_PER_PAGE + len(configs)

    time_display = _format_check_time(last_check_time)
    time_line = f"🕒 آخرین تست سلامت: <b>{html.escape(time_display)}</b> (به وقت تهران)\n" if time_display else ""

    header = (
        "🚀 <b>کانفیگ‌های پرسرعت و فعال V2Ray</b>\n\n"
        "✅ تمامی کانفیگ‌ها تست اتصال واقعی شده‌اند و به ترتیب <b>کمترین پینگ</b> چیده شده‌اند.\n"
        f"{time_line}"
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
        proto_badge = _detect_protocol_badge(raw_uri, cfg.get("protocol"))
        location_label = _format_server_location(cfg.get("country_code"))
        server_ip = (cfg.get("server_ip") or "").strip()
        escaped_uri = html.escape(raw_uri)

        # استفاده از علامت راست‌به‌چپ (\u200f) برای جلوگیری از به‌هم‌ریختگی ترتیب نمایش در موبایل
        ip_line = f"\u200f🌐 آی‌پی سرور: <code>{html.escape(server_ip)}</code>\n" if server_ip else ""

        item_block = (
            f"\u200f🔹 <b>{idx}. [{proto_badge}]</b> | {location_label} | ⚡ پینگ: <b>{ping_ms}ms</b>\n"
            f"{ip_line}"
            f"<code>{escaped_uri}</code>\n\n"
        )

        # محافظت در برابر سرریز سقف ۴۰۹۶ کاراکتر تلگرام حتی اگر اولین کانفیگ بسیار طولانی باشد
        if current_len + len(item_block) > MAX_TELEGRAM_MESSAGE_LEN:
            if added_count == 0:
                blocks.append("⚠️ <i>لینک این کانفیگ بیش از حد استاندارد طولانی است؛ لطفاً به صفحه بعد بروید.</i>")
            else:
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

    last_check = await get_latest_config_check_time()
    text = _build_configs_message_text(
        configs=configs,
        total_count=total_count,
        page=0,
        last_check_time=last_check,
    )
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

    last_check = await get_latest_config_check_time()
    text = _build_configs_message_text(
        configs=configs,
        total_count=total_count,
        page=page,
        last_check_time=last_check,
    )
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

    