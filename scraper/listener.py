import asyncio
import time
import logging
from typing import Optional
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.types import MessageEntityTextUrl, MessageEntityUrl

from config import API_ID, API_HASH, STRING_SESSION
from database.repositories import (
    get_source_channels,
    upsert_proxy,
    upsert_config,
    add_discount_code,
)
from scraper.parser import (
    extract_proxies,
    extract_configs,
    clean_discount_text,
)
from scraper.health_checker import batch_check_proxies, batch_check_configs_xray

logger = logging.getLogger(__name__)

# کش ۳۰ ثانیه‌ای برای کانال‌های منبع جهت جلوگیری از فشار به دیتابیس و تلگرام در هر پیام
_sources_cache: list[dict] = []
_sources_cache_expire: float = 0.0
# کش نگاشت یوزرنیم کانال به chat_id عددی برای جلوگیری از فراخوانی مکرر get_chat()
_username_to_id_cache: dict[str, int] = {}


def create_telethon_client() -> TelegramClient:
    """ساخت کلاینت Telethon با استفاده از StringSession موجود در .env"""
    return TelegramClient(
        session=StringSession(STRING_SESSION),
        api_id=API_ID,
        api_hash=API_HASH,
        auto_reconnect=True,
        connection_retries=10,
        retry_delay=5,
    )


async def _get_cached_sources() -> list[dict]:
    """خواندن کانال‌های منبع از کش حافظه و به‌روزرسانی هر ۳۰ ثانیه از دیتابیس"""
    global _sources_cache, _sources_cache_expire
    now = time.monotonic()
    if now >= _sources_cache_expire:
        _sources_cache = await get_source_channels()
        _sources_cache_expire = now + 30.0
    return _sources_cache


def _normalize_channel_id(identifier: str) -> tuple[Optional[int], Optional[str]]:
    """تبدیل شناسه کانال به آیدی عددی استاندارد تلگرام (-100...) یا یوزرنیم نرمال‌شده"""
    clean = identifier.strip()
    if clean.lstrip("-").isdigit():
        num = int(clean)
        if num > 0:
            num = int(f"-100{num}")
        return num, None

    # پاک‌سازی پیشوندهای احتمالی لینک تلگرام (مثل https://t.me/channel)
    lower = clean.lower()
    for prefix in ("https://t.me/", "http://t.me/", "t.me/", "https://telegram.me/", "telegram.me/"):
        if lower.startswith(prefix):
            clean = clean[len(prefix):]
            break

    clean = clean.split("/", 1)[0].lstrip("@").strip().lower()
    return None, (clean or None)


async def _match_source_channel_types(event: events.NewMessage.Event) -> list[str]:
    """تطبیق سریع پیام دریافتی با کانال‌های منبع ثبت‌شده در دیتابیس"""
    sources = await _get_cached_sources()
    if not sources:
        return []

    chat_id = event.chat_id
    matched_types: list[str] = []
    need_username_lookup = False

    for src in sources:
        src_num_id, src_username = _normalize_channel_id(src["channel_identifier"])
        if src_num_id is not None:
            if chat_id == src_num_id and src["channel_type"] not in matched_types:
                matched_types.append(src["channel_type"])
        elif src_username is not None:
            cached_id = _username_to_id_cache.get(src_username)
            if cached_id is not None:
                if chat_id == cached_id and src["channel_type"] not in matched_types:
                    matched_types.append(src["channel_type"])
            else:
                need_username_lookup = True

    if need_username_lookup:
        try:
            chat = await event.get_chat()
            chat_username = getattr(chat, "username", None)
            if chat_username:
                uname_lower = chat_username.lower()
                _username_to_id_cache[uname_lower] = chat_id
                for src in sources:
                    _, src_username = _normalize_channel_id(src["channel_identifier"])
                    if src_username == uname_lower and src["channel_type"] not in matched_types:
                        matched_types.append(src["channel_type"])
        except Exception:
            pass

    return matched_types


