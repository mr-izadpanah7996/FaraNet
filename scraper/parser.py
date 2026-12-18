import re
import json
import base64
from urllib.parse import urlparse, parse_qs, quote, unquote
from typing import Optional

BRAND_NAME = "FaraNet"

# شبکه‌ها و متدهای رمزنگاری مجاز در Xray-core برای جلوگیری از کرش در اجرای دسته‌ای
_VALID_XRAY_NETWORKS = {"tcp", "raw", "ws", "grpc", "httpupgrade", "xhttp", "splithttp", "h2", "http", "kcp"}
_VALID_VMESS_SCY = {"auto", "aes-128-gcm", "chacha20-poly1305", "none", "zero"}
_HEX_PATTERN = re.compile(r"^[0-9a-fA-F]*$")

# جدول تبدیل اعداد فارسی و عربی به انگلیسی برای پورت و IP
_PERSIAN_ARABIC_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

# الگوهای دقیق با جلوگیری از چسبیدن دو لینک به هم یا جذب کاراکترهای مارک‌داون (`)
PROXY_PATTERN = re.compile(
    r"(?:https?://t\.me/proxy|tg://proxy)\?[^\s\"'<>()`]+?(?=(?:\s|$|`+|https?://t\.me/proxy|tg://proxy))",
    re.IGNORECASE
)
VLESS_PATTERN = re.compile(
    r"vless://[^\s\"'<>()`]+?(?=(?:\s|$|`+|vless://|vmess://))",
    re.IGNORECASE
)
VMESS_PATTERN = re.compile(
    r"vmess://[A-Za-z0-9+/=_-]+",
    re.IGNORECASE
)

# الگوهای استخراج پروکسی از متن‌های ساختاریافته (سرور / پورت / سکرت)
_STRUCT_SERVER_RE = re.compile(
    r"(?:server|host|ip|address|سرور|آی[\s\u200c]*پی|آدرس)\s*[:=：\-»›]\s*[`\"']?([A-Za-z0-9.\-:\[\]]+)[`\"']?",
    re.IGNORECASE
)
_STRUCT_PORT_RE = re.compile(
    r"(?:port|پورت)\s*[:=：\-»›]\s*[`\"']?([0-9۰-۹٠-٩]{1,5})[`\"']?",
    re.IGNORECASE
)
_STRUCT_SECRET_RE = re.compile(
    r"(?:secret|pass(?:word)?|key|سکرت|رمز(?:\s*عبور)?|کلید)\s*[:=：\-»›]\s*[`\"']?([A-Za-z0-9+/=_-]{16,})[`\"']?",
    re.IGNORECASE
)
_VALID_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]+$")

# الگوهای پاک‌سازی تبلیغات و شناسه‌های کانال منبع
USERNAME_PATTERN = re.compile(r"@[A-Za-z0-9_]{3,}")
TG_LINK_PATTERN = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/[^\s]+", re.IGNORECASE)
PROMO_KEYWORDS = (
    "عضو شوید", "جوین شید", "جوین شوید", "کانال ما", "فوروارد کنید",
    "تخفیف‌های بیشتر", "لینک کانال", "به ما بپیوندید", "تبلیغات", "کانال تخفیف"
)


def _lower_query_params(query: str) -> dict[str, list[str]]:
    """تبدیل تمام کلیدهای پارامترهای URL به حروف کوچک برای جلوگیری از خطای حساسیت حروف"""
    raw = parse_qs(query, keep_blank_values=False)
    return {k.lower(): v for k, v in raw.items()}


def _clean_proxy_secret(raw_secret: str) -> Optional[str]:
    """
    پاک‌سازی ایمن سکرت پروکسی:
    - بازگرداندن '+' در سکرت‌های Base64 که توسط parse_qs به فاصله تبدیل شده است
    - بررسی حداقل طول معتبر
    """
    sec = raw_secret.strip().replace(" ", "+")
    if len(sec) < 16 or any(ch.isspace() for ch in sec):
        return None
    return sec


def _is_valid_proxy_host(candidate: str) -> bool:
    """اعتبارسنجی آدرس سرور پروکسی (دامنه، IPv4 یا IPv6) و رد کردن پروتکل‌هایی مثل https:"""
    clean = candidate.strip().rstrip(".,;:!?").lower()
    if not clean or clean.startswith(("http:", "https:", "tg:")):
        return False
    if not _VALID_HOST_RE.match(clean):
        return False
    if "." in clean:
        return not clean.startswith(".") and not clean.endswith(".")
    # IPv6 حداقل دو علامت ':' دارد
    return clean.count(":") >= 2


