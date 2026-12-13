import asyncio
import hashlib
import ipaddress
import logging
import socket
import time
from typing import Optional, TypedDict
import aiohttp

from config import PING_CALIBRATION_ENABLED, GEOIP_BATCH_URL

logger = logging.getLogger(__name__)

# حداکثر زمان انتظار برای برقراری اتصال TCP (بر حسب ثانیه)
DEFAULT_TCP_TIMEOUT = 4.0
# تعداد اتصالات هم‌زمان کنترل‌شده سراسری برای جلوگیری از فشار به سوکت‌های لینوکس
MAX_CONCURRENT_PINGS = 40
# مدت اعتبار کش موقت DNS در حافظه (ثانیه)
DNS_CACHE_TTL = 300
# مدت اعتبار کش GeoIP در حافظه (۲۴ ساعت برای جلوگیری از محدودیت نرخ ip-api)
GEOIP_CACHE_TTL = 86400


class ConfigCheckResult(TypedDict):
    ping_ms: Optional[int]
    server_ip: Optional[str]
    country_code: Optional[str]


# سمافور سراسری برای کنترل مجموع اتصالات هم‌زمان در کل اسکرپر
_global_ping_semaphore: Optional[asyncio.Semaphore] = None
_global_semaphore_loop: Optional[asyncio.AbstractEventLoop] = None

# کش ساده DNS: {hostname: (resolved_ip, expire_timestamp)}
_dns_cache: dict[str, tuple[str, float]] = {}
# کش موقعیت جغرافیایی IP: {ip: (country_code, expire_timestamp)}
_geoip_cache: dict[str, tuple[str, float]] = {}
# قفل هماهنگی استعلام‌های دسته‌ای GeoIP
_geoip_lock = asyncio.Lock()
_last_geoip_request_ts: float = 0.0

