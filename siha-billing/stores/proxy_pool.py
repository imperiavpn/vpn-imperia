"""Пул прокси-нод: мастер ходит к заблокированным в РФ хостам через ЛЮБУЮ живую ноду,
а не через одну зашитую в `PROXY_URL` (ноя-2026).

Зачем. На нодах стоит 3proxy (HTTP, порт 8888, логин/пароль + whitelist мастера), и
`PROXY_URL` указывал на ОДНУ ноду: она отвалилась (сняли/переустановили/ТСПУ) — и у
мастера молча умирают Telegram (бот + уведомления) и платежи. Теперь нода выбирается
из БД и при сбое подменяется следующей.

Что переиспользуем, а не заводим заново:
- кандидаты — `server_store.get_active_hosts()` (тот же кэш и та же инвалидация, что у
  get_active_servers, но проекция БЕЗ кредов: пулу нужен только host/is_active/is_origin,
  пароль и токен панели он не получает): выключил/удалил ноду в админке → она сама
  выпала из пула;
- креды/порт/схема — из того же `PROXY_URL` (единый источник, как и раньше); меняется
  ТОЛЬКО хост. Отдельных полей прокси в карточке ноды НЕТ (у нод одни креды 3proxy);
- состояние — Redis (`redis_store`), общее для sihaweb/sihabot/воркеров.

Как выбирается нода (ленивo, БЕЗ фоновых пингов — правило ресурсной бюджетности):
1. `sticky` (Redis `proxypool:current`) — пока нода активна и не помечена «плохой»,
   держимся за неё: соединения переиспользуются, прокси не прыгает на каждый запрос;
2. нода ответила сетевой ошибкой → `mark_bad` ставит `proxypool:bad:<host>` на
   `PROXY_POOL_BAD_TTL_SEC` и снимает sticky → следующий вызов берёт другую ноду;
3. все «плохие» / список пуст → хост из `PROXY_URL` (как было до пула) — fail-soft.

Нода проверяется ЖИВЫМ запросом (`probe_host` → `PROXY_POOL_PROBE_URL`, деф.
api.telegram.org: он и так нужен боту и в РФ закрыт) ТОЛЬКО в момент переключения —
3proxy стоит не на каждой ноде, и так мы узнаём, где он реально работает. Постоянных
пингов нет: пока sticky жив, проверок не делаем вовсе.

ORIGIN-ноды исключены: они в РФ, через них те же блокировки, что и у мастера.
`PROXY_POOL_ENABLED=false` (дефолт) → `PROXY_URL` как раньше, пул инертен.
"""
from __future__ import annotations

import logging
import time
from urllib.parse import urlsplit, urlunsplit

from core import config, redis_store

log = logging.getLogger(__name__)

_K_CURRENT = "proxypool:current"          # sticky-хост (общий для процессов)
_K_BAD = "proxypool:bad:"                 # + host → нода временно не используется
_STICKY_TTL = 7 * 24 * 3600               # забытый sticky сам истечёт

# Процесс-локальный кэш решения: Redis+БД не дёргаем на каждый внешний запрос
# (горячий путь — уведомления/платежи). (ts, url|None)
_cached: tuple[float, str | None] = (0.0, None)


# ────────────── чистые функции (тест=бой) ──────────────
def proxy_url_for_host(template: str, host: str) -> str:
    """ЧИСТАЯ: URL прокси для `host` по шаблону `PROXY_URL` (схема, логин:пароль, порт —
    из шаблона, хост — новый). Пустой шаблон/хост → "". IPv6-хост оборачиваем в [].
    'http://u:p@a.b:8888' + 'c.d' → 'http://u:p@c.d:8888'."""
    tpl, host = (template or "").strip(), (host or "").strip()
    if not tpl or not host:
        return ""
    if "://" not in tpl:
        tpl = "http://" + tpl
    try:
        u = urlsplit(tpl)
        port = u.port
    except ValueError:
        return ""
    if ":" in host and not host.startswith("["):      # IPv6 без скобок
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port else host
    userinfo = ""
    if u.username:
        userinfo = u.username + (f":{u.password}" if u.password else "") + "@"
    return urlunsplit((u.scheme or "http", userinfo + netloc, u.path or "", u.query, u.fragment))


def host_of(url: str) -> str:
    """ЧИСТАЯ: хост из URL прокси (без порта/кредов), lowercase. Мусор → ""."""
    s = (url or "").strip()
    if not s:
        return ""
    if "://" not in s:
        s = "http://" + s
    try:
        return (urlsplit(s).hostname or "").lower()
    except ValueError:
        return ""


