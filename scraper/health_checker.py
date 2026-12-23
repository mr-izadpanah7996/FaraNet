import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import os
import socket
import tempfile
import time
from typing import Optional, TypedDict
import aiohttp

from telethon import TelegramClient
from telethon.network.connection import ConnectionTcpMTProxyRandomizedIntermediate
from telethon.sessions import MemorySession

from config import (
    API_ID,
    API_HASH,
    CONFIG_PING_OFFSET_MIN,
    CONFIG_PING_OFFSET_MAX,
    GEOIP_BATCH_URL,
    XRAY_BIN_PATH,
    XRAY_TEST_URL,
    XRAY_TEST_TIMEOUT,
    XRAY_BATCH_SIZE,
)
from scraper.parser import build_xray_outbound

logger = logging.getLogger(__name__)

# حداکثر زمان انتظار برای برقراری اتصال TCP / MTProto (بر حسب ثانیه)
DEFAULT_TCP_TIMEOUT = 4.0
# تعداد اتصالات هم‌زمان کنترل‌شده سراسری برای تست پروکسی‌ها و کلودفلر
MAX_CONCURRENT_PINGS = 25
# حداکثر تعداد پروسس‌های هم‌زمان Xray برای جلوگیری از فشار CPU در پیام‌های شلوغ
MAX_CONCURRENT_XRAY_BATCHES = 2
# مدت اعتبار کش موقت DNS در حافظه (ثانیه)
DNS_CACHE_TTL = 300
# مدت اعتبار کش GeoIP در حافظه (۲۴ ساعت برای جلوگیری از محدودیت نرخ ip-api)
GEOIP_CACHE_TTL = 86400


class ConfigCheckResult(TypedDict):
    ping_ms: Optional[int]
    server_ip: Optional[str]
    country_code: Optional[str]


# سمافورها و قفل‌های سراسری متصل به Event Loop فعلی
_global_ping_semaphore: Optional[asyncio.Semaphore] = None
_global_xray_semaphore: Optional[asyncio.Semaphore] = None
_xray_startup_lock: Optional[asyncio.Lock] = None
_geoip_lock: Optional[asyncio.Lock] = None
_sync_primitives_loop: Optional[asyncio.AbstractEventLoop] = None

# کش ساده DNS: {hostname: (resolved_ip, expire_timestamp)}
_dns_cache: dict[str, tuple[str, float]] = {}
# کش موقعیت جغرافیایی IP: {ip: (country_code, expire_timestamp)}
_geoip_cache: dict[str, tuple[str, float]] = {}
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


def _get_stable_ping_offset(uri: str) -> int:
    """
    تولید یک آفست ثابت بین CONFIG_PING_OFFSET_MIN تا CONFIG_PING_OFFSET_MAX
    بر اساس URI کانفیگ تا عدد پینگ در چرخه‌های مختلف ۴۵ دقیقه‌ای بی‌دلیل تغییر نکند.
    """
    low = min(CONFIG_PING_OFFSET_MIN, CONFIG_PING_OFFSET_MAX)
    high = max(CONFIG_PING_OFFSET_MIN, CONFIG_PING_OFFSET_MAX)
    span = max(1, high - low + 1)
    clean = (uri or "").strip()
    digest = hashlib.sha256(clean.encode("utf-8")).digest()
    val = int.from_bytes(digest[:4], "big")
    return low + (val % span)


