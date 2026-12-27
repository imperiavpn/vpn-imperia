"""Sprint 1.A.8: singleton httpx.AsyncClient для xray-операций.

Прежде каждый xray-вызов открывал новый AsyncClient (async with ...):
  • TCP handshake на каждый запрос (~50-100ms)
  • TLS handshake (~100-200ms если без сессии)
  • Нет переиспользования connection pool

С singleton:
  • Один AsyncClient на жизнь процесса
  • Keep-alive connections, переиспользуемые между запросами
  • Реальный выигрыш: ~150-300ms → ~10-30ms на типичный запрос
  • На update_device_key (~7 запросов к нескольким панелям) экономия
    1-2 секунды в типичном случае.

Lifecycle:
  • Создаётся лениво при первом get()
  • Никогда явно не закрывается — процесс умирает, OS освобождает.
  • Workers/uvicorn-multi-worker: каждый процесс имеет свой client.

Connection pool:
  • max_connections=100, max_keepalive=20.
  • Достаточно для 3-5 серверов × ~10 одновременных запросов.
  • keepalive_expiry поднят до XRAY_KEEPALIVE_EXPIRY_SEC (деф. 30с) вместо
    httpx-дефолта 5с: idle-соединение к дальней панели иначе умирало за 5с и
    каждый /sub платил свежий TCP+TLS handshake (→ ConnectTimeout на RU→US/FI).

verify=False остался как был — все xray-панели у нас на self-signed.
Если когда-нибудь поднимем нормальные TLS (Sprint 1.B + Let's Encrypt
на каждой панели) — поменяем здесь.
"""

import logging

import httpx

from core import config


log = logging.getLogger("http_client")

_xray_client: httpx.AsyncClient | None = None


async def get_xray_client() -> httpx.AsyncClient:
    """Singleton AsyncClient для xray-панелей. Lazy-init.

    Внимание: НЕ оборачивай вызов в `async with`! Client живёт всю
    жизнь процесса; async with закроет connection pool, и следующее
    обращение упадёт с «client is closed».

    Использовать так:
        client = await get_xray_client()
        resp = await client.get(url, **auth_kwargs)
    """
    global _xray_client
    if _xray_client is None or _xray_client.is_closed:
        # keepalive_expiry: httpx-дефолт 5с (idle-соединение к панели живёт 5с).
        # /sub одного устройства приходит раз в минуты → при дефолте каждый запрос
        # заново делает TCP+TLS к дальней ноде (на лоссовом RU→US/FI пути → ConnectTimeout).
        # Поднимаем (config, деф. 30с) — переживает паузу внутри одного веера и
        # провижн-пачки, не превышает nginx keepalive_timeout ноды. См. config.py.
        _ka = float(getattr(config, "XRAY_KEEPALIVE_EXPIRY_SEC", 30) or 30)
        _xray_client = httpx.AsyncClient(
            verify=False,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20,
                                keepalive_expiry=_ka),
            # Per-request timeout всегда override'ится в xray_api через
            # timeout=HTTP_TIMEOUT, но дефолт ставим разумный на случай
            # если кто-то забудет.
            timeout=10.0,
        )
        log.info("xray HTTP client initialised (singleton)")
    return _xray_client


async def close_xray_client() -> None:
    """Закрыть singleton (для тестов / graceful shutdown). В проде не
    обязательно — процесс просто умирает и OS освобождает соединения."""
    global _xray_client
    if _xray_client is not None and not _xray_client.is_closed:
        await _xray_client.aclose()
        log.info("xray HTTP client closed")
    _xray_client = None


# ──────────── External HTTPS client ────────────
# Один singleton для всех внешних API'шек с валидным TLS:
# Telegram (broadcast), Resend/Unisender (mail), hCaptcha (captcha),
# Platega (payments). verify=True (это публичные сервисы с настоящими
# сертификатами). Per-request timeout через timeout= параметр.
_external_client: httpx.AsyncClient | None = None
_external_proxy: str = ""                      # с каким прокси создан _external_client
_proxy_clients: dict[str, httpx.AsyncClient] = {}   # «всё через прокси», по URL прокси