def _extract_full_searchable_text(event: events.NewMessage.Event) -> str:
    """ترکیب متن پیام با لینک‌های پنهان‌شده داخل Hyperlinkها و دکمه‌های شیشه‌ای (Inline Buttons)"""
    raw_text = event.raw_text or ""
    extra_urls: list[str] = []

    if event.message:
        # ۱. استخراج لینک‌های پنهان داخل Hyperlinkهای متن
        if event.message.entities:
            for entity in event.message.entities:
                if isinstance(entity, MessageEntityTextUrl) and entity.url:
                    extra_urls.append(entity.url)
                elif isinstance(entity, MessageEntityUrl):
                    pass

        # ۲. استخراج لینک‌های داخل دکمه‌های شیشه‌ای (Inline Keyboard)
        markup = getattr(event.message, "reply_markup", None)
        rows = getattr(markup, "rows", None) if markup else None
        if rows:
            for row in rows:
                buttons = getattr(row, "buttons", None)
                if not buttons:
                    continue
                for btn in buttons:
                    btn_url = getattr(btn, "url", None)
                    if btn_url:
                        extra_urls.append(btn_url)

    if extra_urls:
        return f"{raw_text}\n" + "\n".join(extra_urls)
    return raw_text


async def _process_proxies(text: str) -> None:
    proxies = extract_proxies(text)
    if not proxies:
        return

    # تست واقعی سلامت MTProto / Fake-TLS
    targets = [
        (idx, item["host"], item["port"], item["secret"])
        for idx, item in enumerate(proxies)
    ]
    check_results = await batch_check_proxies(targets)

    saved_count = 0
    for idx, ping in check_results.items():
        if ping is not None:
            await upsert_proxy(proxies[idx]["url"], ping)
            saved_count += 1

    if saved_count:
        logger.info(f"تعداد {saved_count} پروکسی سالم (تست MTProto) ذخیره/آپدیت شد.")


async def _process_configs(text: str) -> None:
    configs = extract_configs(text)
    if not configs:
        return

    # تست واقعی اتصال با Xray-core به همراه استخراج IP و کشور سرور
    targets = [
        (idx, item["uri"], item["protocol"], item["host"], item["port"])
        for idx, item in enumerate(configs)
    ]
    check_results = await batch_check_configs_xray(
        targets=targets,
        resolve_geo=True,
    )

    saved_count = 0
    for idx, info in check_results.items():
        ping = info["ping_ms"]
        if ping is not None:
            await upsert_config(
                uri=configs[idx]["uri"],
                protocol=configs[idx]["protocol"],
                ping_ms=ping,
                server_ip=info["server_ip"],
                country_code=info["country_code"],
            )
            saved_count += 1

    if saved_count:
        logger.info(f"تعداد {saved_count} کانفیگ سالم (تست واقعی Xray) همراه با GeoIP ذخیره/آپدیت شد.")


async def _process_discounts(text: str) -> None:
    clean_text = clean_discount_text(text)
    if not clean_text:
        return

    added = await add_discount_code(clean_text)
    if added:
        logger.info("یک کد تخفیف روزانه جدید پس از پاک‌سازی ذخیره شد.")


def register_handlers(client: TelegramClient) -> None:
    """ثبت هندلر دریافت پیام‌های جدید روی کلاینت Telethon"""

    @client.on(events.NewMessage())
    async def on_new_channel_message(event: events.NewMessage.Event) -> None:
        if event.is_private:
            return

        raw_text = event.raw_text or ""
        has_markup = bool(event.message and getattr(event.message, "reply_markup", None))
        if not raw_text.strip() and not has_markup:
            return

        try:
            matched_types = await _match_source_channel_types(event)
            if not matched_types:
                return

            full_text = _extract_full_searchable_text(event)
            tasks = []

            if "proxy" in matched_types:
                tasks.append(_process_proxies(full_text))
            if "config" in matched_types:
                tasks.append(_process_configs(full_text))
            if "discount" in matched_types and raw_text.strip():
                tasks.append(_process_discounts(raw_text))

            if tasks:
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for res in results:
                    if isinstance(res, Exception):
                        logger.error(f"خطا در یکی از تسک‌های پردازش کانال {event.chat_id}: {res}", exc_info=res)
        except Exception as e:
            logger.error(f"خطا در پردازش پیام کانال {event.chat_id}: {e}", exc_info=True)

            