def _ensure_sync_primitives() -> tuple[
    asyncio.Semaphore, asyncio.Semaphore, asyncio.Lock, asyncio.Lock
]:
    """ایجاد یا بازگرداندن ابزارهای هم‌زمانی متصل به Event Loop فعلی"""
    global _global_ping_semaphore, _global_xray_semaphore
    global _xray_startup_lock, _geoip_lock, _sync_primitives_loop

    current_loop = asyncio.get_running_loop()
    if (
        _global_ping_semaphore is None
        or _global_xray_semaphore is None
        or _xray_startup_lock is None
        or _geoip_lock is None
        or _sync_primitives_loop is not current_loop
    ):
        _global_ping_semaphore = asyncio.Semaphore(MAX_CONCURRENT_PINGS)
        _global_xray_semaphore = asyncio.Semaphore(MAX_CONCURRENT_XRAY_BATCHES)
        _xray_startup_lock = asyncio.Lock()
        _geoip_lock = asyncio.Lock()
        _sync_primitives_loop = current_loop

    return (
        _global_ping_semaphore,
        _global_xray_semaphore,
        _xray_startup_lock,
        _geoip_lock,
    )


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
            ipv4_candidates = [info[4][0] for info in infos if info[0] == socket.AF_INET]
            all_candidates = ipv4_candidates + [info[4][0] for info in infos if info[0] != socket.AF_INET]

            for candidate_ip in all_candidates:
                if not _is_blocked_host(candidate_ip):
                    _dns_cache[clean] = (candidate_ip, now + DNS_CACHE_TTL)
                    return candidate_ip
    except Exception:
        return None
    return None


async def resolve_countries_batch(ips: list[str]) -> dict[str, str]:
    """
    دریافت کد دوحرفی کشور برای فهرستی از IPها با استفاده از کش ۲۴ ساعته،
    تشخیص آفلاین کلودفلر و رعایت نرخ درخواست بین تمام چانک‌ها.
    """
    global _last_geoip_request_ts
    _, _, _, geoip_lock = _ensure_sync_primitives()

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

    async with geoip_lock:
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


# ==================== ۱. تست TCP برای آی‌پی‌های کلودفلر ====================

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
                await asyncio.wait_for(writer.wait_closed(), timeout=0.3)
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
    """تست پینگ موازی TCP برای آی‌پی‌های کلودفلر"""
    now = time.monotonic()
    expired_keys = [k for k, (_, exp) in _dns_cache.items() if exp <= now]
    for k in expired_keys:
        _dns_cache.pop(k, None)

    ping_sem, _, _, _ = _ensure_sync_primitives()
    results: dict[int, Optional[int]] = {}

    async def _worker(item_id: int, host: str, port: int) -> None:
        async with ping_sem:
            ping_ms, _ = await tcp_ping_with_ip(host=host, port=port, timeout=timeout)
            results[item_id] = ping_ms

    tasks = [_worker(item_id, host, port) for item_id, host, port in targets]
    if tasks:
        await asyncio.gather(*tasks)

    return results


# ==================== ۲. تست واقعی پروکسی‌های MTProto / Fake-TLS با Telethon ====================

def _normalize_mtproto_secret_hex(secret: str) -> Optional[str]:
    """
    اعتبارسنجی و تبدیل سکرت MTProto (هر دو فرمت Hex و Base64) به فرمت Hex استاندارد
    مورد نیاز Telethon.
    """
    clean = (secret or "").strip()
    if len(clean) < 16:
        return None

    raw_bytes: Optional[bytes] = None
    # تلاش ۱: دیکد به عنوان Hex
    if len(clean) >= 32 and len(clean) % 2 == 0:
        try:
            raw_bytes = bytes.fromhex(clean)
        except ValueError:
            raw_bytes = None

    # تلاش ۲: دیکد به عنوان Base64 استاندارد یا URL-safe
    if raw_bytes is None:
        try:
            b64_std = clean.replace("-", "+").replace("_", "/")
            padding = len(b64_std) % 4
            if padding:
                b64_std += "=" * (4 - padding)
            raw_bytes = base64.b64decode(b64_std, validate=True)
        except Exception:
            return None

    if not raw_bytes or len(raw_bytes) < 16:
        return None

    # سکرت Fake-TLS (ee...)
    if raw_bytes[0] == 0xEE and len(raw_bytes) > 17:
        sni = raw_bytes[17:].decode("ascii", errors="ignore").strip(" \t\r\n\x00")
        if sni and "." in sni and not any(ch.isspace() for ch in sni):
            return raw_bytes.hex()
        return None

    # سکرت DD (dd...)
    if raw_bytes[0] == 0xDD and len(raw_bytes) == 17:
        return raw_bytes.hex()

    # سکرت استاندارد (16 بایت)
    if len(raw_bytes) == 16:
        return raw_bytes.hex()

    return None


