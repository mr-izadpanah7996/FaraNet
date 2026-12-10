import re
import random
import ipaddress
import logging
import aiohttp
from database.repositories import replace_clean_ips
from scraper.health_checker import batch_tcp_ping

logger = logging.getLogger(__name__)

# الگوی استخراج IPv4 معتبر از متن‌های خام، JSON یا CSV گیت‌هاب
IPV4_REGEX = re.compile(r"\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b")

# مخازن فعال گیت‌هاب برای دریافت آی‌پی‌های کلودفلر
GITHUB_SOURCES: dict[str, list[str]] = {
    "mci": [
        "https://raw.githubusercontent.com/NiREvil/vless/main/sub/CF-IPs.txt",
        "https://raw.githubusercontent.com/ircfspace/cf2dns/master/list/mci.txt",
        "https://www.cloudflare.com/ips-v4",
    ],
    "irancell": [
        "https://raw.githubusercontent.com/NiREvil/vless/main/sub/CF-IPs.txt",
        "https://raw.githubusercontent.com/ircfspace/cf2dns/master/list/irancell.txt",
        "https://www.cloudflare.com/ips-v4",
    ],
    "mokhaberat": [
        "https://raw.githubusercontent.com/NiREvil/vless/main/sub/CF-IPs.txt",
        "https://raw.githubusercontent.com/ircfspace/cf2dns/master/list/mokhaberat.txt",
        "https://www.cloudflare.com/ips-v4",
    ],
}

# رنج‌های رسمی کلودفلر (هم برای اعتبارسنجی و هم برای تولید پشتیبان در صورت خطای گیت‌هاب)
CLOUDFLARE_CIDRS = (
    ipaddress.ip_network("173.245.48.0/20"),
    ipaddress.ip_network("103.21.244.0/22"),
    ipaddress.ip_network("103.22.200.0/22"),
    ipaddress.ip_network("103.31.4.0/22"),
    ipaddress.ip_network("141.101.64.0/18"),
    ipaddress.ip_network("108.162.192.0/18"),
    ipaddress.ip_network("190.93.240.0/20"),
    ipaddress.ip_network("188.114.96.0/20"),
    ipaddress.ip_network("197.234.240.0/22"),
    ipaddress.ip_network("198.41.128.0/17"),
    ipaddress.ip_network("162.158.0.0/15"),
    ipaddress.ip_network("104.16.0.0/13"),
    ipaddress.ip_network("104.24.0.0/14"),
    ipaddress.ip_network("172.64.0.0/13"),
    ipaddress.ip_network("131.0.72.0/22"),
)


def _is_valid_cloudflare_ip(ip_str: str) -> bool:
    """بررسی معتبر بودن فرمت IPv4 و تعلق آن به رنج‌های رسمی کلودفلر"""
    try:
        ip_obj = ipaddress.ip_address(ip_str)
        if ip_obj.version != 4 or ip_obj.is_private or ip_obj.is_loopback:
            return False
        return any(ip_obj in cidr for cidr in CLOUDFLARE_CIDRS)
    except ValueError:
        return False


def _generate_fallback_cloudflare_ips(count: int = 60) -> list[str]:
    """تولید آی‌پی‌های تصادفی از رنج‌های رسمی کلودفلر در صورت در دسترس نبودن گیت‌هاب"""
    generated: set[str] = set()
    while len(generated) < count:
        cidr = random.choice(CLOUDFLARE_CIDRS)
        # انتخاب یک آی‌پی تصادفی داخل رنج (به جز آدرس شبکه و برادکست)
        offset = random.randint(1, cidr.num_addresses - 2)
        ip_str = str(cidr.network_address + offset)
        generated.add(ip_str)
    return list(generated)


async def _fetch_url_text(session: aiohttp.ClientSession, url: str) -> str:
    """دریافت محتوای متنی از لینک منبع با مدیریت خطا و تایم‌اوت"""
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status == 200:
                return await resp.text()
            logger.debug(f"منبع در دسترس نبود ({resp.status}): {url}")
    except Exception as e:
        logger.debug(f"خطا در دریافت از منبع {url}: {e}")
    return ""


async def update_all_clean_ips(max_per_operator: int = 15) -> dict[str, int]:
    """
    دریافت (یا تولید پشتیبان) و تست موازی آی‌پی‌های کلودفلر برای هر سه اپراتور ایران
    و ذخیره سریع‌ترین موارد در دیتابیس.
    """
    summary: dict[str, int] = {"mci": 0, "irancell": 0, "mokhaberat": 0}
    headers = {"User-Agent": "FaraNet-Scraper/1.0"}

    async with aiohttp.ClientSession(headers=headers) as session:
        for operator, urls in GITHUB_SOURCES.items():
            candidate_ips: list[str] = []
            seen: set[str] = set()

            for url in urls:
                raw_text = await _fetch_url_text(session, url)
                if not raw_text:
                    continue

                for match in IPV4_REGEX.findall(raw_text):
                    if match not in seen and _is_valid_cloudflare_ip(match):
                        seen.add(match)
                        candidate_ips.append(match)

            # اگر منابع آنلاین به هر دلیل در دسترس نبودند، از رنج‌های رسمی کلودفلر آی‌پی تولید می‌شود
            if len(candidate_ips) < 30:
                fallback_ips = _generate_fallback_cloudflare_ips(60)
                for ip in fallback_ips:
                    if ip not in seen:
                        seen.add(ip)
                        candidate_ips.append(ip)

            random.shuffle(candidate_ips)
            sample_ips = candidate_ips[:60]

            # تست اتصال موازی پورت 443
            targets = [(idx, ip, 443) for idx, ip in enumerate(sample_ips)]
            ping_results = await batch_tcp_ping(targets, timeout=3.0)

            healthy_ips: list[tuple[str, int]] = []
            for idx, ping in ping_results.items():
                if ping is not None:
                    healthy_ips.append((sample_ips[idx], ping))

            healthy_ips.sort(key=lambda item: item[1])
            top_ips = healthy_ips[:max_per_operator]

            if top_ips:
                await replace_clean_ips(operator, top_ips)
                summary[operator] = len(top_ips)
                logger.info(f"تعداد {len(top_ips)} آی‌پی تمیز کلودفلر برای {operator} به‌روزرسانی شد.")

    return summary