def mask_proxy_url(url: str) -> str:
    """ЧИСТАЯ: URL прокси без пароля — для логов и диагностики. Пароль в журнал попасть
    не должен (journald читают не только мы). 'http://u:p@h:8888' → 'http://u:***@h:8888'.
    Без кредов — отдаём как есть; мусор → "" (не светим непарсящуюся строку)."""
    s = (url or "").strip()
    if not s:
        return ""
    if "://" not in s:
        s = "http://" + s
    try:
        sp = urlsplit(s)
        host = sp.hostname or ""
    except ValueError:
        return ""
    if not host:
        return ""
    if ":" in host:
        host = f"[{host}]"
    if sp.port:
        host = f"{host}:{sp.port}"
    if sp.username:
        host = f"{sp.username}:***@{host}" if sp.password else f"{sp.username}@{host}"
    return urlunsplit((sp.scheme or "http", host, "", "", ""))


def pool_hosts(servers: list[dict], template: str) -> list[str]:
    """ЧИСТАЯ: хосты-кандидаты в стабильном порядке. Берём ВКЛЮЧЁННЫЕ НЕ-origin ноды
    (origin в РФ — те же блокировки, что у мастера) + хост самого `PROXY_URL` в конец
    (он может быть не заведён карточкой). Дедуп, порядок = как пришли серверы."""
    out: list[str] = []
    for s in servers or []:
        if not s.get("is_active") or s.get("is_origin"):
            continue
        h = (s.get("host") or "").strip().lower()
        if h and h not in out:
            out.append(h)
    tpl_host = host_of(template)
    if tpl_host and tpl_host not in out:
        out.append(tpl_host)
    return out


def choose_host(hosts: list[str], sticky: str, bad: set[str]) -> str:
    """ЧИСТАЯ: какую ноду использовать. Sticky, пока он в списке и не «плохой» (не
    прыгаем зря); иначе — первый не-«плохой»; все плохие → "" (вызывающий возьмёт
    PROXY_URL как есть: лучше пробовать, чем остаться совсем без прокси)."""
    sticky = (sticky or "").strip().lower()
    bad = {b.lower() for b in (bad or set())}
    if sticky and sticky in hosts and sticky not in bad:
        return sticky
    for h in hosts:
        if h not in bad:
            return h
    return ""


def probe_order(hosts: list[str], sticky: str, bad: set[str]) -> list[str]:
    """ЧИСТАЯ: порядок проверки кандидатов — sticky первым (если годен), затем
    остальные не-«плохие» по порядку. «Плохие» в конец НЕ добавляем (их TTL истечёт)."""
    sticky = (sticky or "").strip().lower()
    bad = {b.lower() for b in (bad or set())}
    out = [sticky] if (sticky and sticky in hosts and sticky not in bad) else []
    out += [h for h in hosts if h not in bad and h != sticky]
    return out


def is_proxy_failure(exc: BaseException) -> bool:
    """ЧИСТАЯ: похоже ли на отказ САМОГО прокси (а не целевого сайта) — тогда ноду
    стоит пометить плохой. Ошибка прокси / не соединились / оборвалось. Таймаут ЧТЕНИЯ
    не считаем: отвечать медленно может и целевой сайт."""
    import httpx
    if isinstance(exc, httpx.ProxyError):
        return True
    if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
        return True
    text = f"{exc!r}".lower()
    return "proxy" in text or "502 bad gateway" in text


# ────────────── боевой путь ──────────────
def _ttl() -> int:
    try:
        return max(60, int(config.PROXY_POOL_BAD_TTL_SEC or 600))
    except (TypeError, ValueError):
        return 600


def _probe_max() -> int:
    """Сколько кандидатов проверяем за одно переключение (чтобы не висеть на 20 нодах)."""
    try:
        return max(1, int(getattr(config, "PROXY_POOL_PROBE_MAX", 4) or 4))
    except (TypeError, ValueError):
        return 4


def _refresh() -> float:
    try:
        return max(5.0, float(config.PROXY_POOL_REFRESH_SEC or 60))
    except (TypeError, ValueError):
        return 60.0


def reset_cache() -> None:
    """Сбросить процесс-локальный кэш решения (тесты / смена настроек)."""
    global _cached
    _cached = (0.0, None)


def _probe_url() -> str:
    return (getattr(config, "PROXY_POOL_PROBE_URL", "") or "https://api.telegram.org").strip()


