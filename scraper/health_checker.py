import asyncio
import ipaddress
import socket
import time
from typing import Optional

# حداکثر زمان انتظار برای برقراری اتصال TCP (بر حسب ثانیه)
DEFAULT_TCP_TIMEOUT = 4.0
# تعداد اتصالات هم‌زمان کنترل‌شده برای جلوگیری از فشار به سوکت‌های سرور لینوکس
MAX_CONCURRENT_PINGS = 35
# مدت اعتبار کش موقت DNS در حافظه (ثانیه)
DNS_CACHE_TTL = 300

# کش ساده DNS: {hostname: (resolved_ip, expire_timestamp)}
_dns_cache: dict[str, tuple[str, float]] = {}


def _is_blocked_host(host: str) -> bool:
    """جلوگیری از تست و ذخیره آدرس‌های لوکال یا شبکه داخلی (مقابله با کانفیگ‌های تقلبی)"""
    h = host.lower().strip()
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
        # نام دامنه است (IP نیست)
        return False


async def _resolve_host(host: str) -> Optional[str]:
    """تبدیل دامنه به IP با استفاده از کش ۵ دقیقه‌ای برای جلوگیری از گلوگاه DNS"""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass

    now = time.monotonic()
    cached = _dns_cache.get(host)
    if cached and cached[1] > now:
        return cached[0]

    try:
        loop = asyncio.get_running_loop()
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, None, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM),
            timeout=2.5
        )
        if infos:
            resolved_ip = infos[0][4][0]
            if _is_blocked_host(resolved_ip):
                return None
            _dns_cache[host] = (resolved_ip, now + DNS_CACHE_TTL)
            return resolved_ip
    except Exception:
        return None
    return None


async def tcp_ping(host: str, port: int, timeout: float = DEFAULT_TCP_TIMEOUT) -> Optional[int]:
    """
    برقراری اتصال خالص TCP به سرور و محاسبه دقیق پینگ به میلی‌ثانیه.
    تمام سرورهایی که اتصال TCP را برقرار کنند (صرف‌نظر از عدد پینگ) پذیرفته می‌شوند.
    """
    if not host or not (1 <= port <= 65535):
        return None

    clean_host = host.strip()
    if _is_blocked_host(clean_host):
        return None

    target_ip = await _resolve_host(clean_host)
    if not target_ip:
        return None

    writer = None
    start_time = time.perf_counter()
    try:
        conn_coro = asyncio.open_connection(host=target_ip, port=port)
        _, writer = await asyncio.wait_for(conn_coro, timeout=timeout)
        elapsed_ms = int((time.perf_counter() - start_time) * 1000)
        return max(1, elapsed_ms)
    except Exception:
        return None
    finally:
        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except Exception:
                pass


async def batch_tcp_ping(
    targets: list[tuple[int, str, int]],
    timeout: float = DEFAULT_TCP_TIMEOUT,
    concurrency: int = MAX_CONCURRENT_PINGS
) -> dict[int, Optional[int]]:
    """
    تست پینگ موازی و کنترل‌شده برای فهرستی از آیتم‌های دیتابیس در چرخه ۲ ساعته.
    """
    # پاک‌سازی ورودی‌های منقضی‌شده از کش DNS پیش از شروع پینگ دسته‌ای
    now = time.monotonic()
    expired_keys = [k for k, (_, exp) in _dns_cache.items() if exp <= now]
    for k in expired_keys:
        _dns_cache.pop(k, None)

    semaphore = asyncio.Semaphore(concurrency)
    results: dict[int, Optional[int]] = {}

    async def _worker(item_id: int, host: str, port: int) -> None:
        async with semaphore:
            ping = await tcp_ping(host=host, port=port, timeout=timeout)
            results[item_id] = ping

    tasks = [_worker(item_id, host, port) for item_id, host, port in targets]
    if tasks:
        await asyncio.gather(*tasks)

    return results