async def check_mtproto_proxy(
    host: str,
    port: int,
    secret: str,
    timeout: float = DEFAULT_TCP_TIMEOUT,
) -> Optional[int]:
    """
    تست واقعی سلامت پروکسی MTProto با استفاده از Telethon (بدون لاگین اکانت):
    - تبدیل و اعتبارسنجی سکرت به فرمت Hex
    - اتصال واقعی از طریق ConnectionTcpMTProxyRandomizedIntermediate به دیتاسنتر تلگرام
    - قطع فوری اتصال در صورت موفقیت
    خروجی: زمان اتصال به میلی‌ثانیه یا None در صورت خرابی/فیک بودن پروکسی.
    """
    if not host or not (1 <= port <= 65535):
        return None

    hex_secret = _normalize_mtproto_secret_hex(secret)
    if not hex_secret:
        return None

    clean_host = host.strip()
    if _is_blocked_host(clean_host):
        return None

    target_ip = await _resolve_host(clean_host)
    if not target_ip:
        return None

    client = TelegramClient(
        MemorySession(),
        API_ID,
        API_HASH,
        connection=ConnectionTcpMTProxyRandomizedIntermediate,
        proxy=(target_ip, port, hex_secret),
        connection_retries=1,
        retry_delay=0,
        timeout=timeout,
        auto_reconnect=False,
    )

    start_time = time.perf_counter()
    try:
        await asyncio.wait_for(client.connect(), timeout=timeout + 1.0)
        if client.is_connected():
            elapsed_ms = int((time.perf_counter() - start_time) * 1000)
            return max(1, elapsed_ms)
        return None
    except Exception:
        return None
    finally:
        try:
            await asyncio.wait_for(client.disconnect(), timeout=1.0)
        except Exception:
            pass


async def batch_check_proxies(
    targets: list[tuple[int, str, int, str]],
    timeout: float = DEFAULT_TCP_TIMEOUT,
) -> dict[int, Optional[int]]:
    """
    تست سلامت موازی پروکسی‌های MTProto / Fake-TLS با Telethon.
    ورودی targets: لیستی از (item_id, host, port, secret)
    """
    now = time.monotonic()
    expired_keys = [k for k, (_, exp) in _dns_cache.items() if exp <= now]
    for k in expired_keys:
        _dns_cache.pop(k, None)

    ping_sem, _, _, _ = _ensure_sync_primitives()
    results: dict[int, Optional[int]] = {}

    async def _worker(item_id: int, host: str, port: int, secret: str) -> None:
        async with ping_sem:
            results[item_id] = await check_mtproto_proxy(
                host=host,
                port=port,
                secret=secret,
                timeout=timeout,
            )

    tasks = [
        _worker(item_id, host, port, secret)
        for item_id, host, port, secret in targets
    ]
    if tasks:
        await asyncio.gather(*tasks)

    return results


# ==================== ۳. تست واقعی اتصال کانفیگ‌ها (Real Delay) با Xray-core ====================

def _allocate_free_ports(count: int) -> list[int]:
    """یافتن تعدادی پورت آزاد روی 127.0.0.1 برای اینباندهای موقت Xray"""
    sockets: list[socket.socket] = []
    ports: list[int] = []
    try:
        for _ in range(count):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            ports.append(s.getsockname()[1])
            sockets.append(s)
    finally:
        for s in sockets:
            try:
                s.close()
            except Exception:
                pass
    return ports


async def _wait_for_local_port(
    port: int,
    proc: asyncio.subprocess.Process,
    max_wait: float = 2.0,
) -> bool:
    """انتظار تا هسته Xray روی پورت لوکال آماده شود (با خروج فوری در صورت کرش پروسس)"""
    deadline = time.monotonic() + max_wait
    while time.monotonic() < deadline:
        if proc.returncode is not None:
            return False
        writer = None
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port),
                timeout=0.2,
            )
            return True
        except Exception:
            await asyncio.sleep(0.06)
        finally:
            if writer is not None:
                try:
                    writer.close()
                    await writer.wait_closed()
                except Exception:
                    pass
    return False