def get_proxy_details(proxy_url: str) -> Optional[tuple[str, int, str]]:
    """استخراج host، port و secret از لینک پروکسی (برای تست واقعی MTProto / Fake-TLS)"""
    try:
        parsed = urlparse(proxy_url)
        params = _lower_query_params(parsed.query)
        server = params.get("server", [None])[0]
        port_raw = params.get("port", [None])[0]
        secret_raw = params.get("secret", [None])[0]
        if not (server and port_raw and secret_raw):
            return None

        port_str = port_raw.translate(_PERSIAN_ARABIC_DIGITS).strip()
        secret_clean = _clean_proxy_secret(secret_raw)
        if not (port_str.isdigit() and secret_clean):
            return None

        port = int(port_str)
        server_clean = server.strip().lower()
        if (1 <= port <= 65535) and _is_valid_proxy_host(server_clean):
            return server_clean, port, secret_clean
    except Exception:
        return None
    return None


def get_proxy_host_port(proxy_url: str) -> Optional[tuple[str, int]]:
    """استخراج host و port از لینک پروکسی"""
    details = get_proxy_details(proxy_url)
    if details:
        return details[0], details[1]
    return None


def _extract_structured_proxies(text: str) -> list[tuple[str, int, str]]:
    """
    استخراج پروکسی‌هایی که به صورت متنی (سرور / پورت / سکرت) در پست کانال‌ها نوشته شده‌اند.
    پشتیبانی از چندین بلوک پروکسی در یک پیام و اعداد فارسی/عربی.
    """
    found: list[tuple[str, int, str]] = []
    cur_server: Optional[str] = None
    cur_port: Optional[int] = None
    cur_secret: Optional[str] = None

    for line in text.splitlines():
        s_match = _STRUCT_SERVER_RE.search(line)
        p_match = _STRUCT_PORT_RE.search(line)
        sec_match = _STRUCT_SECRET_RE.search(line)

        if s_match:
            candidate = s_match.group(1).strip().rstrip(".,;:!?").lower()
            if _is_valid_proxy_host(candidate):
                # اگر بلوک جدیدی شروع شد، مقادیر ناقص قبلی را ریست می‌کنیم
                if cur_server is not None and not (cur_port and cur_secret):
                    cur_port = None
                    cur_secret = None
                cur_server = candidate

        if p_match:
            port_str = p_match.group(1).translate(_PERSIAN_ARABIC_DIGITS)
            if port_str.isdigit():
                port_val = int(port_str)
                if 1 <= port_val <= 65535:
                    cur_port = port_val

        if sec_match:
            sec_clean = _clean_proxy_secret(sec_match.group(1).rstrip(".,;:!?"))
            if sec_clean:
                cur_secret = sec_clean

        if cur_server and cur_port and cur_secret:
            found.append((cur_server, cur_port, cur_secret))
            cur_server = None
            cur_port = None
            cur_secret = None

    return found


def extract_proxies(text: str) -> list[dict]:
    """
    استخراج پروکسی‌های MTProto از هر دو حالت:
    1) لینک‌های مستقیم، هایپرلینک‌ها و دکمه‌های شیشه‌ای (https://t.me/proxy و tg://proxy)
    2) متن‌های ساختاریافته (سرور + پورت + سکرت)
    بدون تغییر دادن انکودینگ secret (جلوگیری از خطای Invalid Secret در تلگرام).
    """
    if not text:
        return []

    results = []
    seen_urls = set()

    # ۱. استخراج از لینک‌های مستقیم، هایپرلینک‌ها و دکمه‌های شیشه‌ای
    for match in PROXY_PATTERN.findall(text):
        raw_url = match.rstrip(".,;:!?`")
        details = get_proxy_details(raw_url)
        if not details:
            continue

        server_clean, port, secret_clean = details
        standard_url = f"https://t.me/proxy?server={server_clean}&port={port}&secret={secret_clean}"

        if standard_url not in seen_urls:
            seen_urls.add(standard_url)
            results.append({
                "url": standard_url,
                "host": server_clean,
                "port": port,
                "secret": secret_clean,
            })

    # ۲. استخراج از متن‌های ساختاریافته (سرور / پورت / سکرت)
    for server_clean, port, secret_clean in _extract_structured_proxies(text):
        standard_url = f"https://t.me/proxy?server={server_clean}&port={port}&secret={secret_clean}"
        if standard_url not in seen_urls:
            seen_urls.add(standard_url)
            results.append({
                "url": standard_url,
                "host": server_clean,
                "port": port,
                "secret": secret_clean,
            })

    return results


