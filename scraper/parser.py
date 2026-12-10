import re
import json
import base64
from urllib.parse import urlparse, parse_qs
from typing import Optional

# الگوهای دقیق با جلوگیری از چسبیدن دو لینک به هم
PROXY_PATTERN = re.compile(
    r"(?:https?://t\.me/proxy|tg://proxy)\?[^\s\"'<>()]+?(?=(?:\s|$|https?://t\.me/proxy|tg://proxy))",
    re.IGNORECASE
)
VLESS_PATTERN = re.compile(
    r"vless://[^\s\"'<>()]+?(?=(?:\s|$|vless://|vmess://))",
    re.IGNORECASE
)
VMESS_PATTERN = re.compile(
    r"vmess://[A-Za-z0-9+/=_-]+",
    re.IGNORECASE
)

# الگوهای پاک‌سازی تبلیغات و شناسه‌های کانال منبع
USERNAME_PATTERN = re.compile(r"@[A-Za-z0-9_]{3,}")
TG_LINK_PATTERN = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/[^\s]+", re.IGNORECASE)
PROMO_KEYWORDS = (
    "عضو شوید", "جوین شید", "جوین شوید", "کانال ما", "فوروارد کنید",
    "تخفیف‌های بیشتر", "لینک کانال", "به ما بپیوندید", "تبلیغات", "کانال تخفیف"
)


def get_proxy_host_port(proxy_url: str) -> Optional[tuple[str, int]]:
    """استخراج host و port از لینک پروکسی (قابل استفاده در اسکرپر و پینگ‌گیر ۲ ساعته)"""
    try:
        parsed = urlparse(proxy_url)
        params = parse_qs(parsed.query)
        server = params.get("server", [None])[0]
        port_str = params.get("port", [None])[0]
        if server and port_str and port_str.isdigit():
            port = int(port_str)
            if 1 <= port <= 65535:
                return server.strip(), port
    except Exception:
        return None
    return None


def extract_proxies(text: str) -> list[dict]:
    """
    استخراج پروکسی‌های MTProto بدون تغییر دادن انکودینگ secret (جلوگیری از خطای Invalid Secret در تلگرام).
    """
    if not text:
        return []

    results = []
    seen_urls = set()

    for match in PROXY_PATTERN.findall(text):
        raw_url = match.rstrip(".,;:!?")
        parsed = urlparse(raw_url)
        params = parse_qs(parsed.query)

        server = params.get("server", [None])[0]
        port_str = params.get("port", [None])[0]
        secret = params.get("secret", [None])[0]

        if not (server and port_str and secret and port_str.isdigit()):
            continue

        port = int(port_str)
        if not (1 <= port <= 65535):
            continue

        # ساخت لینک استاندارد بدون دستکاری کاراکترهای secret
        server_clean = server.strip()
        secret_clean = secret.strip()
        standard_url = f"https://t.me/proxy?server={server_clean}&port={port}&secret={secret_clean}"

        if standard_url not in seen_urls:
            seen_urls.add(standard_url)
            results.append({
                "url": standard_url,
                "host": server_clean,
                "port": port,
            })

    return results


def _decode_vmess_host_port(vmess_uri: str) -> Optional[tuple[str, int]]:
    """دیکد ایمن بخش Base64 کانفیگ vmess برای به دست آوردن سرور و پورت"""
    try:
        b64_part = vmess_uri.split("://", 1)[1].strip()
        padding = len(b64_part) % 4
        if padding:
            b64_part += "=" * (4 - padding)

        decoded_bytes = base64.urlsafe_b64decode(b64_part)
        data = json.loads(decoded_bytes.decode("utf-8", errors="ignore"))

        host = str(data.get("add", "")).strip()
        port = int(str(data.get("port", 0)).strip())
        if host and (1 <= port <= 65535):
            return host, port
    except Exception:
        return None
    return None


def _parse_vless_host_port(vless_uri: str) -> Optional[tuple[str, int]]:
    """استخراج ایمن هاست و پورت از vless با حذف بخش #Remark برای جلوگیری از خطای ایموجی"""
    try:
        uri_without_fragment = vless_uri.split("#", 1)[0]
        parsed = urlparse(uri_without_fragment)
        host = parsed.hostname
        port = parsed.port
        if host and port and (1 <= port <= 65535):
            return host.strip(), int(port)
    except Exception:
        return None
    return None


def get_config_host_port(uri: str, protocol: str) -> Optional[tuple[str, int]]:
    """استخراج host و port از کانفیگ ذخیره شده برای پینگ‌گیر ۲ ساعته"""
    proto = protocol.lower().strip()
    if proto == "vless":
        return _parse_vless_host_port(uri)
    if proto == "vmess":
        return _decode_vmess_host_port(uri)
    return None


def extract_configs(text: str) -> list[dict]:
    """استخراج کانفیگ‌های سالم vless و vmess از متن پیام"""
    if not text:
        return []

    results = []
    seen_uris = set()

    for match in VLESS_PATTERN.findall(text):
        uri = match.rstrip(".,;:!?")
        if uri in seen_uris:
            continue
        hp = _parse_vless_host_port(uri)
        if hp:
            seen_uris.add(uri)
            results.append({
                "uri": uri,
                "protocol": "vless",
                "host": hp[0],
                "port": hp[1],
            })

    for match in VMESS_PATTERN.findall(text):
        uri = match.rstrip(".,;:!?")
        if uri in seen_uris:
            continue
        hp = _decode_vmess_host_port(uri)
        if hp:
            seen_uris.add(uri)
            results.append({
                "uri": uri,
                "protocol": "vmess",
                "host": hp[0],
                "port": hp[1],
            })

    return results


def clean_discount_text(raw_text: str) -> Optional[str]:
    """
    پاک‌سازی کامل پیام کد تخفیف از آیدی‌ها، لینک‌های تلگرامی و عبارات تبلیغاتی منبع
    با حفظ لینک‌های مستقیم سایت‌های خرید (مثل دیجی‌کالا و اسنپ).
    """
    if not raw_text:
        return None

    cleaned_lines = []
    for line in raw_text.splitlines():
        has_tg_ref = ("@" in line) or bool(TG_LINK_PATTERN.search(line))
        # اگر خط شامل کلمات تبلیغاتی و لینک/آیدی تلگرام باشد، کل خط حذف می‌شود
        if any(kw in line for kw in PROMO_KEYWORDS) and has_tg_ref:
            continue

        # حذف آیدی و لینک‌های تلگرامی از خطوط ترکیبی
        line = TG_LINK_PATTERN.sub("", line)
        line = USERNAME_PATTERN.sub("", line)

        # پاک‌سازی برچسب‌های خالی باقی‌مانده مثل "🆔 :" یا "کانال:"
        line = re.sub(r"(?:🆔|کانال|آیدی)\s*:?\s*$", "", line)
        line = re.sub(r"\s{2,}", " ", line).strip(" -|•🔻🔸🔹👉👇:")

        if line:
            cleaned_lines.append(line)

    result = "\n".join(cleaned_lines).strip()

    # جلوگیری از ذخیره پیام‌های کوتاه یا بی‌معنی پس از پاک‌سازی
    if len(result) < 12:
        return None

    return result