def _probe_timeout() -> float:
    try:
        return max(2.0, float(getattr(config, "PROXY_POOL_PROBE_TIMEOUT_SEC", 6) or 6))
    except (TypeError, ValueError):
        return 6.0


async def probe_host(proxy_url: str) -> tuple[bool, str]:
    """Живой ли 3proxy на этой ноде: запрос к `PROXY_POOL_PROBE_URL` ЧЕРЕЗ неё.
    Любой HTTP-ответ = прокси работает (нас интересует сам факт проксирования, а не код).
    (False, причина) — нет 3proxy / чужие креды (407) / нода мертва."""
    import httpx
    try:
        async with httpx.AsyncClient(proxy=proxy_url, timeout=_probe_timeout()) as cl:
            r = await cl.get(_probe_url())
        if r.status_code in (407, 403):
            return False, f"прокси отклонил авторизацию (HTTP {r.status_code})"
        return True, ""
    except Exception as e:                              # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"[:200]


async def current_proxy(*, force: bool = False) -> str | None:
    """URL прокси для внешних запросов: нода из пула (sticky) или `PROXY_URL` как был.
    None → прокси не настроен. Решение кэшируется на `PROXY_POOL_REFRESH_SEC`, чтобы не
    ходить в Redis/БД на каждый внешний вызов. Любая ошибка → фолбэк на `PROXY_URL`."""
    global _cached
    template = (getattr(config, "PROXY_URL", "") or "").strip()
    if not template:
        return None
    if not getattr(config, "PROXY_POOL_ENABLED", False):
        return template
    ts, url = _cached
    now = time.monotonic()
    if not force and url and (now - ts) < _refresh():
        return url
    try:
        from stores import server_store
        # get_active_hosts, а НЕ get_active_servers: пулу нужны только host/флаги, и
        # тянуть сюда пароль/токен панели каждой ноды незачем (аудит дек-2026).
        servers = await server_store.get_active_hosts()
        hosts = pool_hosts(servers, template)
        r = await redis_store.get_redis()
        sticky = (await r.get(_K_CURRENT)) or ""
        bad = set()
        for h in hosts:
            if await r.get(_K_BAD + h):
                bad.add(h)
        # sticky жив → без проверок (горячий путь: ни одного лишнего запроса)
        host = choose_host(hosts, sticky, bad)
        if host and host == (sticky or "").lower():
            chosen = proxy_url_for_host(template, host) or template
            _cached = (now, chosen)
            return chosen
        # переключаемся → ПРОВЕРЯЕМ кандидатов живым запросом (3proxy есть не на всех)
        tried = 0
        for cand in probe_order(hosts, sticky, bad):
            if tried >= _probe_max():
                break
            tried += 1
            url = proxy_url_for_host(template, cand)
            if not url:
                continue
            ok, why = await probe_host(url)
            if ok:
                await r.set(_K_CURRENT, cand, ex=_STICKY_TTL)
                log.info("proxy_pool: прокси-нода → %s (проверена; кандидатов %d, плохих %d)",
                         cand, len(hosts), len(bad))
                _cached = (now, url)
                return url
            await r.set(_K_BAD + cand, why or "1", ex=_ttl())
            log.warning("proxy_pool: нода %s не годится как прокси (%s)", cand, why)
        log.warning("proxy_pool: живых прокси-нод не нашёл (проверено %d) — беру PROXY_URL", tried)
        _cached = (now, template)
        return template
    except Exception as e:                              # noqa: BLE001 — пул не должен ломать запрос
        log.warning("proxy_pool: не смог выбрать ноду (%r) — беру PROXY_URL", e)
        _cached = (now, template)
        return template


async def mark_bad(proxy_url: str, reason: str = "") -> bool:
    """Пометить прокси-ноду нерабочей: `PROXY_POOL_BAD_TTL_SEC` её не выбираем, sticky
    снимается → следующий `current_proxy` возьмёт другую. True, если пометили."""
    if not getattr(config, "PROXY_POOL_ENABLED", False):
        return False
    host = host_of(proxy_url)
    if not host:
        return False
    reset_cache()
    try:
        r = await redis_store.get_redis()
        await r.set(_K_BAD + host, reason[:200] or "1", ex=_ttl())
        if ((await r.get(_K_CURRENT)) or "").lower() == host:
            await r.delete(_K_CURRENT)
        log.warning("proxy_pool: нода %s помечена нерабочей на %dс (%s)", host, _ttl(), reason)
        return True
    except Exception as e:                              # noqa: BLE001
        log.warning("proxy_pool: не смог пометить %s (%r)", host, e)
        return False