def _decode_vmess_json(vmess_uri: str) -> Optional[dict]:
    """دیکد ایمن بخش Base64 کانفیگ vmess (پشتیبانی از هر دو فرمت استاندارد و URL-safe)"""
    try:
        b64_part = vmess_uri.split("://", 1)[1].split("#", 1)[0].strip()
        b64_std = b64_part.replace("-", "+").replace("_", "/")
        padding = len(b64_std) % 4
        if padding:
            b64_std += "=" * (4 - padding)

        decoded_bytes = base64.b64decode(b64_std)
        data = json.loads(decoded_bytes.decode("utf-8", errors="ignore"))
        if isinstance(data, dict):
            return data
    except Exception:
        return None
    return None


def _decode_vmess_host_port(vmess_uri: str) -> Optional[tuple[str, int]]:
    """استخراج سرور و پورت از کانفیگ vmess"""
    data = _decode_vmess_json(vmess_uri)
    if not data:
        return None
    try:
        host = str(data.get("add", "")).strip()
        port = int(str(data.get("port", 0)).strip())
        if host and (1 <= port <= 65535):
            return host, port
    except Exception:
        return None
    return None


def _parse_vless_host_port(vless_uri: str) -> Optional[tuple[str, int]]:
    """استخراج ایمن هاست و پورت از vless با حذف بخش #Remark"""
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


def normalize_config_uri(uri: str, protocol: str, remark: str = BRAND_NAME) -> Optional[str]:
    """
    استانداردسازی لینک کانفیگ برای حذف ۱۰۰٪ تکراری‌های با اسم کانال‌های مختلف
    و درج برند ربات (FaraNet) به عنوان نام کانفیگ.
    """
    proto = protocol.lower().strip()
    clean_remark = (remark or BRAND_NAME).strip()

    if proto == "vless":
        try:
            base_uri = uri.split("#", 1)[0].strip().rstrip("&?")
            parsed = urlparse(base_uri)
            if not (parsed.username and parsed.hostname and parsed.port):
                return None
            if not (1 <= int(parsed.port) <= 65535):
                return None
            return f"{base_uri}#{quote(clean_remark, safe='')}"
        except Exception:
            return None

    if proto == "vmess":
        data = _decode_vmess_json(uri)
        if not data:
            return None
        try:
            host = str(data.get("add", "")).strip()
            port = int(str(data.get("port", 0)).strip())
            uuid = str(data.get("id", "")).strip()
            if not (host and uuid and (1 <= port <= 65535)):
                return None
            data["ps"] = clean_remark
            canonical_json = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            encoded = base64.b64encode(canonical_json.encode("utf-8")).decode("ascii")
            return f"vmess://{encoded}"
        except Exception:
            return None

    return None


def get_config_host_port(uri: str, protocol: str) -> Optional[tuple[str, int]]:
    """استخراج host و port از کانفیگ ذخیره شده برای تست سلامت دوره‌ای"""
    proto = protocol.lower().strip()
    if proto == "vless":
        return _parse_vless_host_port(uri)
    if proto == "vmess":
        return _decode_vmess_host_port(uri)
    return None


def get_config_transport_label(uri: str, protocol: str) -> str:
    """
    تشخیص نوع شبکه و امنیت کانفیگ (مثل Reality، WS+TLS، gRPC+TLS)
    برای نمایش حرفه‌ای کنار پروتکل در پیام ربات.
    """
    proto = protocol.lower().strip()
    net = "tcp"
    sec = "none"

    if proto == "vless":
        try:
            parsed = urlparse(uri.split("#", 1)[0])
            params = _lower_query_params(parsed.query)
            net = (params.get("type", ["tcp"])[0] or "tcp").strip().lower()
            sec = (params.get("security", ["none"])[0] or "none").strip().lower()
        except Exception:
            return ""
    elif proto == "vmess":
        data = _decode_vmess_json(uri)
        if not data:
            return ""
        net = str(data.get("net") or "tcp").strip().lower()
        tls_val = str(data.get("tls") or "").strip().lower()
        sec = "tls" if tls_val == "tls" else "none"
    else:
        return ""

    net_map = {
        "ws": "WS",
        "grpc": "gRPC",
        "tcp": "TCP",
        "raw": "TCP",
        "httpupgrade": "HTTPUp",
        "xhttp": "XHTTP",
        "splithttp": "XHTTP",
        "h2": "H2",
        "http": "H2",
        "kcp": "mKCP",
    }
    net_label = net_map.get(net, net.upper())

    if sec == "reality":
        return "Reality" if net in {"tcp", "raw"} else f"{net_label}+Reality"
    if sec == "tls":
        return f"{net_label}+TLS"
    return net_label


