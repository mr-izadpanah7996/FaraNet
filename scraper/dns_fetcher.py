import ipaddress
import logging
import re
from typing import Optional
import aiohttp

from database.repositories import replace_dns_servers
from scraper.health_checker import batch_tcp_ping

logger = logging.getLogger(__name__)

# الگوی استخراج IPv4 معتبر
IPV4_REGEX = re.compile(r"\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b")

# رنج اختصاصی مجاز برای DNSهای ایرانی (رادار گیم و ۴۰۳ آنلاین)
ALLOWED_IRAN_PRIVATE_DNS_NET = ipaddress.ip_network("10.202.10.0/24")

# حداکثر تعداد DNSهای اضافی (غیراز لیست پایه) که در هر چرخه پینگ گرفته می‌شوند
MAX_GITHUB_CANDIDATES_PER_CATEGORY = 40

# مخازن گیت‌هابی برای دریافت لیست DNSها (در صورت قطعی یا 404، لیست پایه استفاده می‌شود)
GITHUB_DNS_SOURCES: dict[str, list[str]] = {
    "anti_sanction": [
        "https://raw.githubusercontent.com/ircfspace/dns/main/anti-sanction.txt",
    ],
    "gaming": [
        "https://raw.githubusercontent.com/ircfspace/dns/main/gaming.txt",
    ],
    "general": [
        "https://raw.githubusercontent.com/ircfspace/dns/main/general.txt",
    ],
}

# لیست پایه معتبر و آزمایش‌شده برای هر سه دسته: (نام، DNS اول، DNS دوم)
FALLBACK_DNS_SERVERS: dict[str, list[tuple[str, str, Optional[str]]]] = {
    "anti_sanction": [
        ("شکن (Shecan)", "178.22.122.100", "185.51.200.2"),
        ("الکترو (Electro)", "78.157.42.100", "78.157.42.101"),
        ("رادار گیم (Radar)", "10.202.10.10", "10.202.10.11"),
        ("۴۰۳ آنلاین (403.online)", "10.202.10.202", "10.202.10.102"),
        ("بگذر (Begzar)", "185.55.226.26", "185.55.225.25"),
        ("شلتر (Shelter)", "94.103.125.157", "94.103.125.158"),
        ("آنتی تحریم (Pishgaman)", "5.202.100.100", "5.202.100.101"),
    ],
    "gaming": [
        ("رادار گیم (Radar Game)", "10.202.10.10", "10.202.10.11"),
        ("الکترو گیمینگ (Electro)", "78.157.42.100", "78.157.42.101"),
        ("کلودفلر گیمینگ (Cloudflare)", "1.1.1.1", "1.0.0.1"),
        ("گوگل (Google DNS)", "8.8.8.8", "8.8.4.4"),
        ("اوپن دی‌ان‌اس (OpenDNS)", "208.67.222.222", "208.67.220.220"),
        ("کواد ۹ (Quad9)", "9.9.9.9", "149.112.112.112"),
    ],
    "general": [
        ("کلودفلر (Cloudflare)", "1.1.1.1", "1.0.0.1"),
        ("گوگل (Google)", "8.8.8.8", "8.8.4.4"),
        ("ادگارد ضدتبلیغ (AdGuard)", "94.140.14.14", "94.140.15.15"),
        ("کواد ۹ امنیتی (Quad9)", "9.9.9.9", "149.112.112.112"),
        ("اوپن دی‌ان‌اس (OpenDNS)", "208.67.222.222", "208.67.220.220"),
        ("کلین‌بروزینگ (CleanBrowsing)", "185.228.168.9", "185.228.169.9"),
        ("کامودو (Comodo Secure)", "8.26.56.26", "8.20.247.20"),
    ],
}


def _is_valid_ipv4(ip_str: str) -> bool:
    """
    بررسی معتبر بودن فرمت IPv4 و رد کردن آی‌پی‌های لوکال/نامعتبر
    (با استثنای رنج 10.202.10.0/24 مخصوص DNSهای ایرانی).
    """
    try:
        ip_obj = ipaddress.ip_address(ip_str.strip())
        if ip_obj.version != 4:
            return False
        if ip_obj in ALLOWED_IRAN_PRIVATE_DNS_NET:
            return True
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_multicast
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            return False
        return True
    except ValueError:
        return False