async def resolve_proxy() -> str:
    """Прокси для внешних запросов: живая нода из пула (`stores.proxy_pool`) либо
    `PROXY_URL` как раньше. Пула нет/выключен/ошибка → `PROXY_URL`. Lazy-импорт —
    core не должен зависеть от stores на уровне модуля."""
    try:
        from stores import proxy_pool
        return (await proxy_pool.current_proxy()) or ""
    except Exception as e:                      # noqa: BLE001 — прокси не должен ронять запрос
        log.warning("resolve_proxy: %r — беру PROXY_URL", e)
        return (getattr(config, "PROXY_URL", "") or "")


async def get_via_proxy_client(proxy: str) -> httpx.AsyncClient:
    """Клиент, у которого ВЕСЬ трафик идёт через `proxy` (а не только РФ-блокнутые
    хосты, как у `get_external_client`). Нужен, когда целевой API сам стал недоступен
    из РФ (Platega за DDoS-Guard, ноя-2026). Singleton на каждый URL прокси — чтобы
    ретраи переиспользовали соединение, а не платили TLS-handshake каждый раз."""
    cl = _proxy_clients.get(proxy)
    if cl is None or cl.is_closed:
        cl = httpx.AsyncClient(
            proxy=proxy, timeout=20.0,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=5),
        )
        _proxy_clients[proxy] = cl
        log.info("external HTTP client via proxy %s", proxy.split('@')[-1])
    return cl


async def close_via_proxy_clients() -> None:
    """Закрыть все «через прокси» клиенты (смена ноды / shutdown / тесты)."""
    for cl in list(_proxy_clients.values()):
        if not cl.is_closed:
            try:
                await cl.aclose()
            except Exception:                   # noqa: BLE001
                pass
    _proxy_clients.clear()


def _external_proxied_hosts(proxy: str, telegram: bool) -> list[str]:
    """Список заблокированных в РФ хостов, которые надо гнать через PROXY_URL.
    Чистая функция (тест `tests/test_external_proxied_hosts.py`): без прокси —
    пусто (все external ходят напрямую); с прокси — cloudflare-челлендж и,
    при `telegram`, api.telegram.org (иначе notify_user → _send_telegram
    падает в ConnectTimeout и молча уходит в email-fallback)."""
    if not proxy:
        return []
    hosts = ["challenges.cloudflare.com"]
    if telegram:
        hosts.append("api.telegram.org")
    return hosts


async def get_external_client() -> httpx.AsyncClient:
    """Singleton AsyncClient для внешних HTTPS-сервисов. Дефолтный
    timeout 20s, override через timeout= параметр в .get/.post.

    Прокси (config.PROXY_URL, тот же что у бота) применяется ТОЛЬКО к
    заблокированным в РФ хостам: challenges.cloudflare.com и api.telegram.org
    (последний — при PROXY_TELEGRAM_API=True, дефолт; иначе уведомления
    падали в ConnectTimeout и молча уходили в email-fallback).
    Остальные external (Platega, Resend, Unisender, и т.д.) ходят
    напрямую — поведение не меняется."""
    global _external_client, _external_proxy
    proxy = await resolve_proxy()
    # Прокси-нода сменилась (пул переключился на живую) → пересобираем клиент:
    # mounts зашиты в transport при создании, на лету их не поменять.
    if (_external_client is not None and not _external_client.is_closed
            and proxy != _external_proxy):
        log.info("external HTTP client: смена прокси-ноды → пересоздаю клиент")
        await close_external_client()
    if _external_client is None or _external_client.is_closed:
        limits = httpx.Limits(max_connections=50, max_keepalive_connections=10)
        mounts: dict = {}
        proxied_hosts = _external_proxied_hosts(
            proxy, getattr(config, "PROXY_TELEGRAM_API", True))
        if proxied_hosts:
            transport = httpx.AsyncHTTPTransport(proxy=proxy, limits=limits)
            for host in proxied_hosts:
                mounts[f"all://{host}"] = transport
            log.info("external HTTP client: proxy %s for %s",
                     proxy.split('@')[-1] if '@' in proxy else proxy,
                     ", ".join(proxied_hosts))
        _external_client = httpx.AsyncClient(
            limits=limits, timeout=20.0,
            mounts=mounts or None,
        )
        _external_proxy = proxy
        log.info("external HTTP client initialised (singleton)")
    return _external_client


async def close_external_client() -> None:
    global _external_client, _external_proxy
    _external_proxy = ""
    if _external_client is not None and not _external_client.is_closed:
        await _external_client.aclose()
        log.info("external HTTP client closed")
    _external_client = None