def _build_tcp_http_header_settings(req_host: str, path: str) -> dict:
    """ساخت تنظیمات هدر HTTP برای کانفیگ‌های TCP+HTTP"""
    hosts = [h.strip() for h in req_host.split(",") if h.strip()] if req_host else []
    paths = [p.strip() for p in path.split(",") if p.strip()] if path else ["/"]
    request_obj: dict = {"path": paths or ["/"]}
    if hosts:
        request_obj["headers"] = {"Host": hosts}
    return {
        "header": {
            "type": "http",
            "request": request_obj,
        }
    }


def build_xray_outbound(uri: str, protocol: str, tag: str) -> Optional[dict]:
    """
    تبدیل لینک کانفیگ vless یا vmess به ساختار JSON استاندارد و ایمن Outbound برای هسته Xray-core
    با اعتبارسنجی کامل جهت جلوگیری از کرش در اجرای دسته‌ای (Multi-Outbound).
    """
    proto = protocol.lower().strip()

    if proto == "vless":
        try:
            parsed = urlparse(uri.split("#", 1)[0])
            uuid = unquote(parsed.username or "").strip()
            host = (parsed.hostname or "").strip()
            port = parsed.port
            if not (uuid and host and port and (1 <= int(port) <= 65535)):
                return None

            params = _lower_query_params(parsed.query)
            encryption = (params.get("encryption", ["none"])[0] or "none").strip()
            flow = (params.get("flow", [""])[0] or "").strip()
            network = (params.get("type", ["tcp"])[0] or "tcp").strip().lower()
            security = (params.get("security", ["none"])[0] or "none").strip().lower()
            header_type = (params.get("headertype", ["none"])[0] or "none").strip().lower()
            sni = (params.get("sni", [""])[0] or "").strip()
            fp = (params.get("fp", ["chrome"])[0] or "chrome").strip()
            alpn_raw = (params.get("alpn", [""])[0] or "").strip()
            path = unquote(params.get("path", ["/"])[0] or "/")
            req_host = (params.get("host", [""])[0] or "").strip()
            service_name = unquote(params.get("servicename", [""])[0] or "")
            pbk = (params.get("pbk", [""])[0] or "").strip()
            sid = (params.get("sid", [""])[0] or "").strip()
            spx = unquote(params.get("spx", ["/"])[0] or "/")

            if network not in _VALID_XRAY_NETWORKS:
                return None

            if security not in {"none", "tls", "reality"}:
                security = "none"

            user_obj: dict = {"id": uuid, "encryption": encryption}
            # در Xray-core فیلد flow فقط روی tcp/raw همراه با tls یا reality مجاز است
            if flow and network in {"tcp", "raw"} and security in {"tls", "reality"}:
                user_obj["flow"] = flow

            stream_settings: dict = {
                "network": network,
                "security": security,
            }

            if security == "tls":
                tls_cfg: dict = {
                    "serverName": sni or req_host or host,
                    "allowInsecure": True,
                    "fingerprint": fp,
                }
                if alpn_raw:
                    tls_cfg["alpn"] = [a.strip() for a in alpn_raw.split(",") if a.strip()]
                stream_settings["tlsSettings"] = tls_cfg
            elif security == "reality":
                if not pbk:
                    return None
                # اعتبارسنجی shortId (باید رشته هگز حداکثر ۱۶ کاراکتری باشد)
                clean_sid = sid if (len(sid) <= 16 and _HEX_PATTERN.match(sid)) else ""
                stream_settings["realitySettings"] = {
                    "serverName": sni or host,
                    "fingerprint": fp,
                    "publicKey": pbk,
                    "shortId": clean_sid,
                    "spiderX": spx,
                }

            if network in {"tcp", "raw"} and header_type == "http":
                stream_settings["tcpSettings"] = _build_tcp_http_header_settings(req_host, path)
            elif network == "ws":
                ws_cfg: dict = {"path": path}
                if req_host:
                    ws_cfg["headers"] = {"Host": req_host}
                stream_settings["wsSettings"] = ws_cfg
            elif network == "grpc":
                stream_settings["grpcSettings"] = {"serviceName": service_name}
            elif network == "httpupgrade":
                hu_cfg: dict = {"path": path}
                if req_host:
                    hu_cfg["host"] = req_host
                stream_settings["httpupgradeSettings"] = hu_cfg
            elif network in {"xhttp", "splithttp"}:
                stream_settings["network"] = "xhttp"
                xh_cfg: dict = {"path": path}
                if req_host:
                    xh_cfg["host"] = req_host
                stream_settings["xhttpSettings"] = xh_cfg

            return {
                "tag": tag,
                "protocol": "vless",
                "settings": {
                    "vnext": [{
                        "address": host,
                        "port": int(port),
                        "users": [user_obj],
                    }]
                },
                "streamSettings": stream_settings,
            }
        except Exception:
            return None

    if proto == "vmess":
        data = _decode_vmess_json(uri)
        if not data:
            return None
        try:
            host = str(data.get("add", "")).strip()
            port = int(str(data.get("port", 0)).strip())
            uuid = str(data.get("id", "")).strip()
            if not (host and uuid and (1 <= port <= 65535)):
                return None

            aid_raw = str(data.get("aid", 0)).strip()
            alter_id = int(aid_raw) if aid_raw.isdigit() else 0
            scy_raw = str(data.get("scy") or "auto").strip().lower()
            scy = scy_raw if scy_raw in _VALID_VMESS_SCY else "auto"
            network = str(data.get("net") or "tcp").strip().lower()
            if network not in _VALID_XRAY_NETWORKS:
                return None

            header_type = str(data.get("type") or "none").strip().lower()
            tls_val = str(data.get("tls") or "").strip().lower()
            security = "tls" if tls_val == "tls" else "none"
            sni = str(data.get("sni") or "").strip()
            req_host = str(data.get("host") or "").strip()
            path = str(data.get("path") or "/").strip()
            fp = str(data.get("fp") or "chrome").strip()
            alpn_raw = str(data.get("alpn") or "").strip()

            stream_settings = {
                "network": network,
                "security": security,
            }

            if security == "tls":
                tls_cfg = {
                    "serverName": sni or req_host or host,
                    "allowInsecure": True,
                    "fingerprint": fp,
                }
                if alpn_raw:
                    tls_cfg["alpn"] = [a.strip() for a in alpn_raw.split(",") if a.strip()]
                stream_settings["tlsSettings"] = tls_cfg

            if network in {"tcp", "raw"} and header_type == "http":
                stream_settings["tcpSettings"] = _build_tcp_http_header_settings(req_host, path)
            elif network == "ws":
                ws_cfg = {"path": path}
                if req_host:
                    ws_cfg["headers"] = {"Host": req_host}
                stream_settings["wsSettings"] = ws_cfg
            elif network == "grpc":
                stream_settings["grpcSettings"] = {"serviceName": path.lstrip("/")}
            elif network == "httpupgrade":
                hu_cfg = {"path": path}
                if req_host:
                    hu_cfg["host"] = req_host
                stream_settings["httpupgradeSettings"] = hu_cfg

            return {
                "tag": tag,
                "protocol": "vmess",
                "settings": {
                    "vnext": [{
                        "address": host,
                        "port": port,
                        "users": [{
                            "id": uuid,
                            "alterId": alter_id,
                            "security": scy,
                        }],
                    }]
                },
                "streamSettings": stream_settings,
            }
        except Exception:
            return None

    return None