def _parse_dns_lines(raw_text: str) -> list[tuple[str, str, Optional[str]]]:
    """
    استخراج DNSها از متن خام گیت‌هاب.
    پشتیبانی از فرمت‌های:
    - Name | PrimaryIP | SecondaryIP
    - Name, PrimaryIP, SecondaryIP
    - PrimaryIP SecondaryIP
    - PrimaryIP
    """
    parsed: list[tuple[str, str, Optional[str]]] = []
    if not raw_text:
        return parsed

    for line in raw_text.splitlines():
        clean_line = line.strip()
        if not clean_line or clean_line.startswith(("#", "//", ";")):
            continue

        ips = [ip for ip in IPV4_REGEX.findall(clean_line) if _is_valid_ipv4(ip)]
        if not ips:
            continue

        primary_ip = ips[0]
        secondary_ip = ips[1] if len(ips) > 1 and ips[1] != primary_ip else None

        name = ""
        for sep in ("|", ","):
            if sep in clean_line:
                candidate_name = clean_line.split(sep, 1)[0].strip()
                if candidate_name and not IPV4_REGEX.search(candidate_name):
                    name = candidate_name
                    break

        if not name:
            name = f"DNS #{len(parsed) + 1}"

        parsed.append((name, primary_ip, secondary_ip))

    return parsed


async def _fetch_url_text(session: aiohttp.ClientSession, url: str) -> str:
    """دریافت محتوای متنی از لینک منبع با مدیریت خطا و تایم‌اوت"""
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status == 200:
                return await resp.text()
            logger.debug(f"منبع DNS در دسترس نبود ({resp.status}): {url}")
    except Exception as e:
        logger.debug(f"خطا در دریافت منبع DNS ({url}): {e}")
    return ""


async def update_all_dns_servers(max_per_category: int = 15) -> dict[str, int]:
    """
    دریافت لیست DNSها از منابع گیت‌هاب (به همراه لیست پایه معتبر)،
    تست اتصال روی پورت 53 و ذخیره در دیتابیس برای هر سه دسته‌بندی.
    """
    summary: dict[str, int] = {"anti_sanction": 0, "gaming": 0, "general": 0}
    headers = {"User-Agent": "FaraNet-Scraper/1.0"}

    async with aiohttp.ClientSession(headers=headers) as session:
        for category, urls in GITHUB_DNS_SOURCES.items():
            # کلید: primary_ip -> مقدار: (name, primary_ip, secondary_ip, is_curated)
            candidates: dict[str, tuple[str, str, Optional[str], bool]] = {}

            # ۱. بارگذاری لیست پایه معتبر
            for name, p_ip, s_ip in FALLBACK_DNS_SERVERS.get(category, []):
                if _is_valid_ipv4(p_ip):
                    candidates[p_ip] = (name, p_ip, s_ip, True)

            # ۲. دریافت و ادغام منابع آنلاین گیت‌هاب (با سقف کنترل‌شده برای جلوگیری از فشار)
            extra_added = 0
            for url in urls:
                if extra_added >= MAX_GITHUB_CANDIDATES_PER_CATEGORY:
                    break
                raw_text = await _fetch_url_text(session, url)
                if not raw_text:
                    continue
                for name, p_ip, s_ip in _parse_dns_lines(raw_text):
                    if extra_added >= MAX_GITHUB_CANDIDATES_PER_CATEGORY:
                        break
                    if p_ip not in candidates:
                        candidates[p_ip] = (name, p_ip, s_ip, False)
                        extra_added += 1

            candidate_list = list(candidates.values())
            if not candidate_list:
                continue

            # ۳. تست اتصال موازی روی پورت 53
            targets = [(idx, item[1], 53) for idx, item in enumerate(candidate_list)]
            ping_results = await batch_tcp_ping(targets, timeout=3.0)

            # ذخیره همراه با فلگ is_curated برای مرتب‌سازی عادلانه
            scored_rows: list[tuple[bool, str, str, Optional[str], int]] = []
            for idx, (name, p_ip, s_ip, is_curated) in enumerate(candidate_list):
                ping_ms = ping_results.get(idx)
                if ping_ms is not None:
                    scored_rows.append((is_curated, name, p_ip, s_ip, ping_ms))
                elif is_curated:
                    # حفظ DNSهای معتبر ایرانی/پایه حتی اگر از سرور آلمان پینگ ندهند
                    scored_rows.append((True, name, p_ip, s_ip, 0))

            # اولویت‌بندی: ابتدا موارد پایه (is_curated=True)، سپس پینگ‌دارها به ترتیب کمترین پینگ
            scored_rows.sort(key=lambda r: (not r[0], r[4] == 0, r[4]))
            top_rows = [
                (name, p_ip, s_ip, ping_ms)
                for _, name, p_ip, s_ip, ping_ms in scored_rows[:max_per_category]
            ]

            if top_rows:
                await replace_dns_servers(category, top_rows)
                summary[category] = len(top_rows)
                logger.info(f"تعداد {len(top_rows)} سرور DNS برای دسته {category} به‌روزرسانی شد.")

    return summary