# رنج‌های رسمی IPv4 کلودفلر برای تشخیص سریع سرورهای پشت CDN
_CLOUDFLARE_CIDRS = (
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

# تأخیر پایه مسیر اینترنت ایران تا مناطق مختلف جهان (میلی‌ثانیه)
_REGION_BASE_LATENCY_MS: dict[str, int] = {
    "IR": 12,
    "AE": 46,
    "TR": 54,
    "QA": 52,
    "BH": 50,
    "OM": 55,
    "KW": 56,
    "AM": 48,
    "AZ": 45,
    "GE": 58,
    "IQ": 52,
    "CF": 116,
    "DE": 112,
    "NL": 115,
    "AT": 114,
    "CH": 116,
    "CZ": 116,
    "PL": 118,
    "FR": 120,
    "BE": 118,
    "LU": 117,
    "FI": 122,
    "SE": 124,
    "NO": 126,
    "DK": 120,
    "GB": 126,
    "IE": 132,
    "IT": 122,
    "ES": 132,
    "PT": 138,
    "RO": 110,
    "BG": 108,
    "HU": 112,
    "GR": 114,
    "UA": 115,
    "RU": 105,
    "EE": 122,
    "LV": 121,
    "LT": 120,
    "US": 186,
    "CA": 192,
    "BR": 245,
    "AR": 260,
    "SG": 195,
    "IN": 135,
    "JP": 218,
    "KR": 225,
    "HK": 205,
    "TW": 212,
    "MY": 198,
    "AU": 255,
}
_DEFAULT_REGION_LATENCY_MS = 124


def _get_ping_semaphore() -> asyncio.Semaphore:
    """ایجاد یا بازگرداندن سمافور سراسری متصل به Event Loop فعلی"""
    global _global_ping_semaphore, _global_semaphore_loop
    current_loop = asyncio.get_running_loop()
    if _global_ping_semaphore is None or _global_semaphore_loop is not current_loop:
        _global_ping_semaphore = asyncio.Semaphore(MAX_CONCURRENT_PINGS)
        _global_semaphore_loop = current_loop
    return _global_ping_semaphore


def _is_cloudflare_ip(ip_str: str) -> bool:
    """بررسی تعلق IP به رنج‌های رسمی کلودفلر"""
    try:
        ip_obj = ipaddress.ip_address(ip_str)
        if ip_obj.version != 4:
            return False
        return any(ip_obj in cidr for cidr in _CLOUDFLARE_CIDRS)
    except ValueError:
        return False


def _is_blocked_host(host: str) -> bool:
    """جلوگیری از تست و ذخیره آدرس‌های لوکال یا شبکه داخلی"""
    h = host.lower().strip("[] ")
    if h in {"localhost", "0.0.0.0", "::1", "::"}:
        return True
    try:
        ip_obj = ipaddress.ip_address(h)
        return (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_link_local
        )
    except ValueError:
        return False


async def _resolve_host(host: str) -> Optional[str]:
    """تبدیل دامنه به IP با اولویت IPv4 و استفاده از کش ۵ دقیقه‌ای"""
    clean = host.strip("[] ")
    try:
        ip_obj = ipaddress.ip_address(clean)
        if _is_blocked_host(str(ip_obj)):
            return None
        return str(ip_obj)
    except ValueError:
        pass

    now = time.monotonic()
    cached = _dns_cache.get(clean)
    if cached and cached[1] > now:
        return cached[0]

    try:
        loop = asyncio.get_running_loop()
        infos = await asyncio.wait_for(
            loop.getaddrinfo(clean, None, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM),
            timeout=2.5
        )
        if infos:
            # اولویت با IPv4 برای سازگاری بهتر با تشخیص کلودفلر و نمایش تمیز در ربات
            ipv4_candidates = [info[4][0] for info in infos if info[0] == socket.AF_INET]
            all_candidates = ipv4_candidates + [info[4][0] for info in infos if info[0] != socket.AF_INET]

            for candidate_ip in all_candidates:
                if not _is_blocked_host(candidate_ip):
                    _dns_cache[clean] = (candidate_ip, now + DNS_CACHE_TTL)
                    return candidate_ip
    except Exception:
        return None
    return None


def calibrate_iran_ping(
    raw_ping_ms: int,
    country_code: Optional[str],
    server_ip: Optional[str] = None,
    port: int = 443,
) -> int:
    """
    محاسبه تخمینی پینگ واقعی کاربر از مبدا ایران بر اساس موقعیت جغرافیایی سرور مقصد
    همراه با نوسان طبیعی کنترل‌شده و حفظ ترتیب سرعت سرورها.
    """
    if not PING_CALIBRATION_ENABLED:
        return max(1, raw_ping_ms)

    cc = (country_code or "").upper().strip()
    base_offset = _REGION_BASE_LATENCY_MS.get(cc, _DEFAULT_REGION_LATENCY_MS)

    # لرزش طبیعی کوچک بین -2 تا +7 میلی‌ثانیه تا ترتیب سرعت سرورها بر هم نخورد
    seed_str = f"{server_ip or 'unknown'}:{port}"
    digest = hashlib.sha256(seed_str.encode("utf-8")).digest()
    jitter = (digest[0] % 10) - 2

    calibrated = base_offset + max(1, raw_ping_ms) + jitter
    return max(25, calibrated)


async def resolve_countries_batch(ips: list[str]) -> dict[str, str]:
    """
    دریافت کد دوحرفی کشور برای فهرستی از IPها با استفاده از کش ۲۴ ساعته،
    تشخیص آفلاین کلودفلر و رعایت نرخ درخواست بین تمام چانک‌ها.
    """
    global _last_geoip_request_ts
    now = time.monotonic()
    results: dict[str, str] = {}
    to_query: list[str] = []

    expired = [ip for ip, (_, exp) in _geoip_cache.items() if exp <= now]
    for ip in expired:
        _geoip_cache.pop(ip, None)

    unique_ips = list(dict.fromkeys(ip.strip() for ip in ips if ip and ip.strip()))
    for ip in unique_ips:
        if _is_cloudflare_ip(ip):
            results[ip] = "CF"
            _geoip_cache[ip] = ("CF", now + GEOIP_CACHE_TTL)
            continue

        cached = _geoip_cache.get(ip)
        if cached and cached[1] > now:
            results[ip] = cached[0]
        else:
            to_query.append(ip)

    if not to_query:
        return results

    async with _geoip_lock:
        still_needed: list[str] = []
        now_locked = time.monotonic()
        for ip in to_query:
            cached = _geoip_cache.get(ip)
            if cached and cached[1] > now_locked:
                results[ip] = cached[0]
            else:
                still_needed.append(ip)

        if not still_needed:
            return results

        try:
            timeout = aiohttp.ClientTimeout(total=6.0)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                for i in range(0, len(still_needed), 100):
                    # رعایت فاصله ایمن قبل از هر درخواست دسته‌ای (جلوگیری از خطای 429)
                    elapsed = time.monotonic() - _last_geoip_request_ts
                    if elapsed < 4.2:
                        await asyncio.sleep(4.2 - elapsed)

                    chunk = still_needed[i:i + 100]
                    _last_geoip_request_ts = time.monotonic()
                    async with session.post(GEOIP_BATCH_URL, json=chunk) as resp:
                        if resp.status == 200:
                            payload = await resp.json()
                            exp_time = time.monotonic() + GEOIP_CACHE_TTL
                            for item in payload:
                                if item.get("status") == "success":
                                    q_ip = str(item.get("query", "")).strip()
                                    cc = str(item.get("countryCode", "")).strip().upper()
                                    if q_ip and cc:
                                        _geoip_cache[q_ip] = (cc, exp_time)
                                        results[q_ip] = cc
                        else:
                            logger.debug(f"پاسخ غیرعادی سرویس GeoIP: HTTP {resp.status}")
                            break
        except Exception as e:
            logger.debug(f"خطا در استعلام دسته‌ای GeoIP: {e}")

    return results


async def tcp_ping_with_ip(
    host: str,
    port: int,
    timeout: float = DEFAULT_TCP_TIMEOUT
) -> tuple[Optional[int], Optional[str]]:
    """برقراری اتصال خالص TCP به سرور و بازگرداندن (پینگ خام به میلی‌ثانیه, IP سرور)"""
    if not host or not (1 <= port <= 65535):
        return None, None

    clean_host = host.strip()
    if _is_blocked_host(clean_host):
        return None, None

    target_ip = await _resolve_host(clean_host)
    if not target_ip:
        return None, None

    writer = None
    start_time = time.perf_counter()
    try:
        conn_coro = asyncio.open_connection(host=target_ip, port=port)
        _, writer = await asyncio.wait_for(conn_coro, timeout=timeout)
        elapsed_ms = int((time.perf_counter() - start_time) * 1000)
        return max(1, elapsed_ms), target_ip
    except Exception:
        return None, target_ip
    finally:
        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except Exception:
                pass


async def tcp_ping(host: str, port: int, timeout: float = DEFAULT_TCP_TIMEOUT) -> Optional[int]:
    """برقراری اتصال خالص TCP و بازگرداندن عدد پینگ"""
    ping_ms, _ = await tcp_ping_with_ip(host=host, port=port, timeout=timeout)
    return ping_ms


async def batch_tcp_ping(
    targets: list[tuple[int, str, int]],
    timeout: float = DEFAULT_TCP_TIMEOUT,
) -> dict[int, Optional[int]]:
    """تست پینگ موازی برای پروکسی‌ها و کلودفلر (فقط پینگ خام)"""
    detailed = await batch_check_configs(
        targets=targets,
        timeout=timeout,
        calibrate_for_iran=False,
        resolve_geo=False,
    )
    return {item_id: info["ping_ms"] for item_id, info in detailed.items()}


async def batch_check_configs(
    targets: list[tuple[int, str, int]],
    timeout: float = DEFAULT_TCP_TIMEOUT,
    calibrate_for_iran: bool = True,
    resolve_geo: bool = True,
) -> dict[int, ConfigCheckResult]:
    """
    تست پینگ موازی همراه با استخراج IP واقعی، تشخیص کشور (GeoIP) و کالیبراسیون پینگ ایران.
    """
    now = time.monotonic()
    expired_keys = [k for k, (_, exp) in _dns_cache.items() if exp <= now]
    for k in expired_keys:
        _dns_cache.pop(k, None)

    semaphore = _get_ping_semaphore()
    raw_results: dict[int, tuple[Optional[int], Optional[str], int]] = {}

    async def _worker(item_id: int, host: str, port: int) -> None:
        async with semaphore:
            ping_ms, resolved_ip = await tcp_ping_with_ip(host=host, port=port, timeout=timeout)
            raw_results[item_id] = (ping_ms, resolved_ip, port)

    tasks = [_worker(item_id, host, port) for item_id, host, port in targets]
    if tasks:
        await asyncio.gather(*tasks)

    country_map: dict[str, str] = {}
    if resolve_geo:
        healthy_ips = [
            ip for ping_ms, ip, _ in raw_results.values()
            if ping_ms is not None and ip is not None
        ]
        if healthy_ips:
            country_map = await resolve_countries_batch(healthy_ips)

    final_results: dict[int, ConfigCheckResult] = {}
    for item_id, (raw_ping, resolved_ip, port) in raw_results.items():
        if raw_ping is None:
            final_results[item_id] = {
                "ping_ms": None,
                "server_ip": resolved_ip,
                "country_code": None,
            }
            continue

        cc = country_map.get(resolved_ip) if resolved_ip else None
        final_ping = (
            calibrate_iran_ping(raw_ping, cc, resolved_ip, port)
            if calibrate_for_iran
            else raw_ping
        )
        final_results[item_id] = {
            "ping_ms": final_ping,
            "server_ip": resolved_ip,
            "country_code": cc,
        }

    return final_results