def extract_configs(text: str) -> list[dict]:
    """استخراج، استانداردسازی و برندسازی کانفیگ‌های سالم vless و vmess از متن پیام"""
    if not text:
        return []

    results = []
    seen_uris = set()

    for match in VLESS_PATTERN.findall(text):
        raw_uri = match.rstrip(".,;:!?`")
        norm_uri = normalize_config_uri(raw_uri, "vless", BRAND_NAME)
        if not norm_uri or norm_uri in seen_uris:
            continue
        hp = _parse_vless_host_port(norm_uri)
        if hp:
            seen_uris.add(norm_uri)
            results.append({
                "uri": norm_uri,
                "protocol": "vless",
                "host": hp[0],
                "port": hp[1],
            })

    for match in VMESS_PATTERN.findall(text):
        raw_uri = match.rstrip(".,;:!?`")
        norm_uri = normalize_config_uri(raw_uri, "vmess", BRAND_NAME)
        if not norm_uri or norm_uri in seen_uris:
            continue
        hp = _decode_vmess_host_port(norm_uri)
        if hp:
            seen_uris.add(norm_uri)
            results.append({
                "uri": norm_uri,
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
        if any(kw in line for kw in PROMO_KEYWORDS) and has_tg_ref:
            continue

        line = TG_LINK_PATTERN.sub("", line)
        line = USERNAME_PATTERN.sub("", line)

        line = re.sub(r"(?:🆔|کانال|آیدی)\s*:?\s*$", "", line)
        line = re.sub(r"\s{2,}", " ", line).strip(" -|•🔻🔸🔹👉👇:")

        if line:
            cleaned_lines.append(line)

    result = "\n".join(cleaned_lines).strip()

    if len(result) < 12:
        return None

    return result

    