async def _probe_via_local_proxy(
    session: aiohttp.ClientSession,
    port: int,
    timeout: float,
) -> Optional[int]:
    """ارسال درخواست واقعی generate_204 از طریق تونل Xray و اندازه‌گیری Real Delay"""
    proxy_url = f"http://127.0.0.1:{port}"
    start_time = time.perf_counter()
    try:
        req_timeout = aiohttp.ClientTimeout(total=timeout)
        async with session.get(
            XRAY_TEST_URL,
            proxy=proxy_url,
            timeout=req_timeout,
            allow_redirects=False,
        ) as resp:
            if resp.status in (200, 204):
                elapsed_ms = int((time.perf_counter() - start_time) * 1000)
                return max(1, elapsed_ms)
    except Exception:
        return None
    return None


async def _run_xray_batch(
    batch_entries: list[tuple[int, dict]],
    timeout: float = XRAY_TEST_TIMEOUT,
) -> dict[int, Optional[int]]:
    """
    اجرای ایمن یک پروسس Xray-core برای دسته‌ای از کانفیگ‌ها (Multi-Outbound).
    در صورت کرش Xray به دلیل وجود یک کانفیگ معیوب، دسته به دو نیم تقسیم و مجدداً تست می‌شود
    تا کانفیگ‌های سالم دسته از دست نروند.
    """
    results: dict[int, Optional[int]] = {item_id: None for item_id, _ in batch_entries}
    if not batch_entries:
        return results

    if not os.path.isfile(XRAY_BIN_PATH):
        logger.error(f"باینری Xray در مسیر {XRAY_BIN_PATH} یافت نشد!")
        return results

    _, _, startup_lock, _ = _ensure_sync_primitives()

    tmp_path: Optional[str] = None
    proc: Optional[asyncio.subprocess.Process] = None
    port_map: list[tuple[int, int]] = []
    started_ok = False

    try:
        async with startup_lock:
            ports = _allocate_free_ports(len(batch_entries))
            inbounds: list[dict] = []
            outbounds: list[dict] = []
            rules: list[dict] = []

            for idx, ((item_id, outbound_cfg), port) in enumerate(zip(batch_entries, ports)):
                in_tag = f"in_{idx}"
                out_tag = outbound_cfg["tag"]
                inbounds.append({
                    "tag": in_tag,
                    "listen": "127.0.0.1",
                    "port": port,
                    "protocol": "http",
                })
                outbounds.append(outbound_cfg)
                rules.append({
                    "type": "field",
                    "inboundTag": [in_tag],
                    "outboundTag": out_tag,
                })
                port_map.append((item_id, port))

            xray_config = {
                "log": {"loglevel": "none"},
                "inbounds": inbounds,
                "outbounds": outbounds,
                "routing": {"rules": rules},
            }

            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".json",
                prefix="faranet_xray_",
                delete=False,
                encoding="utf-8",
            ) as tmp_file:
                json.dump(xray_config, tmp_file, ensure_ascii=False)
                tmp_path = tmp_file.name

            proc = await asyncio.create_subprocess_exec(
                XRAY_BIN_PATH,
                "run",
                "-c",
                tmp_path,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )

            started_ok = await _wait_for_local_port(ports[0], proc, max_wait=2.0)

        if not started_ok or proc.returncode is not None:
            if proc and proc.stderr:
                try:
                    err_bytes = await asyncio.wait_for(proc.stderr.read(300), timeout=0.5)
                    if err_bytes:
                        logger.debug(
                            f"خطای استارت دسته {len(batch_entries)}تایی Xray: "
                            f"{err_bytes.decode('utf-8', errors='ignore').strip()}"
                        )
                except Exception:
                    pass
        else:
            connector = aiohttp.TCPConnector(limit=len(port_map) + 5, force_close=True)
            async with aiohttp.ClientSession(connector=connector) as session:
                probe_tasks = [
                    _probe_via_local_proxy(session, port, timeout)
                    for _, port in port_map
                ]
                delays = await asyncio.gather(*probe_tasks)

            for (item_id, _), delay_ms in zip(port_map, delays):
                results[item_id] = delay_ms

    except Exception as e:
        logger.debug(f"خطا در اجرای تست دسته‌ای Xray: {e}")
    finally:
        if proc is not None:
            try:
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.wait()
            except Exception:
                pass
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass

    if not started_ok and len(batch_entries) > 1:
        mid = len(batch_entries) // 2
        left_res = await _run_xray_batch(batch_entries[:mid], timeout=timeout)
        right_res = await _run_xray_batch(batch_entries[mid:], timeout=timeout)
        results.update(left_res)
        results.update(right_res)

    return results


