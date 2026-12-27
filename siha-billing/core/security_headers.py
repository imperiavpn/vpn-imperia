"""Headers for the offline VPN Imperia browser preview."""

import logging
from urllib.parse import urlsplit


log = logging.getLogger("security_headers")


# Local preview has no remote scripts, fonts, frames or analytics.
_CSP_HTML = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
    "media-src 'self' blob:; form-action 'self'; frame-ancestors 'self'; base-uri 'self'"
)

# Запрещаем неиспользуемые browser-фичи (геолокация, камера, мик, и т.п.).
# Если что-то понадобится — добавить в whitelist.
_PERMISSIONS = ", ".join([
    "geolocation=()",
    "microphone=()",
    "camera=()",
    "payment=()",
    "usb=()",
    "magnetometer=()",
    "gyroscope=()",
    "accelerometer=()",
    "fullscreen=(self)",
])


def normalize_origin(value: str) -> str:
    """ЧИСТАЯ: origin для сравнения с CSP-источником. 'https://WWW.Site.com:443/x' →
    'https://www.site.com'; без схемы → https (как host-source CSP на https-странице);
    мусор/не http(s) → ''. Хост с '*.' (wildcard CSP) сохраняется как есть."""
    s = (value or "").strip()
    if not s:
        return ""
    if "://" not in s:
        s = "https://" + s
    try:
        u = urlsplit(s)
        port = u.port
    except ValueError:
        return ""
    host = (u.hostname or "").lower()
    if u.scheme not in ("http", "https") or not host:
        return ""
    default = 443 if u.scheme == "https" else 80
    return f"{u.scheme}://{host}" + (f":{port}" if port and port != default else "")


def origin_can_frame_cabinet(origin: str, *, cabinet_base_url: str,
                             admin_frame_origin: str) -> bool:
    """ЧИСТАЯ (тест=бой): пустит ли CSP ЛК (`frame-ancestors 'self' … ADMIN_IMPERSONATE_
    FRAME_ORIGIN`) iframe со страницы `origin`. 'self' = origin ЛК (CABINET_BASE_URL);
    ADMIN_IMPERSONATE_FRAME_ORIGIN — список через пробел, поддержан wildcard `https://*.x`.
    Админка зовёт это ДО создания iframe: если ЛК не пустит, iframe не создаём (иначе он
    впустую сожжёт одноразовый токен), а показываем, что вписать в .env."""
    o = normalize_origin(origin)
    if not o:
        return False
    if o == normalize_origin(cabinet_base_url):
        return True
    o_scheme, o_host = o.split("://", 1)
    for raw in (admin_frame_origin or "").split():
        a = normalize_origin(raw)
        if not a:
            continue
        if a == o:
            return True
        a_scheme, a_host = a.split("://", 1)
        if a_host.startswith("*.") and a_scheme == o_scheme and o_host.endswith(a_host[1:]):
            return True
    return False


async def security_headers_middleware(request, call_next):
    """Применяется как @app.middleware('http'). Добавляет headers ПОСЛЕ
    обработчика — не ломая логику обработчиков."""
    response = await call_next(request)
    h = response.headers
    # Базовые headers для всех ответов:
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "same-origin")
    h.setdefault("Strict-Transport-Security",
                 "max-age=31536000; includeSubDomains")
    # CSP/Permissions — только для HTML-ответов. /sub отдаёт text/plain,
    # /api/* отдаёт application/json — для них CSP ничего полезного не
    # добавит и может ломать что-то.
    ct = (h.get("content-type") or "").lower()
    if ct.startswith("text/html"):
        h["Content-Security-Policy"] = _CSP_HTML
        h.setdefault("Permissions-Policy", _PERMISSIONS)
    return response
