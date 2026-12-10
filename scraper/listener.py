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
from scraper.health_checker import batch_tcp_ping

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
    """
    تبدیل شناسه کانال به آیدی عددی استاندارد تلگرام (-100...) یا یوزرنیم نرمال‌شده.
    """
    clean = identifier.strip()
    if clean.lstrip("-").isdigit():
        num = int(clean)
        # اگر ادمین آیدی کانال خصوصی را بدون پیشوند -100 وارد کرده بود، استانداردسازی می‌شود
        if num > 0:
            num = int(f"-100{num}")
        return num, None
    return None, clean.lstrip("@").lower()


async def _match_source_channel_types(event: events.NewMessage.Event) -> list[str]:
    """
    تطبیق سریع پیام دریافتی با کانال‌های منبع ثبت‌شده در دیتابیس با کمترین درخواست به تلگرام.
    """
    sources = await _get_cached_sources()
    if not sources:
        return []

    chat_id = event.chat_id
    matched_types: list[str] = []
    need_username_lookup = False

    for src in sources:
        src_num_id, src_username = _normalize_channel_id(src["channel_identifier"])
        if src_num_id is not None:
            if chat_id == src_num_id:
                matched_types.append(src["channel_type"])
        elif src_username is not None:
            cached_id = _username_to_id_cache.get(src_username)
            if cached_id is not None:
                if chat_id == cached_id:
                    matched_types.append(src["channel_type"])
            else:
                need_username_lookup = True

    # فقط اگر یوزرنیمی در کش نگاشت نشده بود، یک‌بار اطلاعات چت گرفته می‌شود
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
    """
    ترکیب متن پیام با لینک‌های پنهان‌شده داخل Hyperlinkهای تلگرام (MessageEntityTextUrl)
    تا پروکسی‌هایی که پشت متن‌هایی مثل «اتصال به پروکسی» مخفی شده‌اند از دست نروند.
    """
    raw_text = event.raw_text or ""
    hidden_urls: list[str] = []

    if event.message and event.message.entities:
        for entity in event.message.entities:
            if isinstance(entity, MessageEntityTextUrl) and entity.url:
                hidden_urls.append(entity.url)
            elif isinstance(entity, MessageEntityUrl):
                # خود متن URL در raw_text هست، اما برای اطمینان استخراج می‌شود
                pass

    if hidden_urls:
        return f"{raw_text}\n" + "\n".join(hidden_urls)
    return raw_text


async def _process_proxies(text: str) -> None:
    proxies = extract_proxies(text)
    if not proxies:
        return

    # تست اتصال موازی تمام پروکسی‌های پیام در چند ثانیه
    targets = [(idx, item["host"], item["port"]) for idx, item in enumerate(proxies)]
    ping_results = await batch_tcp_ping(targets)

    saved_count = 0
    for idx, ping in ping_results.items():
        if ping is not None:
            await upsert_proxy(proxies[idx]["url"], ping)
            saved_count += 1

    if saved_count:
        logger.info(f"تعداد {saved_count} پروکسی سالم ذخیره/آپدیت شد.")


async def _process_configs(text: str) -> None:
    configs = extract_configs(text)
    if not configs:
        return

    # تست اتصال موازی تمام کانفیگ‌های پیام
    targets = [(idx, item["host"], item["port"]) for idx, item in enumerate(configs)]
    ping_results = await batch_tcp_ping(targets)

    saved_count = 0
    for idx, ping in ping_results.items():
        if ping is not None:
            await upsert_config(configs[idx]["uri"], configs[idx]["protocol"], ping)
            saved_count += 1

    if saved_count:
        logger.info(f"تعداد {saved_count} کانفیگ سالم ذخیره/آپدیت شد.")


async def _process_discounts(text: str) -> None:
    clean_text = clean_discount_text(text)
    if not clean_text:
        return

    added = await add_discount_code(clean_text)
    if added:
        logger.info("یک کد تخفیف روزانه جدید پس از پاک‌سازی ذخیره شد.")


def register_handlers(client: TelegramClient) -> None:
    """ثبت هندلر دریافت پیام‌های جدید روی کلاینت Telethon"""

    @client.on(events.NewMessage(incoming=True))
    async def on_new_channel_message(event: events.NewMessage.Event) -> None:
        # نادیده گرفتن پیام‌های چت خصوصی کاربران
        if event.is_private:
            return

        raw_text = event.raw_text or ""
        if not raw_text.strip():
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
            if "discount" in matched_types:
                # برای کد تخفیف فقط از متن اصلی پیام استفاده می‌شود تا لینک‌های تبلیغاتی اضافه نشوند
                tasks.append(_process_discounts(raw_text))

            if tasks:
                await asyncio.gather(*tasks)
        except Exception as e:
            logger.error(f"خطا در پردازش پیام کانال {event.chat_id}: {e}", exc_info=True)

            