async def batch_check_configs_xray(
    targets: list[tuple[int, str, str, str, int]],
    timeout: float = XRAY_TEST_TIMEOUT,
    resolve_geo: bool = True,
) -> dict[int, ConfigCheckResult]:
    """
    تست واقعی اتصال کانفیگ‌ها با Xray-core (generate_204) به همراه استخراج IP و کشور سرور.
    به پینگ خام Xray یک آفست ثابت بین CONFIG_PING_OFFSET_MIN و CONFIG_PING_OFFSET_MAX
    بر اساس URI کانفیگ اضافه می‌شود تا عدد نمایشی برای کاربر ایرانی منطقی‌تر باشد.
    ورودی targets: لیستی از (item_id, uri, protocol, host, port)
    """
    now = time.monotonic()
    expired_keys = [k for k, (_, exp) in _dns_cache.items() if exp <= now]
    for k in expired_keys:
        _dns_cache.pop(k, None)

    final_results: dict[int, ConfigCheckResult] = {
        item_id: {"ping_ms": None, "server_ip": None, "country_code": None}
        for item_id, _, _, _, _ in targets
    }
    if not targets:
        return final_results

    ping_sem, xray_sem, _, _ = _ensure_sync_primitives()
    resolved_ips: dict[int, Optional[str]] = {}
    uri_map: dict[int, str] = {item_id: uri for item_id, uri, _, _, _ in targets}

    async def _resolve_worker(item_id: int, host: str) -> None:
        async with ping_sem:
            if _is_blocked_host(host):
                resolved_ips[item_id] = None
            else:
                resolved_ips[item_id] = await _resolve_host(host)

    await asyncio.gather(*[_resolve_worker(item_id, host) for item_id, _, _, host, _ in targets])

    valid_outbounds: list[tuple[int, dict]] = []
    for item_id, uri, protocol, host, port in targets:
        ip = resolved_ips.get(item_id)
        final_results[item_id]["server_ip"] = ip
        if not ip or not (1 <= port <= 65535):
            continue
        outbound = build_xray_outbound(uri, protocol, tag=f"out_{item_id}")
        if outbound:
            valid_outbounds.append((item_id, outbound))

    batch_size = max(1, XRAY_BATCH_SIZE)
    for i in range(0, len(valid_outbounds), batch_size):
        chunk = valid_outbounds[i:i + batch_size]
        async with xray_sem:
            delays = await _run_xray_batch(chunk, timeout=timeout)
        for item_id, delay_ms in delays.items():
            if delay_ms is not None:
                offset = _get_stable_ping_offset(uri_map.get(item_id, ""))
                final_results[item_id]["ping_ms"] = delay_ms + offset
            else:
                final_results[item_id]["ping_ms"] = None

    if resolve_geo:
        healthy_ips = [
            info["server_ip"]
            for info in final_results.values()
            if info["ping_ms"] is not None and info["server_ip"] is not None
        ]
        if healthy_ips:
            country_map = await resolve_countries_batch(healthy_ips)
            for info in final_results.values():
                if info["ping_ms"] is not None and info["server_ip"]:
                    info["country_code"] = country_map.get(info["server_ip"])

    return final_results

    