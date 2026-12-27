"""Sprint 5.A: security headers для sihaweb / sihaadmin.

Применяется через FastAPI middleware. На HTML-ответы добавляет CSP
и Permissions-Policy (запрещаем неиспользуемые browser-фичи); на все
ответы — базовые анти-XSS/clickjacking/MIME-sniff заголовки.

HSTS обычно ставит nginx; здесь дублируем — если nginx уже шлёт, второй
header browser проигнорирует (берёт первое значение).

CSP: разрешены 'unsafe-inline' для script/style — в HTML кабинета и
админки много inline JS/CSS, которые потребуют рефакторинга на nonces
для жёсткого CSP. Это не блокирует базовую защиту: clickjacking
(frame-ancestors), MIME confusion (X-Content-Type-Options), data
leaks (Referrer-Policy) — закрыты прямо сейчас.
"""

import logging
from urllib.parse import urlsplit

from core import config

log = logging.getLogger("security_headers")


# CSP для HTML-страниц. Разрешены CDN'ы которые мы реально используем
# (tailwind, font-awesome). 'unsafe-inline' нужен для inline <script>/<style>
# в шаблонах — будущий апгрейд: nonce-based.
_CSP_HTML = "; ".join([
    "default-src 'self'",
    # Turnstile = challenges.cloudflare.com (api.js + iframe widget + XHR
    # к siteverify-эндпоинту). Без этих директив CSP блокирует капчу
    # целиком, и юзер не может войти/зарегистрироваться.
    # accounts.google.com — Google Identity Services (gsi/client + кнопка входа).
    "script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com "
    "https://cdnjs.cloudflare.com https://cdn.jsdelivr.net "
    "https://challenges.cloudflare.com https://accounts.google.com",
    "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com "
    "https://fonts.googleapis.com https://accounts.google.com",
    "font-src 'self' https://cdnjs.cloudflare.com https://fonts.gstatic.com data:",
    # blob: — для локального предпросмотра вложений в веб-чате поддержки
    # (URL.createObjectURL выбранного/вставленного файла до загрузки на сервер).
    # Это ТОЛЬКО собственные blob страницы, внешнего риска нет.
    "img-src 'self' data: https: blob:",
    # media-src — видео-предпросмотр того же вложения (blob) + проксированное
    # видео с нашего домена; без директивы падало бы в default-src 'self'.
    "media-src 'self' blob:",
    # cdn.jsdelivr.net — Chart.js source-map (DevTools подтягивает .map через
    # fetch; сам .umd.min.js покрыт script-src). Без cdn.jsdelivr.net в
    # connect-src в консоли админки CSP-warning при открытом DevTools.
    # accounts.google.com — GSI XHR при входе через Google.
    "connect-src 'self' https://challenges.cloudflare.com https://cdn.jsdelivr.net "
    "https://accounts.google.com",
    # + CABINET_BASE_URL: админка открывает ЛК юзера в iframe (имперсонизация) —
    # без этого frame-src админки блокировал бы кросс-доменный iframe на ЛК.
    f"frame-src https://challenges.cloudflare.com https://accounts.google.com {config.CABINET_BASE_URL}",
    # frame-ancestors: 'self' + Telegram — чтобы меню-кнопка бота «🌐 Сайт»
    # (Telegram Web App) открывала кабинет во встроенном webview Telegram
    # Desktop (иначе ERR_BLOCKED_BY_RESPONSE). Защита от clickjacking чужими
    # сайтами сохраняется — фреймить может ТОЛЬКО self и Telegram-origin
    # (config.TG_WEBAPP_FRAME_ANCESTORS).
    # + ADMIN_IMPERSONATE_FRAME_ORIGIN (пусто по умолчанию): админка открывает ЛК
    # юзера в iframe (имперсонизация) — её origin должен быть разрешён фреймить ЛК.
    f"frame-ancestors 'self' {config.TG_WEBAPP_FRAME_ANCESTORS} {config.ADMIN_IMPERSONATE_FRAME_ORIGIN}".rstrip(),
    "form-action 'self'",
    "base-uri 'self'",
])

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
    # X-Frame-Options НЕ ставим: он умеет только DENY/SAMEORIGIN (нет
    # allowlist), а нам нужно разрешить фрейминг Telegram-webview для меню-
    # кнопки «Сайт». Анти-clickjacking теперь целиком на CSP `frame-ancestors`
    # ('self' + Telegram, см. _CSP_HTML) — современные браузеры (и Chromium-
    # webview Telegram) уважают его и игнорируют X-Frame-Options при наличии CSP.
    h.setdefault("Referrer-Policy", "same-origin")
    h.setdefault("Strict-Transport-Security",
                 "max-age=31536000; includeSubDomains")
    # CSP/Permissions — только для HTML-ответов. /sub отдаёт text/plain,
    # /api/* отдаёт application/json — для них CSP ничего полезного не
    # добавит и может ломать что-то.
    ct = (h.get("content-type") or "").lower()
    if ct.startswith("text/html"):
        h.setdefault("Content-Security-Policy", _CSP_HTML)
        h.setdefault("Permissions-Policy", _PERMISSIONS)
    return response
