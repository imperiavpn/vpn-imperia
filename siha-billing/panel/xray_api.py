"""Работа с 3x-ui панелями.

Поддерживает два API-режима:
  • v3.2+  — клиенты как самостоятельная сущность под /panel/api/clients/*,
             один клиент на устройство, привязан к нескольким inbound'ам.
  • legacy — старые панели до 3.2, клиент на каждый inbound отдельно,
             email с суффиксом _iN, эндпоинты /panel/api/inbounds/{addClient,…}.

Режим определяется автоматически при первом обращении к каждому серверу
(проба `GET /panel/api/clients/list`) и кешируется на жизнь процесса.

Хост для vless-ссылки резолвится в порядке: override → externalProxy → server.host.
BYPASS-логика (старая, на bypass_ips) убрана — её заменяет per-inbound override.
"""

import asyncio
import contextvars
from contextlib import contextmanager
import json
import logging
import os
import secrets
import string
import time
import urllib.parse
import uuid as _uuid
import warnings

import httpx

from core import crypto

from core import http_client

from core.error_log import log_error
from stores.inbound_overrides_store import get_map as get_overrides_map
from stores.server_store import get_active_servers, server_load_map_cached

warnings.filterwarnings("ignore", message="Unverified HTTPS request")
log = logging.getLogger(__name__)


# Only the assignment worker sets this context. Regular /sub and admin calls
# retain their existing budgets, return types and retry policy.
_assignment = contextvars.ContextVar("assignment_panels", default=None)


@contextmanager
def assignment_panels(slots, failures, locks=None):
    token = _assignment.set((slots, failures, locks if locks is not None else {}))
    try:
        yield
    finally:
        _assignment.reset(token)


def assignment_failure(server, phase, cause):
    ctx = _assignment.get()
    if ctx is not None:
        ctx[1].append({"server_id":server["id"], "step":phase, "cause":cause})
        log.warning("assignment panel=%s step=%s cause=%s", server["id"], phase, cause)


async def assignment_gather(servers, work, phase, fallback, *, timeout=15):
    slots, _, locks = _assignment.get()

    async def one(server):
        # Wait for the individual panel before claiming a global slot. Concurrent
        # devices must not race each other on a read-modify-write of the same inbound.
        lock = locks.setdefault(server["id"], asyncio.Lock())
        async with lock, slots, asyncio.timeout(timeout):
            return await work(server)

    results = await asyncio.gather(*(one(s) for s in servers), return_exceptions=True)
    for i, value in enumerate(results):
        if isinstance(value, BaseException):
            assignment_failure(servers[i], phase, type(value).__name__)
            results[i] = fallback(servers[i])
    return results


def _lldiag_on() -> bool:
    """ВРЕМЕННЫЙ диагностический флаг lifeline/bridge-провижна. ВКЛ по умолчанию
    (срабатывает ТОЛЬКО на ручной make-lifeline/make-exit — не hot-path, не на юзера).
    ВЫКЛ одной командой (hot, без рестарта): `touch .lifeline_diag_off` в рабочей
    директории сервиса (`/opt/vpn_billing/backend/siha-billing`) или env `LIFELINE_DIAG=0`.
    Убрать совсем — реверт диаг-коммита."""
    if str(os.environ.get("LIFELINE_DIAG", "")).strip().lower() in ("0", "false", "no", "off"):
        return False
    try:
        return not os.path.exists(".lifeline_diag_off")
    except Exception:
        return True

# Sprint 4.A: уменьшили с 10s → 5s → 3s. На каждое /sub-добавление мы
# делаем ~5 запросов на сервер (auth + detect_mode + detect_version +
# inbounds + add). При сломанной панели юзер ждал 50s → 25s → теперь
# пер-серверный ПОТОЛОК на всю сборку — SUB_SERVER_FETCH_BUDGET_SEC
# (hot, _gather_server_links_capped), а пер-ЗАПРОСНЫЙ таймаут — ниже.
# ⚠️ Раньше был единый 3.0 (connect И read): до ДАЛЬНИХ/нагруженных нод
# (US/NL/FI из Москвы) 3с на connect+TLS или на листинг инбаундов нагруженной
# панели не хватало → ConnectTimeout/ReadTimeout → «Ошибка при получении
# ссылок» + нода выпадала из выдачи (боевой кейс, лог ошибок окт-2026).
# Теперь РАЗДЕЛЯЕМ: connect короткий (мёртвую ноду отсекаем быстро), read
# щедрый (здоровая панель <1с, но нагруженная/дальняя успевает ответить).
# Общую /sub-латентность всё равно капит пер-серверный бюджет (параллельно).
#
# Значения — из hot-config (XRAY_PANEL_CONNECT/READ_TIMEOUT_SEC; больше НЕ хардкод).
# HTTP_TIMEOUT остаётся как БЕЗОПАСНЫЙ ФОЛБЭК (и дефолт), если конфиг недоступен.
HTTP_TIMEOUT = httpx.Timeout(connect=4.0, read=6.0, write=6.0, pool=4.0)


def _pos_float(value, default: float) -> float:
    """Положительный float или `default` (мусор/≤0/ошибка → default). Чистая, тест=бой."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if v > 0 else default


def build_panel_timeout(connect: float, read: float) -> httpx.Timeout:
    """httpx.Timeout для панель-вызова из connect/read (write=read, pool=connect —
    паритет с прежним HTTP_TIMEOUT). Чистая (без IO/конфига), тест=бой."""
    return httpx.Timeout(connect=connect, read=read, write=read, pool=connect)


def _default_panel_timeout() -> httpx.Timeout:
    """Общий таймаут панель-вызова из hot-config; фолбэк = HTTP_TIMEOUT (деф. 4/6)."""
    from core import config as _cfg
    c = _pos_float(getattr(_cfg, "XRAY_PANEL_CONNECT_TIMEOUT_SEC", None), HTTP_TIMEOUT.connect)
    r = _pos_float(getattr(_cfg, "XRAY_PANEL_READ_TIMEOUT_SEC", None), HTTP_TIMEOUT.read)
    return build_panel_timeout(c, r)


def _sub_links_timeout() -> httpx.Timeout:
    """Таймаут для СБОРКИ /sub: КОРОТКИЙ connect (SUB_LINKS_CONNECT_TIMEOUT_SEC, деф. 2),
    READ как общий (живая-но-медленная нода дочитывается). ≤0 → общий connect (без среза)."""
    from core import config as _cfg
    base = _default_panel_timeout()
    sub_c = _pos_float(getattr(_cfg, "SUB_LINKS_CONNECT_TIMEOUT_SEC", 2.0), base.connect)
    connect = min(sub_c, base.connect)   # /sub connect НЕ длиннее общего
    return build_panel_timeout(connect, base.read)


# Пер-вызов override таймаута панели (contextvars — без протаскивания через 6 сигнатур):
# сборка /sub ставит сюда короткий connect на время веера по нодам, остальные пути
# (провижн/админ) не трогают → берут общий `_default_panel_timeout()`.
_PANEL_TIMEOUT_OVERRIDE: contextvars.ContextVar[httpx.Timeout | None] = (
    contextvars.ContextVar("xray_panel_timeout_override", default=None))


def _panel_timeout() -> httpx.Timeout:
    """Таймаут текущего панель-вызова: override из contextvar (короткий connect /sub) либо
    общий дефолт. Все `client.get/post(..., timeout=…)` в модуле ходят через него."""
    return _PANEL_TIMEOUT_OVERRIDE.get() or _default_panel_timeout()


def _is_transient_panel_error(exc: BaseException) -> bool:
    """True — ТРАНЗИЕНТНЫЙ сетевой сбой панели ноды (таймаут/обрыв/отказ connect):
    ожидаемо для дальних/нагруженных нод и САМО-лечится (fail-soft: нода выпадает из
    ЭТОЙ выдачи, вернётся на следующем рефреше; /sub отдаёт кэш). Такое пишем в журнал
    как WARNING, а не ERROR, чтобы «Ошибки» не засорялись benign-таймаутами. httpx.
    TransportError — база для ConnectTimeout/ReadTimeout/ConnectError/PoolTimeout/
    NetworkError. Чистая (тест=бой)."""
    return isinstance(exc, httpx.TransportError | ConnectionError | TimeoutError)


PRIVATE_MARK = "| PRIVATE"
PREMIUM_MARKS = ("| VIP", "| PRO")

# ────────── REST API ──────────
# П.11: убрали POST /login. Все панели через Bearer API-token из
# server.api_token. Session-cookie логика была источником 302→404: cookies
# терялись между parallel-запросами, часть операций летела без авторизации.
# API-token в 3x-ui выпускается в Settings → Security → API Token и живёт
# до ручного revoke, идеально для server-to-server automation.
URL_INBOUNDS_LIST = "/panel/api/inbounds/list"
# Создание инбаунда через API 3x-ui (эпик шаблонов): payload — полный инбаунд,
# settings/streamSettings/sniffing СТРОКАМИ (conn_templates.build_inbound_add_payload).
URL_INBOUND_ADD = "/panel/api/inbounds/add"
# П.10 v3: bulk-endpoint 3x-ui для трафика. Отдаёт [{id, email, inboundIds,
# traffic:{id, inboundId, up, down}}, ...] — панель УЖЕ консолидирует
# трафик клиента даже если он висит на нескольких inbound'ах (один
# объект traffic per client). Никакого double-count на стороне панели нет.
URL_CLIENTS_LIST = "/panel/api/clients/list"
# П.11: bulk-выключение/включение клиентов панели для авто-приостановки при
# нулевом балансе. Один POST на N email'ов — намного дешевле чем per-client
# update (на 40k клиентов = один запрос вместо 40k). Клиент остаётся в БД
# панели с прежними UUID/subId/password/auth — enable=false, только не даёт
# трафик. Re-enable — конфиг-флаг, не re-provision (юзеру не нужно скачивать
# новый конфиг после пополнения).
URL_CLIENTS_BULK_DISABLE = "/panel/api/clients/bulkDisable"
URL_CLIENTS_BULK_ENABLE  = "/panel/api/clients/bulkEnable"
# П.12: /panel/api/clients/onlines — активные email'ы прямо сейчас (те, кому
# xray-core сейчас маршрутит трафик). Панель считает клиента online по
# наличию сессии. Используется anti-share кроном для поиска клиентов
# одновременно на ≥2 серверах.
URL_CLIENTS_ONLINES = "/panel/api/clients/onlines"
# Новее (панель ≥ осени 2026): карта email → last-seen unix (мс). То самое
# панельное «Был(а) в сети». Используется часовым traffic_collector'ом для
# devices.last_online_at (антиложные «устройство давно не подключалось»).
URL_CLIENTS_LAST_ONLINE = "/panel/api/clients/lastOnline"

# v3.2+: клиенты — самостоятельная сущность
URL_CLIENT_ADD = "/panel/api/clients/add"
URL_CLIENT_GET = "/panel/api/clients/get/{email}"
URL_CLIENT_UPDATE = "/panel/api/clients/update/{email}"
URL_CLIENT_DELETE = "/panel/api/clients/del/{email}"
URL_CLIENT_ATTACH = "/panel/api/clients/{email}/attach"
URL_CLIENT_DETACH = "/panel/api/clients/{email}/detach"
URL_CLIENT_LINKS = "/panel/api/clients/links/{email}"  # ← встроенная подписка панели

# legacy: per-inbound клиенты
URL_LEGACY_ADD = "/panel/api/inbounds/addClient"
URL_LEGACY_UPDATE = "/panel/api/inbounds/updateClient/{uuid}"
URL_LEGACY_DELETE = "/panel/api/inbounds/{inbound_id}/delClient/{uuid}"

MODE_V32 = "v3.2"
MODE_LEGACY = "legacy"

# server_id → mode. Лениво заполняется при первом обращении.
_MODE_CACHE: dict[int, str] = {}

# server_id → (major, minor, patch) | None. Лениво заполняется при первом
# обращении. Используется для разводки логики между v3.2.0-3.2.4 (текущая)
# и v3.2.5+ (новые требования: уникальный subId, per-inbound flow для shared
# clients, hysteria залочен на QUIC+TLS, и т.п.).
_PANEL_VERSION_CACHE: dict[int, tuple[int, int, int] | None] = {}

# server_id → auth_kwargs, кеш чтобы не логиниться заново на каждый
# HTTP-запрос. Обнуляется при 401/403 или когда response выглядит как
# HTML-редирект на /login (см. _looks_like_login_page). Ключ — id сервера
# из БД; для api_token-серверов запись живёт до перезапуска процесса.
_AUTH_CACHE: dict[int, dict] = {}

# Граница версионной разводки. Меньше — старая логика, >= — новая.
V325 = (3, 2, 5)


# ────────────── Утилиты ──────────────
def panel_base_url(server: dict, proxy_enabled: bool, host_override: str | None = None) -> str:
    """База URL панели ноды. По умолчанию — прямой `{scheme}://{host}:{port}/{base_path}`
    (байт-в-байт как раньше). Если включён panel-over-443 (`proxy_enabled`) И у сервера
    задан `panel_proxy_path` — ходим к панели через nginx ноды на 443 по секретному пути:
    `https://{host}:{PANEL_PROXY_PORT}/{panel_proxy_path}/{base_path}` (минует фильтруемый
    прямой панель-порт RU→US/FI; тот же надёжный 443, по которому идёт VPN). nginx ноды
    `location /{panel_proxy_path}/` проксирует на локальную `127.0.0.1:{port}`. verify=False
    и так стоит (self-signed), SNI=host. Чистая (тест=бой). Пустой proxy_path / флаг off →
    прямой путь (prod не затронут, пока нода не размечена кнопкой + не включён флаг).

    `host_override` (фронт-фолбэк): подменяет ТОЛЬКО host (port/base_path/proxy_path те же).
    Нода 443-only → фронт DNAT'ит 443→нода:443; панель отвечает тем же сертом (verify=False
    → SNI/cert-mismatch не мешают). None → прямой host (прежнее поведение)."""
    host = (host_override or "").strip() or server["host"]
    bp = (server.get("base_path") or "").strip("/")
    pp = (server.get("panel_proxy_path") or "").strip("/") if proxy_enabled else ""
    if pp:
        from core import config  # локальный импорт — как по всему модулю (без цикла)
        port = int(getattr(config, "PANEL_PROXY_PORT", 443) or 443)
        return f"https://{host}:{port}/{pp}/{bp}"
    return f"{server['scheme']}://{host}:{server['port']}/{bp}"


def _base_url(server: dict) -> str:
    from core import config  # локальный импорт — как по всему модулю (без цикла)
    # panel-over-443 (host_override) учитывается внутри panel_base_url. Node-front (front_ip
    # фолбэк) удалён — всегда прямой host (или panel_proxy_path, если задан).
    return panel_base_url(server, getattr(config, "PANEL_PROXY_ENABLED", False), None)


def _is_private(remark: str) -> bool:
    return PRIVATE_MARK in remark.upper()


def _is_premium(remark: str) -> bool:
    upper = remark.upper()
    return any(m in upper for m in PREMIUM_MARKS)


def _should_skip_inbound(remark: str, tariff: str) -> bool:
    """Сейчас не фильтруем ничего — аттачим клиента ко всем inbound'ам сервера.
    Старые маркеры | PRIVATE | VIP | PRO в remark игнорируем (вернём, когда
    уточним тарифную логику)."""
    return False


def _parse_json_field(value, default=None):
    """settings/streamSettings может прийти JSON-строкой (старый формат) или dict-ом."""
    if default is None:
        default = {}
    if value is None or value == "":
        return default
    if isinstance(value, dict | list):
        return value
    if isinstance(value, bytes | bytearray):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, ValueError):
            return default
    return default


def _safe_json(resp) -> dict:
    try:
        data = resp.json()
    except (json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _quote(s: str) -> str:
    return urllib.parse.quote(str(s), safe="")


def _parse_version(s) -> tuple[int, int, int] | None:
    """'v3.2.5' / '3.2.5-rc1' / '3.2' → (3, 2, 5)/(3, 2, 5)/(3, 2, 0).
    None — если строка не парсится."""
    if not s:
        return None
    text = str(s).strip().lstrip("vV").split("-", 1)[0].split("+", 1)[0]
    parts = text.split(".")
    if len(parts) < 2:
        return None
    try:
        major = int(parts[0])
        minor = int(parts[1])
        patch = int(parts[2]) if len(parts) >= 3 else 0
        return (major, minor, patch)
    except ValueError:
        return None


def _is_v325_plus(version: tuple[int, int, int] | None) -> bool:
    """True только если версия точно определена и >= 3.2.5.
    None трактуем как «старая версия» (safe default): если детектор не
    сработал, идём по проверенному пути для 3.2.0-3.2.4."""
    return version is not None and version >= V325


def _sync_err_context(server: dict, email: str,
                      version: tuple[int, int, int] | None, err: str) -> dict:
    """Структурный контекст для журнала ошибок (кнопка «Подробнее» в админке):
    по какому клиенту/ноде/версии панели упало и ПОЛНЫЙ ответ панели — чтобы не
    гадать (напр. видно, что ошибка про `allowedIPs` в данных ноды, а не в нашем
    запросе). Чистая функция (тест `tests/test_sync_err_context`)."""
    return {
        "email": email,
        "server_id": server.get("id"),
        "server_host": server.get("host"),
        "panel_version": ".".join(str(x) for x in version) if version else "unknown",
        "panel_response": err,
    }


# ────────────── Авторизация ──────────────
async def get_auth_kwargs(client: httpx.AsyncClient, server: dict) -> dict | None:
    """Bearer-only. server.api_token → Authorization header. Если токена нет —
    возвращаем None и пишем громкий warning: без API-token сервер не будет
    обслуживаться. Никакого fallback'а на POST /login — куки-сессия всегда
    приводила к 302 → 404 на parallel-запросах (жар сессии перегорал между
    несколькими одновременными запросами к разным серверам).

    Защитная расшифровка Fernet: server_store.get_active_servers() уже
    прогоняет api_token через crypto.decrypt(), но некоторые callers
    (traffic_collector, reset_traffic_snapshots.py) читают серверы raw SQL —
    там прилетает 'f1:gAAAA...'. crypto.decrypt() на не-f1-строке — no-op,
    так что вызов идемпотентен и защищает от «мусорного» Bearer, который
    даёт 404 (панель не понимает cipher-текст, редиректит на /login → 404).
    """
    raw = server.get("api_token") or ""
    token = crypto.decrypt(raw) if raw else ""
    if not token:
        log.warning("server %s: api_token НЕ ЗАДАН/битый — не могу авторизоваться "
                    "(добавьте токен через админ-панель: Servers → Edit → API Token, "
                    "либо проверьте SERVERS_FERNET_KEY если запись 'f1:...' не расшифровывается)",
                    server.get("name") or f"#{server.get('id')}")
        return None
    return {
        "headers": {
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        },
    }


def reset_auth_cache(server_id: int | None = None) -> None:
    """No-op (совместимость с прежним API). Bearer-token не кешируется:
    он читается из server dict напрямую каждый раз. Оставлено на случай если
    кто-то из внешних модулей ещё зовёт эту функцию."""
    if server_id is None:
        _AUTH_CACHE.clear()
    else:
        _AUTH_CACHE.pop(int(server_id), None)


# ────────────── Детект режима API ──────────────
async def _detect_mode(client: httpx.AsyncClient, base_url: str,
                       auth_kwargs: dict, server: dict) -> str:
    """v3.2 если /panel/api/clients/list отвечает 200 (даже с пустым списком),
    иначе legacy. Кешируется на жизнь процесса по server.id ТОЛЬКО для
    подтверждённых ответов (200 или non-200). При network exception
    (connect refused, timeout) — возвращаем LEGACY БЕЗ КЕША, чтобы
    после восстановления панели следующий запрос определил режим заново."""
    sid = server.get("id")
    if sid and sid in _MODE_CACHE:
        return _MODE_CACHE[sid]
    try:
        resp = await client.get(
            f"{base_url}/panel/api/clients/list",
            timeout=_panel_timeout(), **auth_kwargs,
        )
        mode = MODE_V32 if resp.status_code == 200 else MODE_LEGACY
        if sid:
            _MODE_CACHE[sid] = mode
        log.info("Панель %s: режим API = %s", server.get("name"), mode)
        return mode
    except Exception as e:
        log.warning("Detect режима для %s: %s — fallback на legacy без кеша",
                    server.get("name"), e)
        return MODE_LEGACY


def reset_mode_cache(server_id: int | None = None) -> None:
    """Сбросить кеш режима, версии панели И авторизации (после изменения
    сервера в админке или ручного триггера, либо после апгрейда панели).
    Auth-кеш чистится тоже — если админ поменял login/password/api_token,
    предыдущий Bearer или session-cookie уже недействительны."""
    if server_id is None:
        _MODE_CACHE.clear()
        _PANEL_VERSION_CACHE.clear()
        _AUTH_CACHE.clear()
    else:
        sid = int(server_id)
        _MODE_CACHE.pop(sid, None)
        _PANEL_VERSION_CACHE.pop(sid, None)
        _AUTH_CACHE.pop(sid, None)


async def _detect_panel_version(client: httpx.AsyncClient, base_url: str,
                                auth_kwargs: dict,
                                server: dict) -> tuple[int, int, int] | None:
    """Определяет версию панели через /server/status, потом /server/getPanelUpdateInfo.
    Кешируется по server.id. None — если ни один источник не отдал распознаваемую
    версию (тогда хелперы вроде _is_v325_plus вернут False — fallback на старую логику)."""
    sid = server.get("id")
    if sid is not None and sid in _PANEL_VERSION_CACHE:
        return _PANEL_VERSION_CACHE[sid]

    version: tuple[int, int, int] | None = None
    name = server.get("name") or "<unknown>"

    try:
        resp = await client.get(
            f"{base_url}/panel/api/server/status",
            timeout=_panel_timeout(), **auth_kwargs,
        )
        obj = _safe_json(resp).get("obj")
        if isinstance(obj, dict):
            app = obj.get("app") if isinstance(obj.get("app"), dict) else {}
            candidate = obj.get("panelVersion") or obj.get("version") or app.get("version")
            version = _parse_version(candidate)
    except Exception as e:
        log.debug("detect_version %s: /server/status: %s", name, e)

    if version is None:
        try:
            resp = await client.get(
                f"{base_url}/panel/api/server/getPanelUpdateInfo",
                timeout=_panel_timeout(), **auth_kwargs,
            )
            obj = _safe_json(resp).get("obj")
            if isinstance(obj, dict):
                candidate = (
                    obj.get("current") or obj.get("currentVersion") or obj.get("version")
                )
                version = _parse_version(candidate)
        except Exception as e:
            log.debug("detect_version %s: /server/getPanelUpdateInfo: %s", name, e)

    # Кешируем только определённую версию. None (не смогли распознать —
    # обычно из-за того что панель временно недоступна) НЕ кешируем,
    # чтобы после восстановления панели версия была определена заново.
    if sid is not None and version is not None:
        _PANEL_VERSION_CACHE[sid] = version
    log.info("Панель %s: версия = %s", name, version)
    return version


# ────────────── Inbounds ──────────────
async def _fetch_inbounds(client: httpx.AsyncClient, base_url: str,
                          auth_kwargs: dict, server_name: str) -> list[dict]:
    url = f"{base_url}{URL_INBOUNDS_LIST}"
    resp = await client.get(url, timeout=_panel_timeout(), **auth_kwargs)
    if resp.status_code != 200:
        log.warning("%s: inbounds/list вернул HTTP %s", server_name, resp.status_code)
        return []
    inbounds = _safe_json(resp).get("obj") or []
    log.debug("%s: найдено %s inbound(ов)", server_name, len(inbounds))
    return inbounds


def _bridge_inbound_markers() -> list[str]:
    """Маркеры (подстроки в remark), помечающие МОСТОВОЙ Vision-релей. Из
    `config.NODE_BRIDGE_INBOUND_MARKERS` (comma-sep), lower-case. Дефолт покрывает
    обе конвенции: `from-origin-vision` (make_exit) и `origin-exit` (ручной P2G)."""
    from core import config  # локальный импорт — как в _default_ip_limit (без цикла)
    raw = getattr(config, "NODE_BRIDGE_INBOUND_MARKERS", "") or ""
    return [m.strip().lower() for m in raw.split(",") if m.strip()]


def _is_bridge_relay_inbound(inb: dict) -> bool:
    """True — это МОСТОВОЙ Vision-релей (тоннель origin→exit), а НЕ клиентский
    inbound. Такой inbound принимает ТОЛЬКО DNAT-трафик от origin-IP (ufw пускает
    его порт лишь с origin-IP) и НЕ должен попадать в клиентские подписки (иначе
    клиент получит мусорную ссылку + аттачится к мостовому inbound'у). Матч по
    МАРКЕРУ В REMARK (`config.NODE_BRIDGE_INBOUND_MARKERS`), а НЕ по протоколу
    (vless+tcp+tls) — чтобы будущий КЛИЕНТСКИЙ vless+tcp+tls inbound без маркера
    случайно не спрятать."""
    remark = (inb.get("remark") or "").lower()
    return any(m in remark for m in _bridge_inbound_markers())


def _lifeline_inbound_marker() -> str:
    """Маркер (подстрока в remark) ВЫДЕЛЕННОГО lifeline-инбаунда — из
    `config.NODE_LIFELINE_INBOUND_MARKER` (дефолт 'lifeline'), lower-case."""
    from core import config  # локальный импорт — как в _bridge_inbound_markers
    return (getattr(config, "NODE_LIFELINE_INBOUND_MARKER", "") or "lifeline").strip().lower()


def _is_lifeline_inbound(inb: dict) -> bool:
    """Exclude marked inbounds from paid profiles. Eligibility additionally
    requires the dedicated listener, template rules and live route checks."""
    marker = _lifeline_inbound_marker()
    remark = (inb.get("remark") or "").lower()
    return bool(marker) and marker in remark


def _eligible_inbounds(inbounds: list[dict], tariff: str) -> list[dict]:
    """Отсеивает выключенные (enable=false), не подходящие по тарифу, МОСТОВЫЕ
    (Vision-релей origin→exit) и LIFELINE inbound'ы. Выключенные пропускаются, чтобы
    клиент не получал в подписку битые ссылки на простаивающие inbound'ы; мостовые —
    чтобы Vision-релей (:10443) не утекал клиентам; lifeline — TG-only канал под общий
    UUID, обычному устройству его отдавать нельзя (сел бы под серверный block)."""
    return [
        inb for inb in inbounds
        if inb.get("enable", True)
        and not _should_skip_inbound(inb.get("remark", ""), tariff)
        and not _is_bridge_relay_inbound(inb)
        and not _is_lifeline_inbound(inb)
    ]


def _inbound_path(inb: dict) -> str:
    """ПУТЬ инбаунда (xhttp/ws) из streamSettings. Для from-cdn origin-инбаундов
    (xhttp) — `xhttpSettings.path`; ws — `wsSettings.path`. Пусто, если нет.
    Используется для карты {path: inbound_id} origin (тест-фронт по пути)."""
    ss = _parse_json_field(inb.get("streamSettings"))
    net = (ss.get("network") or "").lower()
    if net == "xhttp":
        return (ss.get("xhttpSettings") or {}).get("path") or ""
    if net == "ws":
        return (ss.get("wsSettings") or {}).get("path") or ""
    return ((ss.get("xhttpSettings") or ss.get("wsSettings") or {}).get("path") or "")


def _filter_origin_eligible(eligible: list[dict], assigned_exits) -> list[dict]:
    """Обход: сузить eligible-инбаунды ORIGIN-ноды до нужных exit-входов.

    Из remark'ов eligible строит [{"exit_id","inbound_id"}] (только '| #<id>'),
    зовёт чистую `bypass.origin_keep_inbound_ids(assigned_exits, …)` (авто-дубли
    совпавших exit'ов + одна СВОБОДА) и оставляет только эти инбаунды. Это ТОТ ЖЕ
    набор, что отдаёт /sub (`get_origin_exit_links`), — чтобы провижн == рендер и
    новый клиент не висел на ВСЕХ входах (вкл. «тест» без маркера).

    Fail-soft: нет размеченных exit-входов / keep пуст (origin_keep_inbound_ids →
    None) → возвращаем eligible КАК ЕСТЬ (не хуже прежнего поведения)."""
    from stores.bypass import origin_keep_inbound_ids, parse_conn_marker
    parsed = []
    for inb in eligible:
        mk = parse_conn_marker(inb.get("remark") or "")
        if mk.get("kind") == "exit" and mk.get("exit_id") is not None:
            parsed.append({"exit_id": int(mk["exit_id"]),
                           "inbound_id": int(inb["id"])})
    keep = origin_keep_inbound_ids(assigned_exits, parsed)
    if not keep:
        return eligible
    return [inb for inb in eligible if int(inb.get("id", -1)) in keep]


def _origin_marked_exits_only(eligible: list[dict]) -> list[dict]:
    """Обход: на ORIGIN оставить ТОЛЬКО размеченные exit-входы (`| #<id>`), выкинув
    НЕразмеченные («тест» без маркера). Размеченных нет (обычный/прямой origin) →
    eligible КАК ЕСТЬ (не-bypass не трогаем). Чистая (тест=бой).

    Зачем: нормальный /sub-путь (`_client_links_for_server` с `keep_inbound_ids=None`)
    синкает клиента ко ВСЕМ eligible-инбаундам. Для ORIGIN это опасно: при ФОЛБЭКЕ
    байпас-пути (напр. таймаут панели origin → `_bypass_plain_links` падает → origin
    попадает в обычный `servers_filter`) клиент налезал на ВСЕ from-cdn входы, включая
    «тест» без `| #<id>` → тест-инбаунды копили сотни чужих клиентов (боевой баг ноя-2026).
    Фильтр отсекает тест; `_v32_sync_attachments` detach'ем снимает уже налипшее (само-
    лечение на следующем /sub). Отличие от `_filter_origin_eligible`: НЕ сужает до
    assigned-дублей (их решает байпас-путь) — тут только «не вешать на тест»."""
    from stores.bypass import parse_conn_marker
    marked = [inb for inb in eligible
              if parse_conn_marker(inb.get("remark") or "").get("kind") == "exit"]
    return marked or eligible


def _has_email(inbounds: list[dict], email: str) -> bool:
    """True — на одной из inbound'ов уже есть клиент с этим email (любой режим)."""
    for inb in inbounds:
        for stat in inb.get("clientStats") or []:
            if stat.get("email") == email:
                return True
        settings = _parse_json_field(inb.get("settings"))
        for c in settings.get("clients") or []:
            if c.get("email") == email:
                return True
    return False


def _has_email_in_inbound(inb: dict, email: str) -> bool:
    for stat in inb.get("clientStats") or []:
        if stat.get("email") == email:
            return True
    settings = _parse_json_field(inb.get("settings"))
    for c in settings.get("clients") or []:
        if c.get("email") == email:
            return True
    return False


def _lifeline_email_smeared(inbounds: list[dict], email: str) -> bool:
    """True — служебный `email` (LIFELINE_EMAIL) привязан к ВКЛЮЧЁННОМУ НЕ-lifeline
    инбаунду (размазан ручным Save в панели — тот же класс бага, что мы чинили для
    bridge-клиентов). Тогда панельная подписка `/clients/links/{email}` вернула бы и
    ОБЫЧНЫЕ ссылки → утечка полного доступа paused-юзеру. Вызывающий в этом случае НЕ
    доверяет панельной подписке и строит строго из lifeline-инбаунда. Чистая (тест=бой)."""
    if not email:
        return False
    return any(
        inb.get("enable", True) and not _is_lifeline_inbound(inb)
        and _has_email_in_inbound(inb, email)
        for inb in inbounds
    )


def _has_email_in_registry(inb: dict, email: str) -> bool:
    """True — email есть в РЕЕСТРЕ панели (`clientStats` ← таблица `client_traffics`).
    Именно по реестру панель показывает клиента во вкладке «Клиенты» и умеет его
    удалять/тумблить. Клиент, лежащий ТОЛЬКО в `settings.clients` (без реестра),
    работает в xray, но панель его «не видит» — боевой рассинхрон (nl/Amsterdam)."""
    return any((stat.get("email") == email) for stat in (inb.get("clientStats") or []))


def _has_email_in_settings(inb: dict, email: str) -> bool:
    """True — email есть в `settings.clients` (конфиг xray)."""
    return any((c.get("email") == email)
               for c in (_parse_json_field(inb.get("settings")).get("clients") or []))


def _emails_with_uuid(inbounds: list[dict], client_uuid: str) -> set[str]:
    """Все email'ы клиентов с указанным UUID — для удаления (v3.2 и legacy)."""
    emails: set[str] = set()
    for inb in inbounds:
        for stat in inb.get("clientStats") or []:
            if stat.get("uuid") == client_uuid:
                e = stat.get("email")
                if e:
                    emails.add(e)
        settings = _parse_json_field(inb.get("settings"))
        for c in settings.get("clients") or []:
            if c.get("id") == client_uuid:
                e = c.get("email")
                if e:
                    emails.add(e)
    return emails


def _uuids_with_email(inb: dict, email: str) -> set[str]:
    """UUID'ы клиентов в указанном inbound с этим email — для legacy delClient/updateClient."""
    uuids: set[str] = set()
    for stat in inb.get("clientStats") or []:
        if stat.get("email") == email and stat.get("uuid"):
            uuids.add(stat["uuid"])
    settings = _parse_json_field(inb.get("settings"))
    for c in settings.get("clients") or []:
        if c.get("email") == email and c.get("id"):
            uuids.add(c["id"])
    return uuids


def _rotate_propagated(inbounds: list[dict], new_uuid: str, old_uuid: str) -> bool:
    """True — in-place ротация РЕАЛЬНО применилась в конфиге нод: новый UUID есть в
    `settings.clients[]` хотя бы одного инбаунда, а старый UUID там больше НЕ встречается
    нигде. Это гарантия отзыва: xray-ядро (читает settings.clients) примет новый ключ и
    отвергнет старый. Если панель обновила только «сущность», но не переписала инбаунды →
    вернём False, и вызывающий откатится на delete+recreate (иначе старый ключ остался бы
    рабочим на нодах — эксплойт «плати за одно, пользуйся на многих»). Чистая функция."""
    new_present = False
    old_present = False
    for inb in inbounds:
        for c in _parse_json_field(inb.get("settings")).get("clients") or []:
            cid = c.get("id")
            if new_uuid and cid == new_uuid:
                new_present = True
            if old_uuid and cid == old_uuid:
                old_present = True
    return new_present and not old_present


# ────────────── Payload клиента ──────────────
def _apply_limits(payload: dict, limits: dict | None) -> dict:
    """Phase 5: применяет per-client override лимитов (bypass-тариф). limits —
    {totalGB: байты, limitIp: N}. None/пусто → payload не трогаем (паритет с
    обычным провижном). totalGB=байты → нативный hard-stop квоты 3x-ui; limitIp=0
    → без IP-лимита (обход считаем по xHWID, не по IP)."""
    if not limits:
        return payload
    for k in ("totalGB", "limitIp"):
        if limits.get(k) is not None:
            payload[k] = int(limits[k])
    return payload


def _limits_for_server(limits: dict | None, is_origin: bool) -> dict | None:
    """Phase 5: квоту трафика (totalGB hard-stop) ставим ТОЛЬКО на origin-мост
    (`is_origin`) — именно он режет обход-трафик СВОБОДА/БС по тарифной квоте
    (20 ГБ и т.п.). На обычных нодах (exit'ы АВТО-резерва, прямые ноды тарифа)
    лимит НЕ ставим: там клиент ходит как обычно, без ограничения по трафику
    (иначе прямой трафик тоже съедал бы обход-квоту и вставал на hard-stop).
    Чистая функция (тест `tests/test_limits_for_server.py`)."""
    return limits if is_origin else None


def _client_payload(email: str, uuid: str | None = None,
                    limits: dict | None = None) -> dict:
    """Минимальный payload — только universal-поля. На v3.2.0-3.2.4 панель
    сама генерит UUID, password, auth, subId исходя из протокола привязанных
    inbound'ов (см. пример в API-доке: только email + лимиты + enable).
    Если шлём id/flow/password/auth — панель считает клиента полностью
    заданным и не регенерит недостающие поля → Trojan password остаётся
    пустым и подключение не работает.

    Для v3.2.5+ используется _client_payload_v325 — там per-inbound flow
    storage и UI шлёт все поля явно (id/password/auth/subId).

    uuid передаётся только в legacy-режиме (там per-inbound клиенты с
    явным UUID), в v3.2.0+ вызывают без uuid и панель его генерит."""
    # П.12: limitIp = config.DEFAULT_DEVICE_IP_LIMIT — нативный anti-share
    # xray. 1 = ровно один активный source IP на клиента; попытка второго
    # соединения с другого IP отклоняется на уровне xray-core. Дополняет
    # cron-based anti-share (find_violations + kick) — быстрая защита в
    # реальном времени + медленный, но точный overlay для случаев когда
    # xray сам не отсекает (multi-server сплит).
    payload = {
        "email": email,
        "totalGB": 0,
        "expiryTime": 0,
        "tgId": 0,
        "limitIp": int(_default_ip_limit()),
        "enable": True,
    }
    if uuid:
        payload["id"] = uuid
        payload["password"] = uuid.replace("-", "")[:16]
    return _apply_limits(payload, limits)


def _default_ip_limit() -> int:
    """Читаем config.DEFAULT_DEVICE_IP_LIMIT c fallback'ом на 1 если конфиг
    не подтянулся. Отдельная функция чтобы будущие per-plan override'ы могли
    подменять её без переписывания payload'ов."""
    try:
        from core import config

        return int(getattr(config, "DEFAULT_DEVICE_IP_LIMIT", 1) or 0)
    except Exception:
        return 1


_SHORT_ID_ALPHABET = string.ascii_lowercase + string.digits


def _gen_short_id(length: int = 16) -> str:
    """16 chars из [a-z0-9] — формат, который UI 3.2.5 использует для
    subId/password/auth (наблюдается в Network DevTools при добавлении клиента)."""
    return "".join(secrets.choice(_SHORT_ID_ALPHABET) for _ in range(length))


def _has_vless_tcp_reality(inbounds: list[dict]) -> bool:
    """True если хоть один inbound — VLESS+TCP+Reality. Только эта комбинация
    использует flow=xtls-rprx-vision (Vision). Другие транспорты (ws/grpc/xhttp)
    не поддерживают vision, а tls без reality — отдельная история, тут не
    включаем."""
    for inb in inbounds:
        if (inb.get("protocol") or "").lower() != "vless":
            continue
        stream = _parse_json_field(inb.get("streamSettings"))
        if stream.get("network") == "tcp" and stream.get("security") == "reality":
            return True
    return False


def _client_payload_v325(email: str,
                         eligible_inbounds: list[dict] | None = None,
                         client_uuid: str | None = None,
                         inherited_secrets: dict | None = None,
                         limits: dict | None = None) -> dict:
    """3.2.5+ полный payload — формат, который шлёт UI 3.2.5 (подсмотрено
    через DevTools при создании клиента). Релиз 3.2.5 добавил «per-inbound
    flow storage for shared clients» — flow в payload один на верхнем уровне,
    панель сама раскладывает его по нужным inbound'ам.

    Ключевая разница с _client_payload: шлём ВСЕ поля включая id/password/
    auth/subId — на 3.2.5 если flow стоит, а они пустые, панель НЕ будет их
    генерить и подключение сломается. Раньше (3.2.0-3.2.4) если их не слать,
    панель генерила сама, и flow нельзя было передать без побочки на
    Trojan/Hysteria. С 3.2.5 это решено per-inbound storage'ем.

    flow=xtls-rprx-vision ставится только если в eligible есть хоть один
    VLESS+TCP+Reality inbound. Для остальных inbound'ов панель flow в их
    settings.clients[] не пропишет — это и есть «per-inbound».

    inherited_secrets — словарь {id, password, auth, subId} для миграции на
    per-device email. Если передан — переданные значения подставляются вместо
    свежегенеренных. Используется чтобы первое устройство юзера унаследовало
    UUID/password/subId старого shared-клиента и не порвало подписку."""
    inh = inherited_secrets or {}
    uid = client_uuid or inh.get("id") or str(_uuid.uuid4())
    flow = "xtls-rprx-vision" if _has_vless_tcp_reality(eligible_inbounds or []) else ""
    payload = {
        "email": email,
        "subId": inh.get("subId") or _gen_short_id(16),
        "id": uid,
        "auth": inh.get("auth") or _gen_short_id(16),
        "comment": "",
        "enable": True,
        "expiryTime": 0,
        "flow": flow,
        "group": "",
        # П.12: нативный anti-share xray. См. _default_ip_limit()/config.
        "limitIp": int(_default_ip_limit()),
        "password": inh.get("password") or _gen_short_id(16),
        "reset": 0,
        "security": "auto",
        "tgId": 0,
        "totalGB": 0,
    }
    return _apply_limits(payload, limits)


def _client_update_payload(email: str, client_obj: dict, *,
                           client_id: str | None = None, **overrides) -> dict:
    """Payload для POST clients/update/{email} из ответа clients/get — по КАНОНИЧЕСКОМУ
    набору полей UI 3.2.5 (тот же, что `_client_payload_v325`), а НЕ копией `client_obj`.

    GET отдаёт часть полей в формате, который UPDATE не принимает: боевой кейс
    `allowedIPs` приходит строкой, а UPDATE ждёт []string → «cannot unmarshal string into
    Go struct field .allowedIPs of type []string» (HTTP 200, success=false). Копия
    `dict(client_obj)` роняла любой update (flow sync при включении сервера в тариф,
    enable/disable-фолбэк). Лишние поля GET (allowedIPs, up/down, createdAt, …) сюда не
    попадают; сохраняемые (totalGB/limitIp/subId/flow/enable/expiryTime/…) берём из
    client_obj, чтобы update их не обнулил.

    client_id — UUID-строка клиента. overrides — точечные замены (flow, enable, password…).

    ⚠️ `id` шлём ТОЛЬКО как валидную UUID-строку. `clients/get` отдаёт `id` row-id'ом
    (ЧИСЛОМ), а UPDATE трактует тело.id как ЗНАЧЕНИЕ (им ротация ставит новый UUID) → если
    сюда попадёт число, панель перезапишет UUID клиента этим числом = порча ключа. Поэтому:
    явный `client_id` (строка) → берём его; иначе строковый `id` из GET (др. панель могла
    отдать UUID) → берём; числовой/пустой → `id` НЕ шлём (fail-closed: update может не
    пройти, но ключ клиента не ломаем). flow sync/ротация всегда дают строковый client_id."""
    payload = {
        "email": email,
        "subId": client_obj.get("subId") or _gen_short_id(16),
        "auth": client_obj.get("auth") or _gen_short_id(16),
        "comment": client_obj.get("comment") or "",
        "enable": bool(client_obj.get("enable", True)),
        "expiryTime": client_obj.get("expiryTime") or 0,
        "flow": client_obj.get("flow") or "",
        "group": client_obj.get("group") or "",
        "limitIp": int(client_obj.get("limitIp") or 0),
        "password": client_obj.get("password") or _gen_short_id(16),
        "reset": client_obj.get("reset") or 0,
        "security": client_obj.get("security") or "auto",
        "tgId": client_obj.get("tgId") or 0,
        "totalGB": int(client_obj.get("totalGB") or 0),
    }
    cid = client_id if (isinstance(client_id, str) and client_id) else None
    if cid is None:
        raw = client_obj.get("id")
        if isinstance(raw, str) and raw:        # число (row-id) из GET сюда НЕ проходит
            cid = raw
    if cid:
        payload["id"] = cid
    payload.update(overrides)
    return payload


# ────────────── v3.2 path ──────────────
async def _v32_add(client: httpx.AsyncClient, base_url: str, auth_kwargs: dict,
                   email: str, inbound_ids: list[int], client_uuid: str | None = None,
                   eligible_inbounds: list[dict] | None = None,
                   version: tuple[int, int, int] | None = None,
                   inherited_secrets: dict | None = None,
                   limits: dict | None = None) -> tuple[bool, str]:
    """POST /panel/api/clients/add.

    Для 3.2.0-3.2.4 — минимальный payload, панель генерит секреты сама.
    Для 3.2.5+ — полный payload (id/password/auth/subId/flow), повторяет
    то что шлёт UI. flow=xtls-rprx-vision если в eligible есть VLESS+TCP+Reality.
    inherited_secrets (3.2.5+ only) — для миграции: первое устройство юзера
    получает прежние UUID/password/subId, чтобы старая подписка не порвалась."""
    if not inbound_ids:
        return False, "пустой список inboundIds"
    if _is_v325_plus(version):
        client_data = _client_payload_v325(
            email, eligible_inbounds, client_uuid,
            inherited_secrets=inherited_secrets, limits=limits,
        )
    else:
        client_data = _client_payload(email, client_uuid, limits=limits)
    payload = {"client": client_data, "inboundIds": inbound_ids}
    url = f"{base_url}{URL_CLIENT_ADD}"
    try:
        resp = await client.post(url, json=payload, timeout=_panel_timeout(), **auth_kwargs)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    data = _safe_json(resp)
    if resp.status_code == 200 and data.get("success", False):
        return True, ""
    msg = data.get("msg") or data.get("message") or (resp.text or "")[:200]
    return False, f"HTTP {resp.status_code} {msg!r}"


def _bridge_client_payload(uuid: str, *, email: str, flow: str) -> dict:
    """Payload мостового Vision-клиента: как v3.2.5 device-клиент (id/subId/auth/
    password/security), но с двумя отличиями (чистая логика, тестируемо):
      • `flow` ФОРСИРОВАН — `_client_payload_v325` детектит flow по VLESS+TCP+Reality,
        а Vision-релей — TLS → авто-детект дал бы `""` и тоннель не поднялся бы;
      • `limitIp=0` — мост ходит с origin-IP(ов) (multi-IP origin), IP-лимит порвал бы
        тоннель."""
    data = _client_payload_v325(email, eligible_inbounds=None, client_uuid=uuid)
    data["flow"] = flow
    data["limitIp"] = 0
    return data


async def _resolve_inbound_by_port(client: httpx.AsyncClient, base_url: str,
                                   auth_kwargs: dict, server_name: str, port: int,
                                   *, tries: int = 8, delay: float = 1.5) -> dict | None:
    """Найти inbound по порту в панели, РЕТРАЯ пока он не появится или не выйдет бюджет
    попыток. Нужно потому, что `create-inbound` (node-agent.sh) рестартит x-ui прямо
    перед `add_bridge_client`: панель за nginx на ~секунды отдаёт 502 / пустой obj
    (→ `_fetch_inbounds` = []) либо коннект рвётся, хотя inbound уже в БД (SQL INSERT).
    Без ретрая первый прогон на свежей ноде ловил гонку с рестартом → «не найден на
    панели» (боевой баг #2/#3). Возврат — строка inbound'а или None. Тест = бой."""
    tries = max(1, int(tries))
    for attempt in range(tries):
        try:
            inbounds = await _fetch_inbounds(client, base_url, auth_kwargs, server_name)
        except Exception as e:
            inbounds = []
            log.debug("%s: inbounds/list попытка %s/%s не удалась: %s",
                      server_name, attempt + 1, tries, e)
        target = next((i for i in inbounds if int(i.get("port") or 0) == int(port)), None)
        if target is not None:
            return target
        if attempt + 1 < tries:
            await asyncio.sleep(max(0.0, float(delay)))
    return None


def _looks_like_dup_email(msg: str) -> bool:
    """Эвристика: ответ панели/xray-ядра про дубль email («email already in use»,
    «duplicate email», «... in use»). Для страховочного clients/del+retry в
    add_bridge_client, если clients/get не показал уже существующую сущность."""
    m = (msg or "").lower()
    return ("in use" in m) or ("duplicate" in m) or ("already" in m and "email" in m)


def _looks_like_missing_record(msg: str) -> bool:
    """Эвристика: ответ панели «record not found» на clients/add. Боевой Amsterdam: в БД
    остались orphan-строки `client_traffics`+`settings` для email БЕЗ клиент-сущности
    (clients/get='record not found') → add спотыкается о них. Триггерит clients/del+retry."""
    return "record not found" in (msg or "").lower()


def _get_says_absent(get_err: str) -> bool:
    """clients/get ТОЧНО сказал «клиента нет»: пустая ошибка (ответ без client) или
    «record not found». Сеть/таймаут/5xx/401 — НЕ «нет» (клиент мог быть живым)."""
    return (not get_err) or _looks_like_missing_record(get_err)


def _orphan_heal_allowed(get_err: str, add_err: str) -> bool:
    """Самолечение устройства-клиента в `_v32_sync_attachments`: сущности на панели НЕТ, а
    `clients/add` падает дублем («email already in use») / «record not found» — значит по
    email остались orphan-строки (client_traffics/settings) без сущности (боевой
    HostVDS-Finland ноя-2026; ранее Amsterdam у моста). Тогда можно снести остатки по email
    (`clients/del`) и создать начисто. ТОЛЬКО когда get точно сказал «нет»: при сетевой/5xx
    ошибке get клиент мог быть живым — его del обнулил бы счётчик трафика (квота обхода)."""
    return _get_says_absent(get_err) and (
        _looks_like_dup_email(add_err) or _looks_like_missing_record(add_err))


def dup_email_recheck(get_err: str, add_err: str) -> bool:
    """ЧИСТАЯ (тест=бой): стоит ли ПЕРЕЧИТАТЬ клиента вместо отказа.

    Боевой кейс ноя-2026 (NL, панель 3.11.0): `clients/get` упал сетью/5xx (не «нет
    такого»), поэтому `_v32_sync_attachments` пошёл создавать клиента — и `clients/add`
    ответил «email already in use». Значит сущность на панели ЖИВА, просто get её не
    показал. Сносить её (`clients/del`) нельзя — обнулится счётчик трафика живого
    клиента, поэтому `_orphan_heal_allowed` здесь (правильно) говорит «нет». Но и
    отказываться нельзя: нода выпадала из подписки до следующего /sub. Правильный ход —
    перечитать `clients/get` и пойти обычным attach/detach.

    True ⇔ add сказал «дубль», а get НЕ сказал «нет такого»."""
    return _looks_like_dup_email(add_err) and not _get_says_absent(get_err)


async def _bridge_clients_add(client: httpx.AsyncClient, base_url: str, auth_kwargs: dict,
                              inbound_id: int, uuid: str, email: str, flow: str,
                              srv_name: str = "?") -> tuple[bool, str]:
    """POST /panel/api/clients/add мостового клиента (payload `_bridge_client_payload`:
    форс flow + limitIp=0) на ОДИН целевой inbound (`inbound_id`)."""
    payload = {"client": _bridge_client_payload(uuid, email=email, flow=flow),
               "inboundIds": [int(inbound_id)]}
    url = f"{base_url}{URL_CLIENT_ADD}"
    try:
        resp = await client.post(url, json=payload, timeout=_panel_timeout(), **auth_kwargs)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    data = _safe_json(resp)
    if _lldiag_on():
        log.info("[lldiag] clients/add srv=%s inboundId=%s HTTP=%s success=%s body=%r",
                 srv_name, inbound_id, resp.status_code, data.get("success"),
                 (resp.text or "")[:300])
    if resp.status_code == 200 and data.get("success", False):
        return True, ""
    msg = data.get("msg") or data.get("message") or (resp.text or "")[:200]
    return False, f"HTTP {resp.status_code} {msg!r}"


async def add_bridge_client(server: dict, *, port: int, uuid: str,
                            email: str = "bridge-vision",
                            flow: str = "xtls-rprx-vision") -> tuple[bool, str]:
    """Вешает МОСТОВОГО клиента (общий фиксированный UUID) на ЦЕЛЕВОЙ inbound (Vision-релей
    make_exit :10443 ЛИБО lifeline-инбаунд make_lifeline :10007) через API КЛИЕНТ-СУЩНОСТЕЙ
    панели (`/panel/api/clients/*`).

    На ЭТОЙ панели клиент — САМОСТОЯТЕЛЬНАЯ сущность по email, привязанная к N inbound'ам;
    источник правды — `clients/get`, а НЕ `settings.clients`/`clientStats` (панель синтезирует
    clientStats из settings → они ВРУТ: боевой Amsterdam репортил «есть в реестре», а самой
    сущности в панели не было → клиент не виден/не добавлялся). Payload моста —
    `_bridge_client_payload` (форс `flow` + `limitIp=0`):
      • `flow` ФОРСИРУЕМ (Vision-релей → `xtls-rprx-vision`) — авто-детект по VLESS+TCP+
        **Reality** дал бы `""` (релей на TLS), тоннель origin→exit не поднялся бы; lifeline
        зовётся с `flow=""` (WS);
      • `limitIp=0` — трафик моста приходит с origin-IP (возможно нескольких).

    Логика (идемпотентно + UN-SMEAR через API сущностей — БЕЗ легаси
    `/panel/api/inbounds/{id}/delClient/{uuid}`: на этой панели он **404**, боевой баг nl —
    un-smear молча не срабатывал, `clients/add` падал «email already in use»):
      • сущность привязана РОВНО к целевому inbound'у → `(True, "exists")`;
      • иначе (привязана НЕ туда — размазана на обычные каналы ручным Save / прошлыми
        версиями; ЛИБО сущности нет, но в БД остались orphan-строки `client_traffics`+
        `settings` по email — боевой Amsterdam: `clients/get`='record not found', а
        `clients/add` спотыкается о них) → СНОСИМ всё по email `clients/del` (снимает
        сущность и/или остаточные строки со ВСЕХ inbound'ов) и создаём начисто на целевом.
        Заодно чинит «клиента не видно на панели» (Amsterdam);
      • страховка: если `clients/add` всё же упал дублем («email already in use») ИЛИ
        «record not found» (остаток всплыл / гонка) → `clients/del` + повтор add один раз.
    Резолвим inbound по `port` (уникален) с ретраем (панель за nginx после рестарта x-ui)."""
    client = await http_client.get_xray_client()
    base_url = _base_url(server)
    auth = await get_auth_kwargs(client, server)
    if not auth:
        return False, "нет авторизации на панели"
    # create-inbound рестартит x-ui прямо перед этим вызовом → резолвим inbound по порту
    # с ретраем (переждать окно недоступности панели за nginx; см. _resolve_inbound_by_port).
    from core import config as _cfg  # локальный импорт — как в _bridge_inbound_markers
    target = await _resolve_inbound_by_port(
        client, base_url, auth, server.get("name", "?"), port,
        tries=getattr(_cfg, "NODE_PANEL_READY_TRIES", 8),
        delay=getattr(_cfg, "NODE_PANEL_READY_DELAY_MS", 1500) / 1000.0)
    if target is None:
        return False, f"инбаунд на :{port} не найден на панели"
    keep_id = int(target.get("id"))
    srv_name = server.get("name", "?")
    # Источник правды — КЛИЕНТ-СУЩНОСТЬ панели (clients/get), НЕ settings/clientStats.
    client_obj, current_ids, get_err = await _v32_get(client, base_url, auth, email)
    if _lldiag_on():
        log.info("[lldiag] add_bridge_client srv=%s email=%s uuid=%s keep_id=%s "
                 "entity_exists=%s attached_inbounds=%s get_err=%r",
                 srv_name, email, uuid, keep_id, client_obj is not None, current_ids, get_err)
    if client_obj is not None and set(current_ids) == {keep_id}:
        return True, "exists"              # ровно на целевом → здоров, ничего не трогаем
    # Иначе — либо сущность привязана НЕ туда (размазана на чужие инбаунды, nl#4), либо
    # сущности НЕТ, но в БД остались orphan-строки `client_traffics`+`settings` по email
    # (Amsterdam: clients/get='record not found', а DB-диаг ct=[17] set=[17]; clients/add
    # спотыкается о них → «record not found»). В ОБОИХ случаях сначала СНОСИМ всё по email
    # (`clients/del` — снимает сущность и/или остаточные строки), затем создаём начисто.
    del_ok, del_msg = await _v32_delete(client, base_url, auth, email)
    log.info("add_bridge_client srv=%s email=%s pre-add clients/del ok=%s msg=%s "
             "(entity_before=%s attached=%s)",
             srv_name, email, del_ok, del_msg, client_obj is not None, current_ids)
    ok, msg = await _bridge_clients_add(client, base_url, auth, keep_id, uuid, email, flow, srv_name)
    if not ok and (_looks_like_dup_email(msg) or _looks_like_missing_record(msg)):
        # add всё равно споткнулся об остаток (дубль / «record not found») → снести и повторить
        del_ok2, del_msg2 = await _v32_delete(client, base_url, auth, email)
        log.info("add_bridge_client srv=%s add→%r, повтор после clients/del ok=%s msg=%s",
                 srv_name, msg, del_ok2, del_msg2)
        ok, msg = await _bridge_clients_add(client, base_url, auth, keep_id, uuid, email, flow, srv_name)
    if _lldiag_on():
        log.info("[lldiag] add_bridge_client srv=%s ФИНАЛ ok=%s msg=%r", srv_name, ok, msg)
    return ok, msg


async def _v32_update(client: httpx.AsyncClient, base_url: str, auth_kwargs: dict,
                      email: str, new_uuid: str) -> tuple[bool, str]:
    """Сохранён для совместимости и legacy-фолбэков. В новой логике
    update_key делает delete+recreate (см. update_client_uuid_on_all_servers)."""
    url = f"{base_url}{URL_CLIENT_UPDATE.format(email=_quote(email))}"
    try:
        resp = await client.post(url, json=_client_payload(email, new_uuid),
                                 timeout=_panel_timeout(), **auth_kwargs)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    data = _safe_json(resp)
    if resp.status_code == 200 and data.get("success", False):
        return True, ""
    msg = data.get("msg") or data.get("message") or (resp.text or "")[:200]
    return False, f"HTTP {resp.status_code} {msg!r}"


async def _v32_rotate_credentials(client: httpx.AsyncClient, base_url: str, auth_kwargs: dict,
                                  email: str, new_uuid: str,
                                  *, rotate_secrets: bool = True) -> tuple[bool, str]:
    """IN-PLACE ротация кред клиента через POST /panel/api/clients/update/{email}: меняем
    `id`→`new_uuid` (+ заново `password`/`auth` при rotate_secrets), СОХРАНЯЯ
    totalGB/limitIp/enable/expiryTime/subId/flow из текущего клиента.

    Зачем вместо delete+recreate: счётчик трафика и totalGB на этой панели привязаны к
    EMAIL (а email при ротации не меняется) → in-place update их НЕ сбрасывает (в отличие от
    delete+recreate, который сносит email-строку). Так «обновить ключ» отзывает старый доступ,
    но не обнуляет потраченный трафик/квоту (сброс — только месячным bypass_billing).

    Смена `id` отзывает VLESS/VMess; `password` — Trojan; `auth` — Hysteria2 → старый ключ
    мёртв по ВСЕМ протоколам тарифа. id-асимметрия (GET отдаёт row-id, UPDATE ждёт uuid-строку)
    тут не мешает: мы и ставим uuid-строку (`new_uuid`). Возврат (ok, msg); (False, …) →
    вызывающий откатывается на delete+recreate. Пропагацию в инбаунды проверяет вызывающий
    через `_rotate_propagated` (панель могла обновить «сущность», но не переписать settings)."""
    client_obj, _ids, err = await _v32_get(client, base_url, auth_kwargs, email)
    if err:
        return False, f"get: {err}"
    if client_obj is None:
        return False, "клиент не найден (нечего ротировать in-place)"
    # Payload — по КАНОНИЧЕСКОМУ набору полей UI (`_client_update_payload`), а не копией
    # client_obj (боевой баг `allowedIPs`-строка, см. его докстринг: иначе update падает →
    # фолбэк на recreate, трафик сбрасывался). Сохраняемые значения (totalGB/subId/limitIp/
    # flow/enable/expiryTime) берём из client_obj; id и (при rotate_secrets) password/auth — новые.
    secrets_ov = ({"auth": _gen_short_id(16), "password": _gen_short_id(16)}
                  if rotate_secrets else {})
    payload = _client_update_payload(email, client_obj,
                                     client_id=new_uuid,      # новый UUID (отзыв VLESS/VMess)
                                     **secrets_ov)
    url = f"{base_url}{URL_CLIENT_UPDATE.format(email=_quote(email))}"
    try:
        resp = await client.post(url, json=payload, timeout=_panel_timeout(), **auth_kwargs)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    data = _safe_json(resp)
    if resp.status_code == 200 and data.get("success", False):
        return True, ""
    msg = data.get("msg") or data.get("message") or (resp.text or "")[:200]
    return False, f"HTTP {resp.status_code} {msg!r}"


async def _v32_delete(client: httpx.AsyncClient, base_url: str, auth_kwargs: dict,
                      email: str) -> tuple[bool, str]:
    url = f"{base_url}{URL_CLIENT_DELETE.format(email=_quote(email))}"
    try:
        resp = await client.post(url, timeout=_panel_timeout(), **auth_kwargs)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    data = _safe_json(resp)
    if resp.status_code == 200 and data.get("success", False):
        return True, ""
    msg = data.get("msg") or data.get("message") or (resp.text or "")[:200]
    return False, f"HTTP {resp.status_code} {msg!r}"


async def _v32_get_links(client: httpx.AsyncClient, base_url: str, auth_kwargs: dict,
                         email: str) -> tuple[list[str], str]:
    """GET /panel/api/clients/links/{email} — встроенная подписка панели 3x-ui.
    Возвращает (links, error_msg). Панель сама знает правильный формат URL
    для каждого протокола (vless / trojan / hysteria2 / vmess / ss)."""
    url = f"{base_url}{URL_CLIENT_LINKS.format(email=_quote(email))}"
    try:
        resp = await client.get(url, timeout=_panel_timeout(), **auth_kwargs)
    except Exception as e:
        return [], f"{type(e).__name__}: {e}"
    data = _safe_json(resp)
    if resp.status_code == 200 and data.get("success", False):
        obj = data.get("obj") or []
        return [str(u) for u in obj if u], ""
    msg = data.get("msg") or data.get("message") or (resp.text or "")[:200]
    return [], f"HTTP {resp.status_code} {msg!r}"


async def _v32_get(client: httpx.AsyncClient, base_url: str, auth_kwargs: dict,
                   email: str) -> tuple[dict | None, list[int], str]:
    """GET /panel/api/clients/get/{email} → (client_obj | None, inboundIds, err).
    None в client_obj — клиента нет (создан не был или удалён)."""
    url = f"{base_url}{URL_CLIENT_GET.format(email=_quote(email))}"
    try:
        resp = await client.get(url, timeout=_panel_timeout(), **auth_kwargs)
    except Exception as e:
        return None, [], f"{type(e).__name__}: {e}"
    data = _safe_json(resp)
    if resp.status_code == 200 and data.get("success", False):
        obj = data.get("obj")
        if isinstance(obj, dict):
            client_obj = obj.get("client")
            inbound_ids = obj.get("inboundIds") or []
            try:
                inbound_ids = [int(x) for x in inbound_ids]
            except (TypeError, ValueError):
                inbound_ids = []
            return client_obj if isinstance(client_obj, dict) else None, inbound_ids, ""
        return None, [], ""
    msg = data.get("msg") or data.get("message") or (resp.text or "")[:200]
    return None, [], f"HTTP {resp.status_code} {msg!r}"


async def _v32_attach(client: httpx.AsyncClient, base_url: str, auth_kwargs: dict,
                      email: str, inbound_ids: list[int]) -> tuple[bool, str]:
    """POST /panel/api/clients/{email}/attach — привязать клиента к доп. inbound'ам."""
    if not inbound_ids:
        return True, ""
    url = f"{base_url}{URL_CLIENT_ATTACH.format(email=_quote(email))}"
    try:
        resp = await client.post(url, json={"inboundIds": list(inbound_ids)},
                                 timeout=_panel_timeout(), **auth_kwargs)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    data = _safe_json(resp)
    if resp.status_code == 200 and data.get("success", False):
        return True, ""
    msg = data.get("msg") or data.get("message") or (resp.text or "")[:200]
    return False, f"HTTP {resp.status_code} {msg!r}"


async def _v32_detach(client: httpx.AsyncClient, base_url: str, auth_kwargs: dict,
                      email: str, inbound_ids: list[int]) -> tuple[bool, str]:
    """POST /panel/api/clients/{email}/detach — отвязать клиента от inbound'ов
    (клиент остаётся в БД панели, но в данных inbound'ах его больше нет)."""
    if not inbound_ids:
        return True, ""
    url = f"{base_url}{URL_CLIENT_DETACH.format(email=_quote(email))}"
    try:
        resp = await client.post(url, json={"inboundIds": list(inbound_ids)},
                                 timeout=_panel_timeout(), **auth_kwargs)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    data = _safe_json(resp)
    if resp.status_code == 200 and data.get("success", False):
        return True, ""
    msg = data.get("msg") or data.get("message") or (resp.text or "")[:200]
    # detach ИДЕМПОТЕНТЕН: панель отвечает success=false «record not found», когда клиента
    # в этих инбаундах и так НЕТ (его туда никогда не вешали — служебные/тест-входы origin,
    # или сущность уже снесена). Цель detach (клиента тут быть не должно) уже достигнута →
    # это НЕ фатал. Раньше любой такой ответ ронял _v32_sync_attachments → get_origin_exit_links
    # бросал → биллинг откатывался на plain и НЕ выдавал авто-дубли (боевой ноя-2026, origin).
    if _looks_like_missing_record(msg):
        return True, ""
    return False, f"HTTP {resp.status_code} {msg!r}"


async def _v32_update_flow(client: httpx.AsyncClient, base_url: str, auth_kwargs: dict,
                           email: str, flow: str,
                           inbounds: list[dict] | None = None) -> tuple[bool, str]:
    """3.2.5+: установить поле flow на клиенте. Тонкость: GET возвращает
    client.id как row id из БД (число), а UPDATE ожидает UUID-string. Поэтому
    собираем payload вручную:
      • остальные поля (email, password, auth, subId, totalGB, ...) берём из GET
      • id (UUID) достаём из settings.clients[] любого VLESS-инбаунда, где
        записан этот клиент — там id хранится как UUID-string
      • flow патчим

    Панель потом сама применит flow только к VLESS-inbound'ам клиента (это и
    есть «per-inbound flow storage»). На Trojan/Hysteria поле игнорируется.

    inbounds опционально — если переданы, экономим один _fetch_inbounds."""
    client_obj, _ids, err = await _v32_get(client, base_url, auth_kwargs, email)
    if err:
        return False, f"get: {err}"
    if client_obj is None:
        return False, "клиент не найден"
    current = (client_obj.get("flow") or "").strip()
    if current == flow:
        return True, ""

    uuid_str = _find_client_uuid_in_inbounds(inbounds, email) if inbounds else None
    if not uuid_str:
        # Переданный снапшот мог быть взят ДО attach — в нём свежезаатаченного
        # клиента в settings.clients[] ещё нет. Делаем свежий fetch.
        fresh = await _fetch_inbounds(client, base_url, auth_kwargs, "<flow update>")
        uuid_str = _find_client_uuid_in_inbounds(fresh, email)
    if not uuid_str:
        return False, (f"UUID клиента {email!r} не найден в settings.clients[] "
                       "ни одного inbound'а — нечего синхронизировать с flow")

    # НЕ `dict(client_obj)`: GET отдаёт allowedIPs строкой, а UPDATE ждёт []string → весь
    # update падал «cannot unmarshal string into … .allowedIPs» (см. _client_update_payload).
    # id: row id (number) → UUID-string как ждёт panel.
    payload = _client_update_payload(email, client_obj, client_id=uuid_str, flow=flow)

    url = f"{base_url}{URL_CLIENT_UPDATE.format(email=_quote(email))}"
    try:
        resp = await client.post(url, json=payload, timeout=_panel_timeout(), **auth_kwargs)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    data = _safe_json(resp)
    if resp.status_code == 200 and data.get("success", False):
        return True, ""
    msg = data.get("msg") or data.get("message") or (resp.text or "")[:200]
    return False, f"HTTP {resp.status_code} {msg!r}"


def _find_client_uuid_in_inbounds(inbounds: list[dict], email: str) -> str | None:
    """Достать UUID клиента из settings.clients[] первого подходящего inbound'а.
    VLESS/VMess inbound'ы хранят клиента с полем id=UUID-string; Trojan/SS/
    Hysteria — без id или с другим. Берём первый что нашли."""
    for inb in inbounds:
        for c in _parse_json_field(inb.get("settings")).get("clients") or []:
            if c.get("email") != email:
                continue
            cid = c.get("id")
            if isinstance(cid, str) and cid:
                return cid
    return None


async def _v32_sync_attachments(client: httpx.AsyncClient, base_url: str, auth_kwargs: dict,
                                email: str,
                                eligible_ids: list[int], client_uuid: str | None = None,
                                eligible_inbounds: list[dict] | None = None,
                                version: tuple[int, int, int] | None = None,
                                limits: dict | None = None) -> tuple[bool, str]:
    """Гарантирует что клиент существует и привязан РОВНО к eligible_ids.
    Если клиента нет — создаёт (на 3.2.0-3.2.4 минимальный payload, на 3.2.5+
    полный с flow). Если есть — attach к недостающим, detach от лишних.

    На 3.2.5+ дополнительно синхронизирует поле flow по факту: если после
    attach/detach в наборе появился/исчез VLESS+TCP+Reality, ставит/снимает
    flow=xtls-rprx-vision. Это покрывает кейс когда клиент создан без Reality,
    а потом Reality inbound включили на панели.

    Используется на каждой выдаче подписки, чтобы догонять изменения inbound'ов
    (новые включены / прежние отключены) без участия пользователя."""
    eligible_set = set(int(i) for i in eligible_ids)
    client_obj, current_ids, err = await _v32_get(client, base_url, auth_kwargs, email)

    if client_obj is None:
        if not eligible_set:
            return True, ""
        add_kw = dict(client_uuid=client_uuid, eligible_inbounds=eligible_inbounds,
                      version=version, limits=limits)
        ok, add_err = await _v32_add(client, base_url, auth_kwargs, email,
                                     sorted(eligible_set), **add_kw)
        if ok:
            return True, ""
        if dup_email_recheck(err, add_err):
            # Сущность ЖИВА (add: «email already in use»), просто get её не показал
            # (сеть/5xx/таймаут). Удалять нельзя — обнулим трафик живого клиента.
            # Перечитываем один раз и идём обычным attach/detach ниже.
            client_obj, current_ids, err2 = await _v32_get(
                client, base_url, auth_kwargs, email)
            if client_obj is None:
                return False, f"{add_err} (перечитать не удалось: {err2 or 'клиента не видно'})"
            log.info("v3.2 sync email=%s: add→дубль, но get со второго раза нашёл клиента "
                     "(привязки: %s) — синхронизирую без пересоздания", email, current_ids)
        elif not _orphan_heal_allowed(err, add_err):
            return ok, add_err
        else:
            # Сущности нет (get: «нет такого»), а add спотыкается об остатки по email —
            # «email already in use» (orphan client_traffics/settings). Без лечения
            # устройство НАВСЕГДА без этой ноды в подписке. Сносим остатки по email и
            # создаём начисто — ОДИН повтор (как add_bridge_client).
            del_ok, del_msg = await _v32_delete(client, base_url, auth_kwargs, email)
            log.info("v3.2 sync email=%s: add→%s; остатки без сущности → clients/del "
                     "ok=%s %s, повтор add", email, add_err, del_ok, del_msg)
            ok2, add_err2 = await _v32_add(client, base_url, auth_kwargs, email,
                                           sorted(eligible_set), **add_kw)
            if ok2:
                return True, ""
            return False, (f"{add_err2} (после очистки остатков по email: "
                           f"del ok={del_ok} {del_msg})")

    current_set = set(current_ids)
    to_attach = sorted(eligible_set - current_set)
    to_detach = sorted(current_set - eligible_set)
    if to_attach:
        ok, err = await _v32_attach(client, base_url, auth_kwargs, email, to_attach)
        if not ok:
            return False, f"attach: {err}"
    if to_detach:
        ok, err = await _v32_detach(client, base_url, auth_kwargs, email, to_detach)
        if not ok:
            return False, f"detach: {err}"

    if _is_v325_plus(version) and eligible_inbounds is not None:
        attached_inbounds = [inb for inb in eligible_inbounds
                             if int(inb.get("id", -1)) in eligible_set]
        target_flow = "xtls-rprx-vision" if _has_vless_tcp_reality(attached_inbounds) else ""
        # передаём eligible_inbounds — там лежат settings.clients[] с UUID,
        # лишний _fetch_inbounds внутри _v32_update_flow не делаем
        ok, err = await _v32_update_flow(client, base_url, auth_kwargs, email,
                                         target_flow, inbounds=eligible_inbounds)
        if not ok:
            # НЕ фатально: attach/detach уже прошли — клиент привязан и рабочий,
            # а панельные ссылки (`_v32_get_links`) согласованы с ТЕКУЩИМ flow.
            # Раньше возврат (False) заставлял вызывающего вернуть [] по этой ноде
            # (нода «падала» целиком) из-за косметического сбоя flow — напр. битые
            # данные ноды (клиент с `allowedIPs` строкой в settings.clients[] → панель
            # не может распарсить свой же список при update). Отдаём УСПЕХ + мягкое
            # предупреждение (флаг `flow-sync-failed:`) — вызывающий отдаст ссылки и
            # залогирует warning с контекстом, вместо того чтобы ронять ноду.
            return True, f"flow-sync-failed: {err}"

    return True, ""


# ────────────── legacy path (3x-ui до 3.2) ──────────────
async def _legacy_add(client: httpx.AsyncClient, base_url: str, auth_kwargs: dict,
                      inbound_id: int, uuid: str, email: str) -> tuple[bool, str]:
    payload = {
        "id": inbound_id,
        "settings": json.dumps({"clients": [_client_payload(email, uuid)]}),
    }
    url = f"{base_url}{URL_LEGACY_ADD}"
    try:
        resp = await client.post(url, json=payload, timeout=_panel_timeout(), **auth_kwargs)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    data = _safe_json(resp)
    if resp.status_code == 200 and data.get("success", False):
        return True, ""
    msg = data.get("msg") or data.get("message") or (resp.text or "")[:200]
    return False, f"HTTP {resp.status_code} {msg!r}"


async def _legacy_update(client: httpx.AsyncClient, base_url: str, auth_kwargs: dict,
                         inbound_id: int, old_uuid: str, new_uuid: str,
                         email: str) -> tuple[bool, str]:
    payload = {
        "id": inbound_id,
        "settings": json.dumps({"clients": [_client_payload(email, new_uuid)]}),
    }
    url = f"{base_url}{URL_LEGACY_UPDATE.format(uuid=_quote(old_uuid))}"
    try:
        resp = await client.post(url, json=payload, timeout=_panel_timeout(), **auth_kwargs)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    data = _safe_json(resp)
    if resp.status_code == 200 and data.get("success", False):
        return True, ""
    msg = data.get("msg") or data.get("message") or (resp.text or "")[:200]
    return False, f"HTTP {resp.status_code} {msg!r}"


async def _legacy_delete(client: httpx.AsyncClient, base_url: str, auth_kwargs: dict,
                         inbound_id: int, uuid: str) -> tuple[bool, str]:
    url = f"{base_url}{URL_LEGACY_DELETE.format(inbound_id=inbound_id, uuid=_quote(uuid))}"
    try:
        resp = await client.post(url, timeout=_panel_timeout(), **auth_kwargs)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    data = _safe_json(resp)
    if resp.status_code == 200 and data.get("success", False):
        return True, ""
    msg = data.get("msg") or data.get("message") or (resp.text or "")[:200]
    return False, f"HTTP {resp.status_code} {msg!r}"


def _legacy_email(base_email: str, inbound_id: int) -> str:
    return f"{base_email}_i{inbound_id}"


# ────────────── Резолв host'а + сборка ссылки ──────────────
def _resolve_host_port(server: dict, inbound: dict,
                       overrides_map: dict[tuple[int, int], dict]) -> tuple[str, int, str | None]:
    """Возвращает (host, port, label).

    Приоритеты:
      1. inbound_host_overrides с реальным host'ом из domain_pool — host + опц. port + label.
      2. externalProxy из streamSettings (3x-ui сам подставляет внешний прокси).
      3. server.client_host или server.host (дефолт).

    Запись в overrides без host'а (только URL-патч) сюда не влияет —
    хост резолвится дефолтным путём, патч применяется отдельно в _build_links.
    """
    inbound_port = inbound.get("port", 443)
    sid = server.get("id")
    iid = inbound.get("id")
    if sid is not None and iid is not None:
        ov = overrides_map.get((sid, iid))
        if ov and ov.get("host"):
            return ov["host"], (ov.get("port") or inbound_port), ov.get("label")

    stream = _parse_json_field(inbound.get("streamSettings"))
    ext = stream.get("externalProxy") or []
    if ext:
        ep = ext[0]
        return ep.get("dest", server["host"]), ep.get("port", inbound_port), None

    return (server.get("client_host") or server["host"]), inbound_port, None


def _param_to_str(v) -> str:
    """JSON-патч может содержать bool/число/строку — в URL всё уходит строкой.
    True/False → '1'/'0' (это конвенция vless/hysteria/trojan для allowInsecure и т.п.)."""
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v)


def _apply_extra(params: dict, extra: dict | None) -> None:
    """Мерджит JSON-патч в URL-параметры. Только плоские ключи; nested игнорятся."""
    if not extra:
        return
    for k, v in extra.items():
        if isinstance(v, dict | list):
            continue
        params[str(k)] = _param_to_str(v)


def _build_fm_json(existing_query: dict, port_hop: dict) -> str | None:
    """8.2 v2: собирает `fm`-JSON для hysteria2 (см. `inbound_overrides_store.
    _port_hop_params`). port_hop идёт в `quicParams.udpHop`. Если в URI уже
    есть obfs+password — они попадают в `udp[0].salamander` для клиентов,
    которые парсят это поле (Hiddify next, sing-box новые сборки).

    existing_query — dict уже применённых query-параметров (после мержа
    url_params override'а), из него достаём obfs/obfs-password.
    port_hop — {"ports": "20000-30000", "interval": "30"}.

    Возвращает JSON без пробелов (compact separators) — иначе URL-encode
    раздувает и часть клиентов не парсит длинные хвосты. None — если
    нет ни obfs, ни port_hop (нечего инжектить)."""
    if not port_hop:
        return None
    fm: dict = {}
    obfs_type = existing_query.get("obfs")
    obfs_pwd = existing_query.get("obfs-password")
    if obfs_type and obfs_pwd:
        fm["udp"] = [{"type": obfs_type, "settings": {"password": obfs_pwd}}]
    fm["quicParams"] = {"udpHop": dict(port_hop)}
    return json.dumps(fm, separators=(",", ":"), ensure_ascii=False)


def _client_secret(inbound: dict, email: str, fallback_uuid: str) -> str:
    """Достаёт протокол-специфичный секрет (id / password / auth) клиента из
    settings.clients[]. Для VLESS/VMess это id, для Trojan — password, для
    Hysteria — password или auth. Если не нашли — отдаём fallback_uuid."""
    settings = _parse_json_field(inbound.get("settings"))
    proto = (inbound.get("protocol") or "").lower()
    for c in settings.get("clients") or []:
        if c.get("email") != email:
            continue
        if proto in ("trojan", "shadowsocks"):
            return c.get("password") or c.get("id") or fallback_uuid
        if proto in ("hysteria", "hysteria2"):
            return c.get("password") or c.get("auth") or c.get("id") or fallback_uuid
        return c.get("id") or fallback_uuid
    return fallback_uuid


def build_vless_link(client_uuid: str, email: str, host: str, port: int,
                     inbound: dict, custom_name: str | None = None,
                     extra_params: dict | None = None) -> str:
    """vless://uuid@host:port?type=...&security=...#tag.
    flow=xtls-rprx-vision только для TCP+reality — клиент сбрасывает security
    если flow=vision стоит на WS/grpc/xhttp."""
    remark = inbound.get("remark", "").strip()
    stream = _parse_json_field(inbound.get("streamSettings"))
    network = stream.get("network", "tcp")
    security = stream.get("security") or "none"

    params: dict[str, str] = {
        "type": network,
        "security": security,
    }
    if network == "tcp" and security == "reality":
        params["flow"] = "xtls-rprx-vision"

    if security == "reality":
        reality = stream.get("realitySettings", {})
        rs = reality.get("settings", {})
        params["pbk"] = rs.get("publicKey", "")
        _fp = rs.get("fingerprint")          # fp — ТОЛЬКО если нода задала (без дефолта chrome)
        if _fp:
            params["fp"] = _fp
        sns = reality.get("serverNames", [])
        params["sni"] = sns[0] if sns else ""
        sids = reality.get("shortIds", [""])
        params["sid"] = sids[0] if sids else ""
    elif security == "tls":
        tls = stream.get("tlsSettings", {})
        params["sni"] = tls.get("serverName") or host
        _fp = tls.get("fingerprint")         # fp — ТОЛЬКО если нода задала (без дефолта chrome)
        if _fp:
            params["fp"] = _fp
        alpn = tls.get("alpn") or []
        if alpn:
            params["alpn"] = ",".join(alpn)

    if network == "xhttp":
        xhttp = stream.get("xhttpSettings", {})
        params["path"] = xhttp.get("path", "/")
        h = (xhttp.get("host") or "").strip()
        params["host"] = h or host
    elif network == "ws":
        ws = stream.get("wsSettings", {})
        params["path"] = ws.get("path", "/")
        params["host"] = ws.get("headers", {}).get("Host") or ws.get("host") or host
    elif network == "grpc":
        params["serviceName"] = stream.get("grpcSettings", {}).get("serviceName", "")
    elif network == "tcp":
        header = stream.get("tcpSettings", {}).get("header", {})
        if header.get("type") == "http":
            paths = header.get("request", {}).get("path", ["/"])
            params["path"] = paths[0] if paths else "/"

    _apply_extra(params, extra_params)
    display_name = custom_name or (remark if remark else "Server")
    return (
        f"vless://{client_uuid}@{host}:{port}"
        f"?{urllib.parse.urlencode(params)}#{urllib.parse.quote(display_name)}"
    )


def build_exit_plain_links(client_uuid: str, *, exit_id: int, exit_name: str,
                           path: str, hosts: list[tuple[str, str]],
                           xhttp_extra: dict | None = None, port: int = 443) -> list[str]:
    """Плоские vless-ссылки на КОНКРЕТНЫЙ exit через origin-мост (обход, plain-подписка).

    Одна ссылка на КАЖДЫЙ хост из `hosts` (список пар `(host, label)` — свой домен origin
    и/или CDN-фронт). Все рабочие: xhttp + **security=tls** (к nginx origin на :443 нужен
    TLS; сырой `from-cdn` инбаунд `security=none` у клиента не поднимется), `path=/exit-<id>`,
    `mode=packet-up`. Форк-параметры packet-up (padding/`uplinkHTTPMethod`/`sc*`, ДОЛЖНЫ
    совпадать с origin-инбаундом, иначе рукопожатие не сходится → нет пинга) кладём в
    query-параметр **`extra`** = URL-encoded JSON (`xhttpSettings.extra` — плоские
    query-поля клиент для xhttp игнорирует, читает их из `extra`). Имя — «<exit_name> ·
    <label>». Собираем через `build_vless_link` (синтетический клиент-facing инбаунд).
    Дедуп по хосту. Чистая (сеть/БД не трогает) — тест=бой."""
    ep: dict = {"mode": "packet-up"}
    if xhttp_extra:
        ep["extra"] = json.dumps(xhttp_extra, separators=(",", ":"), ensure_ascii=False)
    out: list[str] = []
    seen: set[str] = set()
    for host, label in hosts or []:
        h = (host or "").strip()
        if not h or h in seen:
            continue
        seen.add(h)
        synth = {
            "remark": exit_name,
            "streamSettings": json.dumps({
                "network": "xhttp",
                "security": "tls",
                "tlsSettings": {"serverName": h, "alpn": ["h2", "http/1.1"]},
                "xhttpSettings": {"path": path, "host": h},
            }),
        }
        name = f"{exit_name} · {label}" if label else exit_name
        out.append(build_vless_link(client_uuid, "", h, int(port), synth,
                                    custom_name=name, extra_params=ep))
    return out


def build_lifeline_link(client_uuid: str, email: str, server: dict, inbound: dict,
                        overrides: dict, *, default_port: int = 443) -> str | None:
    """Клиентская ссылка ВЫДЕЛЕННОГО lifeline-инбаунда: VLESS+WS+**TLS** к публичному
    nginx (:443). Сам инбаунд на ноде — ws + `security=none` за unix-сокетом, TLS
    терминирует nginx (см. `node_orchestrator._lifeline_inbound_spec`: «клиент → https://
    <домен>:443<path>»). Поэтому строить ссылку «как есть» из инбаунда НЕЛЬЗЯ: и панель
    (`/clients/links`), и ручной `_build_links` отдают `security=none` на сокет/:10007 →
    клиент показывает подписку, но НЕ коннектит (нет пинга/ТГ — боевой баг). Синтезируем
    tls-инбаунд, как `build_exit_plain_links`.

    host/port/доп-параметры уважают `inbound_host_override` (если админ задал свой домен/
    порт/url_params); по умолчанию — домен сервера + `default_port` (443, nginx-фронт).
    network!='ws' → None (не наш кейс). Чистая (сеть/БД не трогает) — тест=бой."""
    stream = _parse_json_field(inbound.get("streamSettings"))
    if (stream.get("network") or "").lower() != "ws":
        return None
    ws = stream.get("wsSettings") or {}
    path = ws.get("path") or "/"
    host, port, label = _resolve_host_port(server, inbound, overrides)
    ov = (overrides or {}).get((server.get("id"), inbound.get("id"))) or {}
    if not ov.get("port"):
        port = int(default_port)   # инбаунд слушает сокет/:10007 — наружу nginx :443
    host_hdr = (ws.get("headers") or {}).get("Host") or host
    synth = {
        "remark": (inbound.get("remark") or "lifeline"),
        "streamSettings": json.dumps({
            "network": "ws",
            "security": "tls",
            "tlsSettings": {"serverName": host, "alpn": ["http/1.1"]},
            "wsSettings": {"path": path, "headers": {"Host": host_hdr}},
        }),
    }
    extra = dict(ov.get("url_params") or {})
    return build_vless_link(
        client_uuid, email, host, int(port), synth,
        custom_name=label or (inbound.get("remark") or "lifeline"),
        extra_params=extra or None)


def build_trojan_link(password: str, email: str, host: str, port: int,
                      inbound: dict, custom_name: str | None = None,
                      extra_params: dict | None = None) -> str:
    """trojan://password@host:port?security=...&type=...#tag"""
    remark = inbound.get("remark", "").strip()
    stream = _parse_json_field(inbound.get("streamSettings"))
    network = stream.get("network", "tcp")
    security = stream.get("security") or "none"

    params: dict[str, str] = {"type": network, "security": security}

    if security == "reality":
        reality = stream.get("realitySettings", {})
        rs = reality.get("settings", {})
        params["pbk"] = rs.get("publicKey", "")
        _fp = rs.get("fingerprint")          # fp — ТОЛЬКО если нода задала (без дефолта chrome)
        if _fp:
            params["fp"] = _fp
        sns = reality.get("serverNames", [])
        params["sni"] = sns[0] if sns else ""
        sids = reality.get("shortIds", [""])
        params["sid"] = sids[0] if sids else ""
    elif security == "tls":
        tls = stream.get("tlsSettings", {})
        params["sni"] = tls.get("serverName") or host
        _fp = tls.get("fingerprint")         # fp — ТОЛЬКО если нода задала (без дефолта chrome)
        if _fp:
            params["fp"] = _fp
        alpn = tls.get("alpn") or []
        if alpn:
            params["alpn"] = ",".join(alpn)

    if network == "ws":
        ws = stream.get("wsSettings", {})
        params["path"] = ws.get("path", "/")
        params["host"] = ws.get("headers", {}).get("Host") or ws.get("host") or host
    elif network == "grpc":
        params["serviceName"] = stream.get("grpcSettings", {}).get("serviceName", "")

    _apply_extra(params, extra_params)
    pwd_enc = urllib.parse.quote(password, safe="")
    display_name = custom_name or (remark if remark else "Server")
    return (
        f"trojan://{pwd_enc}@{host}:{port}"
        f"?{urllib.parse.urlencode(params)}#{urllib.parse.quote(display_name)}"
    )


def build_hysteria2_link(password: str, email: str, host: str, port: int,
                         inbound: dict, custom_name: str | None = None,
                         extra_params: dict | None = None,
                         port_hop_data: dict | None = None) -> str:
    """hysteria2://password@host:port/?sni=...&alpn=...&insecure=0#tag.

    port_hop_data — 8.2 v2 сырой port hopping ({ports, interval}) для сборки
    `fm=<url_encoded_json>`. Только legacy-путь (для v3.2 fm инжектится в
    _apply_override_to_urls поверх ссылки от панели)."""
    remark = inbound.get("remark", "").strip()
    stream = _parse_json_field(inbound.get("streamSettings"))
    tls = stream.get("tlsSettings") or {}
    hsettings = stream.get("hysteriaSettings") or {}

    params: dict[str, str] = {}
    sni = tls.get("serverName")
    if sni:
        params["sni"] = sni
    if tls.get("allowInsecure"):
        params["insecure"] = "1"
    alpn = tls.get("alpn") or []
    if alpn:
        params["alpn"] = ",".join(alpn)

    # Obfs (если настроен)
    obfs = hsettings.get("obfs") or stream.get("obfs")
    if isinstance(obfs, dict):
        if obfs.get("type"):
            params["obfs"] = obfs["type"]
        if obfs.get("password"):
            params["obfs-password"] = obfs["password"]

    _apply_extra(params, extra_params)

    # 8.2 v2: `fm` собираем после _apply_extra — так obfs из url_params override'а
    # (если админ переопределил) тоже попадёт в `udp[].salamander`.
    if port_hop_data:
        fm_json = _build_fm_json(params, port_hop_data)
        if fm_json is not None:
            params["fm"] = fm_json

    pwd_enc = urllib.parse.quote(password, safe="")
    display_name = custom_name or (remark if remark else "Server")
    qs = f"?{urllib.parse.urlencode(params)}" if params else ""
    return (
        f"hysteria2://{pwd_enc}@{host}:{port}/{qs}#{urllib.parse.quote(display_name)}"
    )


def _hysteria_version(inbound: dict) -> int:
    stream = _parse_json_field(inbound.get("streamSettings"))
    hs = stream.get("hysteriaSettings") or {}
    try:
        return int(hs.get("version", 1) or 1)
    except (TypeError, ValueError):
        return 1


def _build_link_for_inbound(client_uuid: str, email: str, host: str, port: int,
                            inbound: dict, label: str | None,
                            extra_params: dict | None,
                            port_hop_data: dict | None = None) -> str | None:
    """Диспатч по inbound.protocol на нужный билдер URL. Возвращает None для
    неподдерживаемых протоколов (socks/http/wireguard/dokodemo/tunnel и т.п.).

    port_hop_data — 8.2 v2 сырой port hopping ({ports, interval}); только для
    hysteria2, для остальных билдеров игнорируется."""
    proto = (inbound.get("protocol") or "").lower()
    secret = _client_secret(inbound, email, client_uuid)

    if proto == "vless":
        return build_vless_link(secret, email, host, port, inbound, label, extra_params)
    if proto == "trojan":
        return build_trojan_link(secret, email, host, port, inbound, label, extra_params)
    if proto in ("hysteria2", "hy2"):
        return build_hysteria2_link(secret, email, host, port, inbound, label,
                                    extra_params, port_hop_data=port_hop_data)
    if proto == "hysteria":
        # v2 → hysteria2://, v1 пока не поддерживаем (формат сильно отличается)
        if _hysteria_version(inbound) >= 2:
            return build_hysteria2_link(secret, email, host, port, inbound, label,
                                        extra_params, port_hop_data=port_hop_data)
        log.warning("Hysteria v1 пока не поддерживается, inbound=%s", inbound.get("id"))
        return None
    log.warning("Протокол %s не поддерживается для генерации URL, inbound=%s",
                proto, inbound.get("id"))
    return None


# Плейсхолдеры для АДМИН-ПОКАЗА конфигурации инбаунда: реальный ключ/пароль клиента
# системный (подставляется из устройства), в карточке его не показываем/не правим.
_PREVIEW_UUID = "00000000-0000-0000-0000-000000000000"
_PREVIEW_SECRET_LABEL = "<ключ устройства подставляется автоматически>"


def render_inbound_client_outbound(server: dict, inbound: dict,
                                   overrides: dict, *,
                                   with_override: bool = True) -> dict | None:
    """Полный КЛИЕНТСКИЙ proxy-outbound, который этот инбаунд отдаёт в JSON-подписке
    — для показа и правки в админке (карточка «Конфигурация подключения»). Тот же
    outbound, что попадает в контейнер /sub (тот же streamSettings/keepalive), но БЕЗ
    контейнерного boilerplate (dns/policy/routing/socks-инбаунды/observatory/balancer),
    который единый на всю подписку и правится отдельно.

    overrides — карта из `inbound_overrides_store.get_map()` (host/port/url_params/
    client_stream_json). with_override=True → показываем ИТОГ (с применённой правкой
    инбаунда, если она сохранена) = «что реально уйдёт клиенту»; False → чистый
    дефолт из ноды (для кнопки «Сбросить»). uuid/пароль — плейсхолдер (ключ берётся
    из устройства). Неподдерживаемый протокол (socks/dokodemo/wireguard/…) → None.
    Чистая (сеть/БД не трогает) — тест=бой."""
    from panel import xray_json
    try:
        host, port, label = _resolve_host_port(server, inbound, overrides)
    except Exception:                                   # noqa: BLE001 — показ fail-soft
        return None
    ov = (overrides or {}).get((server.get("id"), inbound.get("id"))) or {}
    extra = {str(k): _param_to_str(v)
             for k, v in (ov.get("url_params") or {}).items()
             if not isinstance(v, dict | list)}
    if with_override:
        ss_ov = _effective_client_stream(ov, inbound)
        if ss_ov:
            try:
                import base64 as _b64
                blob = json.dumps(ss_ov, separators=(",", ":"), ensure_ascii=False)
                extra[_SIHASTREAM_PARAM] = _b64.urlsafe_b64encode(
                    blob.encode("utf-8")).decode("ascii")
            except Exception:                           # noqa: BLE001 — fail-soft
                pass
    uri = _build_link_for_inbound(
        _PREVIEW_UUID, "preview", host, int(port or 443), inbound,
        label or (inbound.get("remark") or "proxy"), extra or None)
    if not uri:
        return None
    ob = xray_json.uri_to_outbound(uri, tag=(inbound.get("remark") or "proxy"))
    if not isinstance(ob, dict):
        return None
    # Секрет → плейсхолдер (vless: settings.vnext[].users[].id; trojan: servers[].password).
    try:
        ob["settings"]["vnext"][0]["users"][0]["id"] = _PREVIEW_SECRET_LABEL
    except (KeyError, IndexError, TypeError):
        pass
    try:
        for srv in ob.get("settings", {}).get("servers", []):
            if isinstance(srv, dict) and "password" in srv:
                srv["password"] = _PREVIEW_SECRET_LABEL
    except (KeyError, TypeError):
        pass
    return ob


def _build_links(client_uuid: str, email: str, server: dict,
                 eligible: list[dict], overrides: dict) -> list[str]:
    """Fallback для legacy-панелей (< v3.2), у которых нет /clients/links/{email}.
    На v3.2+ используется _apply_overrides_to_links поверх ссылок от панели."""
    out: list[str] = []
    for inb in eligible:
        host, port, label = _resolve_host_port(server, inb, overrides)
        ov = overrides.get((server.get("id"), inb.get("id"))) or {}
        extra = dict(ov.get("url_params") or {})
        # 8.2 v2: port hopping идёт в `fm=<JSON>` через _build_link_for_inbound
        # → build_hysteria2_link. Для не-hysteria протоколов port_hop_data
        # игнорируется билдером.
        proto = (inb.get("protocol") or "").lower()
        port_hop_data = None
        if proto in _HYSTERIA_PROTOCOLS:
            port_hop_data = ov.get("port_hop") or None
        if port_hop_data:
            # Два профиля Hysteria: прямой :port (провод) + хоппинг (мобила).
            base = label or (inb.get("remark") or "").strip() or "Server"
            for pd, suffix in ((None, " (443)"), (port_hop_data, " (hop)")):
                lnk = _build_link_for_inbound(
                    client_uuid, email, host, port, inb, base + suffix,
                    extra_params=extra or None, port_hop_data=pd,
                )
                if lnk:
                    out.append(lnk)
            continue
        link = _build_link_for_inbound(
            client_uuid, email, host, port, inb, label,
            extra_params=extra or None,
            port_hop_data=port_hop_data,
        )
        if link:
            out.append(link)
    return out


# inbound.protocol → возможные scheme URL'а от панели
_PROTOCOL_TO_SCHEMES = {
    "vless":       ("vless",),
    "vmess":       ("vmess",),
    "trojan":      ("trojan",),
    "shadowsocks": ("ss",),
    "hysteria":    ("hysteria2", "hy2"),   # 3x-ui v2 отдаёт hysteria2://
    "hysteria2":   ("hysteria2", "hy2"),
}

# 8.2: где применим port hopping (mport / hop_interval).
_HYSTERIA_PROTOCOLS = {"hysteria", "hysteria2", "hy2"}   # inbound.protocol
_HYSTERIA_SCHEMES = {"hysteria2", "hy2"}                 # scheme URL'а
# Приватный URI-параметр с клиентской правкой инбаунда (полный streamSettings).
# ДЕРЖАТЬ синхронно с panel/xray_json._SIHASTREAM_PARAM (тест их сверяет).
# _stream_settings декодит и применяет ВЕРБАТИМ, в итоговый конфиг не попадает.
_SIHASTREAM_PARAM = "_sihastream"


def _inbound_stream_override(raw) -> dict:
    """Сохранённая клиентская правка инбаунда (`client_stream_json`, JSON-строка |
    dict) → полный streamSettings-оверрайд для `_sihastream`. Принимает как полный
    outbound (берём его `streamSettings`), так и голый streamSettings (должен иметь
    ключ `network`). Пусто/битьё/не-наш-формат → {}. Одна точка истины: ею же
    валидирует и извлекает save-эндпоинт (тест=бой). Чистая."""
    if isinstance(raw, str):
        if not raw.strip():
            return {}
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return {}
    if not isinstance(raw, dict) or not raw:
        return {}
    if isinstance(raw.get("streamSettings"), dict):   # дали полный outbound
        raw = raw["streamSettings"]
    if not isinstance(raw, dict) or "network" not in raw:
        return {}
    return raw


def _override_transport_matches(ss_ov: dict, inbound: dict) -> bool:
    """Правка инбаунда (`client_stream_json`) ПРИВЯЗАНА К ТИПУ ТРАНСПОРТА: применяем её
    ТОЛЬКО если `network` ЖИВОГО инбаунда совпадает с тем, под который правка сохранена.
    Иначе при смене ноды в карточке сервера (был xHTTP → стал hysteria/WS) старая правка
    налезала на ЧУЖОЙ транспорт. `network` в правке гарантирован `_inbound_stream_override`.
    ⚠️ security НЕ сверяем: у xHTTP/WS за nginx нода-инбаунд security=none, а клиентская
    правка security=tls (externalProxy/forceTls) — это ШТАТНОЕ расхождение, не смена
    транспорта. Пустой network у живого инбаунда (не распарсился) или у правки (легаси) →
    применяем как раньше. Чистая (тест=бой)."""
    saved_net = str(ss_ov.get("network") or "").strip().lower()
    if not saved_net:
        return True
    live_net = str((_parse_json_field(inbound.get("streamSettings")) or {})
                   .get("network") or "").strip().lower()
    return (not live_net) or saved_net == live_net


# Карта правок ШАБЛОНОВ {tpl_id: client_stream_json} для текущей сборки /sub — через
# contextvar (без протаскивания через 6 сигнатур, как _PANEL_TIMEOUT_OVERRIDE). Ставится
# в точке входа сборки (_set_template_cs_ctx), читается в _effective_client_stream.
_TEMPLATE_CS_MAP: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "xray_template_cs_map", default=None)


async def _set_template_cs_ctx() -> None:
    """Загрузить карту правок шаблонов и положить в contextvar на текущую сборку /sub. За
    флагом SUB_TEMPLATE_CLIENT_STREAM_ENABLED; off/сбой → пусто → легаси (manual-only)."""
    from core import config, db          # локальные импорты — как по всему модулю (без цикла)
    if not config.SUB_TEMPLATE_CLIENT_STREAM_ENABLED:
        _TEMPLATE_CS_MAP.set({})
        return
    try:
        from stores import conn_templates as _ct
        pool = await db.get_pool()
        async with pool.acquire() as c:
            _TEMPLATE_CS_MAP.set(await _ct.client_stream_map(c))
    except Exception as e:                              # noqa: BLE001 — fail-soft
        log.debug("template client-stream map load failed: %s", e)
        _TEMPLATE_CS_MAP.set({})


def _effective_client_stream(ov: dict, inbound: dict) -> dict:
    """Итоговая клиентская правка streamSettings инбаунда (распарсенный override или {}).
    Резолв источника — conn_templates.resolve_client_stream: manual пер-инбаунд / правка
    ШАБЛОНА по маркеру @tpl / нода-дефолт. Правку ШАБЛОНА матчим по @tpl (однозначно,
    транспорт = транспорт шаблона) → гейт транспорта НЕ нужен; РУЧНУЮ пер-инбаунд правку
    гейтим по транспорту (защита при смене ноды). Чистая относительно contextvar-карты."""
    from stores import conn_templates as _ct
    tpl_id = _ct.template_id_from_remark(str(inbound.get("remark") or ""))
    tpl_cs = (_TEMPLATE_CS_MAP.get() or {}).get(tpl_id) if tpl_id is not None else None
    mode = str(ov.get("client_stream_mode") or "").strip().lower()
    inb_cs = (ov.get("client_stream_json") or "").strip() or None
    eff = _ct.resolve_client_stream(mode, inb_cs, tpl_cs, tpl_id is not None)
    if not eff:
        return {}
    ss_ov = _inbound_stream_override(eff)
    if not ss_ov:
        return {}
    # Ручная правка (manual или легаси-NULL со своим JSON) → гейт транспорта; шаблонная — нет.
    is_manual = (mode == "manual") or (mode == "" and inb_cs is not None)
    if is_manual and not _override_transport_matches(ss_ov, inbound):
        return {}
    return ss_ov


def _index_inbounds(inbounds: list[dict]) -> dict[tuple[int, str], list[dict]]:
    """{(port, url_scheme): [inbound, ...]}. Раньше индексировали только по
    port — но VLESS на TCP:443 и HYSTERIA на UDP:443 это разные inbound'ы с
    одним портом, и матчинг по одному порту тащил override первого на оба
    URL'а (отсюда «allowInsecure появился везде»). Сейчас разделяем по
    протоколу URL.

    Дополнительно индексируем по портам streamSettings.externalProxy[].port —
    панель в URL подставляет именно их (host:port от внешнего прокси), а не
    listen-порт самого inbound'а. Без этого override на inbound с externalProxy
    не применялся.

    REG-051: возвращаем **список** кандидатов (был dict[key]=inb с setdefault,
    из-за чего второй inbound на том же (port, scheme) молча пропадал — типичный
    случай VLESS+TCP+Reality и VLESS+gRPC на 443, override для gRPC не применялся
    никогда). Дизамбигуация — по URL'ному `type=` (network) в
    `_pick_inbound_by_url`."""
    out: dict[tuple[int, str], list[dict]] = {}
    def _add(port_int: int, scheme: str, inb: dict) -> None:
        lst = out.setdefault((port_int, scheme), [])
        if inb not in lst:
            lst.append(inb)

    for inb in inbounds:
        proto = (inb.get("protocol") or "").lower()
        schemes = _PROTOCOL_TO_SCHEMES.get(proto, ())
        if not schemes:
            continue
        port = inb.get("port")
        if port:
            for scheme in schemes:
                _add(int(port), scheme, inb)
        stream = _parse_json_field(inb.get("streamSettings"))
        for ext in (stream.get("externalProxy") or []):
            ep_port = ext.get("port")
            if not ep_port:
                continue
            try:
                ep_port_int = int(ep_port)
            except (TypeError, ValueError):
                continue
            for scheme in schemes:
                _add(ep_port_int, scheme, inb)
    return out


def _pick_inbound_by_url(candidates: list[dict], parsed) -> dict | None:
    """REG-051 / REG-058: из списка кандидатов на (port, scheme) выбирает
    inbound по URL'ному `type=` (grpc / tcp / ws / kcp / http / quic).
    - 1 кандидат → он и есть (backward compat).
    - >1 и type= задан → берём тот, у которого `streamSettings.network`
      совпадает.
    - >1 и type= не задан → 'tcp' по спеке V2Ray (VLESS/VMESS/Trojan default).
    - Никого не подошло → первый (компромисс: лучше промахнуться, чем оставить
      URL без override) + WARN в лог.

    REG-058: сеть теперь читается ИЗ `streamSettings.network`, а не с
    верхнего уровня inbound. 3x-ui хранит network внутри streamSettings —
    на верхнем уровне поля нет. Раньше `inb.get("network")` всегда возвращал
    None → `(None or "tcp")` → все кандидаты «tcp» → matcher всегда мимо
    для gRPC/WS/etc и падал в fallback candidates[0] (обычно
    VLESS+TCP+Reality — он идёт первым). Итог: DB-override для VLESS+gRPC
    (и любой другой не-TCP сеть на общем порту с TCP-инбаундом) не
    применялся никогда — юзер видел `source=db-override` только когда
    matcher случайно совпал с TCP-Reality."""
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    query_params = dict(urllib.parse.parse_qsl(parsed.query))
    url_net = (query_params.get("type") or "tcp").lower()
    for inb in candidates:
        stream = _parse_json_field(inb.get("streamSettings"))
        inb_net = (stream.get("network") or "tcp").lower()
        if inb_net == url_net:
            return inb
    # Для WARN покажем какие сети реально были у кандидатов — чтобы если
    # ещё раз промахнёмся, было видно почему.
    nets = [
        (inb.get("id"), inb.get("remark"),
         _parse_json_field(inb.get("streamSettings")).get("network"))
        for inb in candidates
    ]
    log.warning(
        "Неоднозначный inbound-матч: %d кандидатов на (port=%s, scheme=%s), "
        "URL type=%r, streamSettings.network кандидатов = %s — беру первый (%s)",
        len(candidates), parsed.port, parsed.scheme, url_net, nets,
        candidates[0].get("remark") or candidates[0].get("id"),
    )
    return candidates[0]


def _normalize_url(url: str, inbound: dict) -> str:
    """Санитарит URL от панели под особенности транспорта.

    1. flow=xtls-rprx-vision корректен ТОЛЬКО для VLESS+TCP+reality:
       - на vless+tcp+reality ДОБАВЛЯЕМ, если панель не подставила
         (мы перестали слать flow в client payload, чтобы не блокировать
         автогенерацию password/auth, поэтому панель сама flow в URL не
         кладёт — клиент без vision на reality+TCP не работает).
       - на vless+ws/grpc/xhttp УБИРАЕМ, если панель всё-таки подставила
         (с flow=vision клиент сбрасывает security в none).

    2. spx (spiderX) для reality: панель в URL подставляет «/<random_id>»
       (видимо, склеивает settings.spiderX + shortId), хотя в UI указан «/».
       Стандарт reality — spiderX="/", который и матчится между клиентом и
       сервером. Нормализуем к "/". Кастомное значение — через URL-патч
       {"spx": "ваше_значение"}.
    """
    if not url.startswith("vless://"):
        return url
    try:
        parsed = urllib.parse.urlparse(url)
    except (ValueError, AttributeError):
        return url
    stream = _parse_json_field(inbound.get("streamSettings"))
    network = stream.get("network")
    security = stream.get("security")
    params = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    changed = False

    is_reality_tcp = network == "tcp" and security == "reality"
    if is_reality_tcp:
        if params.get("flow") != "xtls-rprx-vision":
            params["flow"] = "xtls-rprx-vision"
            changed = True
    else:
        if "flow" in params:
            params.pop("flow", None)
            changed = True

    if security == "reality":
        spx = params.get("spx", "")
        if spx and spx != "/":
            params["spx"] = "/"
            changed = True

    if changed:
        return urllib.parse.urlunparse(
            parsed._replace(query=urllib.parse.urlencode(params))
        )
    return url


def _apply_override_to_urls(url: str, server: dict,
                            inbounds_by_key: dict[tuple[int, str], list[dict]],
                            overrides_map: dict[tuple[int, int], dict],
                            apply_client_stream: bool = False,
                            plain_client_stream: bool = False) -> list[str]:
    """Берёт URL из встроенной подписки панели, санитарит и при наличии
    override для матчящегося inbound'а — меняет host и мерджит url_params.

    Возвращает СПИСОК ссылок: обычно одну, но для Hysteria2 с настроенным
    port hopping — ДВЕ (два профиля): «прямой :port» (для проводного, где
    провайдер режет высокие UDP-порты) и «хоппинг» (для мобильного, где
    оператор режет UDP-443). Клиент выбирает подходящий."""
    try:
        parsed = urllib.parse.urlparse(url)
        url_port = parsed.port
        scheme = parsed.scheme.lower()
    except (ValueError, AttributeError):
        return [url]
    if url_port is None or not scheme:
        return [url]
    candidates = inbounds_by_key.get((url_port, scheme)) or []
    inbound = _pick_inbound_by_url(candidates, parsed)
    if not inbound:
        log.info("URL без матча на inbound: scheme=%s port=%s server=%s",
                 scheme, url_port, server.get("name"))
        return [url]

    # Санитарим URL под особенности inbound'а
    url = _normalize_url(url, inbound)
    parsed = urllib.parse.urlparse(url)

    ov = overrides_map.get((server.get("id"), inbound.get("id"))) or {}

    # Приоритет резолва host/port:
    #   1. DB-override (Inbounds tab → домены) — самый явный, per-inbound.
    #   2. inbound.streamSettings.externalProxy[0] из панели 3x-ui — REG-052,
    #      выравниваем поведение по протоколам (панель подставляет externalProxy
    #      в URL для VLESS/VMESS/Trojan, но игнорирует для Hysteria2).
    #   3. server.client_host, а если он пуст — server.host. Матчит легаси
    #      _resolve_host_port и UI-подсказку «Домен для клиентов (оставь пустым,
    #      чтобы использовать IP)». Введено в REG-053 (только client_host);
    #      REG-054 добавил fallback на host — раньше пустой client_host
    #      прокидывал URL без изменений, и Hysteria2 без externalProxy уходила
    #      с raw IP от панели.
    #   4. URL от панели как есть.
    forced_host = ov.get("host")
    forced_port = ov.get("port")
    host_source = "db-override" if forced_host else None
    if not forced_host:
        stream = _parse_json_field(inbound.get("streamSettings"))
        ext = stream.get("externalProxy") or []
        if ext and ext[0].get("dest"):
            forced_host = ext[0]["dest"]
            forced_port = forced_port or ext[0].get("port")
            host_source = "externalProxy"
    if not forced_host:
        # REG-054: server.client_host, иначе server.host — как в легаси-пути.
        ch = (server.get("client_host") or "").strip()
        if not ch:
            ch = (server.get("host") or "").strip()
            src = "server.host"
        else:
            src = "server.client_host"
        if ch:
            forced_host = ch
            host_source = src

    netloc = parsed.netloc
    if forced_host:
        userinfo = ""
        if "@" in netloc:
            userinfo = netloc.split("@", 1)[0] + "@"
        new_port = forced_port or url_port
        netloc = f"{userinfo}{forced_host}:{new_port}"

    # url_params override (плоские ключи; nested игнорим). fm/hopping добавляем
    # отдельно ниже, чтобы уметь отдать ДВА профиля Hysteria.
    base_patch = {str(k): _param_to_str(v)
                  for k, v in (ov.get("url_params") or {}).items()
                  if not isinstance(v, dict | list)}

    # PLAIN-подписка (SUB_PLAIN_CLIENT_STREAM_ENABLED): клиентская правка инбаунда
    # (`client_stream_json`) в query ПАНЕЛЬНОЙ ссылки — fp/alpn/spx/mode + xhttp `extra`
    # ВЕРБАТИМ. Идентичность ноды (host/path/sni) НЕ трогаем (остаётся из панели). В JSON
    # это делает приватный `_sihastream` (ниже, apply_client_stream); для plain так нельзя —
    # обычный клиент его игнорит. Итог: plain = тот же клиентский конфиг, что и JSON. Нет
    # правки / флаг off (plain_client_stream=False) → base_patch не меняется → ссылка прежняя.
    if plain_client_stream:
        ss_ov = _effective_client_stream(ov, inbound)
        if ss_ov:
            from panel import xray_json as _xj
            q = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
            base_patch.update(_xj.client_stream_url_patch(
                q.get("type", ""), q.get("security", ""), ss_ov))

    # Клиентская правка инбаунда (только JSON-путь): владелец задал в админке ПОЛНЫЙ
    # streamSettings этого инбаунда (`client_stream_json`). Он едет в URI приватным
    # `_sihastream` (b64 JSON), который _stream_settings применяет ВЕРБАТИМ поверх
    # вычисленного (идентичность ноды — host/path/sni — сохраняется); в сам конфиг
    # он НЕ попадает. apply_client_stream=True шлёт лишь JSON-путь при
    # SUB_INBOUND_CLIENT_STREAM_ENABLED; провижн/plain зовут БЕЗ него → паритет.
    # Нет правки у инбаунда → ничего не добавляем (выдача прежняя).
    if apply_client_stream:
        ss_ov = _effective_client_stream(ov, inbound)
        if ss_ov:
            try:
                import base64 as _b64
                blob = json.dumps(ss_ov, separators=(",", ":"), ensure_ascii=False)
                base_patch[_SIHASTREAM_PARAM] = _b64.urlsafe_b64encode(
                    blob.encode("utf-8")).decode("ascii")
            except Exception as e:                        # noqa: BLE001 — fail-soft
                log.debug("inbound client-stream inject srv=%s inb=%s: %s",
                          server.get("id"), inbound.get("id"), e)

    def _mk_query(extra: dict[str, str]) -> str:
        params = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        params.update(base_patch)
        params.update(extra)
        return urllib.parse.urlencode(params) if params else ""

    # 8.2 v2: port hopping — только для hysteria2, одним URL-encoded JSON под
    # ключом `fm` (см. `_build_fm_json`, `quicParams.udpHop`).
    port_hop = (ov.get("port_hop") or {}) if scheme in _HYSTERIA_SCHEMES else {}

    # ── Обычный случай: одна ссылка (не hysteria или без хоппинга) ──
    if not port_hop:
        query = _mk_query({})
        if netloc == parsed.netloc and query == parsed.query:
            return [url]
        log.info("Override применён: server=%s inbound_id=%s remark=%r scheme=%s "
                 "host=%s (source=%s) patch=%s port_hop=no",
                 server.get("name"), inbound.get("id"), inbound.get("remark"),
                 scheme, forced_host or "unchanged", host_source or "url-as-is",
                 ov.get("url_params") or "no-patch")
        return [urllib.parse.urlunparse(parsed._replace(netloc=netloc, query=query))]

    # ── Hysteria + хоппинг: ДВА профиля (прямой :port + хоппинг) ──
    # obfs остаётся в query-параметрах у обоих; отличаются только `fm.udpHop`.
    existing = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    existing.update(base_patch)
    fm_json = _build_fm_json(existing, port_hop)   # udp[salamander] + quicParams.udpHop

    def _variant(extra: dict[str, str], suffix: str) -> str:
        frag = urllib.parse.quote(urllib.parse.unquote(parsed.fragment) + suffix)
        return urllib.parse.urlunparse(
            parsed._replace(netloc=netloc, query=_mk_query(extra), fragment=frag))

    direct = _variant({}, " (443)")                       # без fm → без хоппинга
    hop = _variant({"fm": fm_json} if fm_json else {}, " (hop)")
    log.info("Override применён (2 профиля Hysteria): server=%s inbound_id=%s "
             "remark=%r host=%s (source=%s) port_hop=%s",
             server.get("name"), inbound.get("id"), inbound.get("remark"),
             forced_host or "unchanged", host_source or "url-as-is",
             port_hop.get("ports"))
    return [direct, hop]


def _apply_overrides_to_links(links: list[str], server: dict,
                              inbounds: list[dict],
                              overrides_map: dict[tuple[int, int], dict],
                              apply_client_stream: bool = False,
                              plain_client_stream: bool = False) -> list[str]:
    """Применяет _apply_override_to_urls ко всем URL'ам пачки от панели.
    Одна входная ссылка может дать несколько выходных (Hysteria2 с хоппингом
    → два профиля), поэтому результаты разворачиваем в плоский список.
    `apply_client_stream` (правка инбаунда через `_sihastream`) — только JSON-путь;
    `plain_client_stream` (та же правка, но в query vless-ссылки) — только plain-путь
    (SUB_PLAIN_CLIENT_STREAM_ENABLED). Взаимоисключающи; оба False → не трогаем."""
    if not links:
        return links
    by_key = _index_inbounds(inbounds)
    out: list[str] = []
    for u in links:
        out.extend(_apply_override_to_urls(u, server, by_key, overrides_map,
                                           apply_client_stream, plain_client_stream))
    return out


# ────────────── Публичный API (оркестрация по серверам) ──────────────
async def add_client_to_all_servers(client_uuid: str, email: str,
                                    tariff: str = "Standard",
                                    servers_filter: set[int] | None = None,
                                    limits: dict | None = None,
                                    bypass_assigned_exits: set[int] | None = None,
                                    ) -> tuple[list[str], list[int]]:
    """Регистрирует клиента на каждом активном сервере параллельно и
    возвращает (vless-ссылки, server_id с которых упало). Sprint 4.A.2:
    asyncio.gather по серверам — суммарное время = max per-server,
    не sum. На 3 серверах с одним сломанным было ~25s, стало ~5s.

    bypass_assigned_exits — обход: exit-серверы (non-origin), закреплённые за
    устройством. Если задан, на ORIGIN-ноде клиент привязывается НЕ ко всем
    from-cdn входам, а только к размеченным '| #<exit_id>', чей exit попал в
    авто-дубли (exit ∈ assigned) + одна СВОБОДА — тот же набор, что отдаёт /sub
    (`get_origin_exit_links`). Иначе новый клиент висел на ВСЕХ входах origin
    (включая «тест»-инбаунды). Fail-soft: None / origin без маркеров → как раньше
    (все eligible). Обычных (exit) нод НЕ касается."""
    from core import config as _cfg
    plain_cs = bool(_cfg.SUB_PLAIN_CLIENT_STREAM_ENABLED)   # правка инбаунда → plain vless
    overrides = await get_overrides_map()
    await _set_template_cs_ctx()        # карта правок шаблонов (@tpl) → contextvar на сборку
    servers = await get_active_servers()
    if servers_filter:
        servers = [s for s in servers if s["id"] in servers_filter]

    client = await http_client.get_xray_client()
    async def _process_one(server: dict) -> tuple[list[str], int | None]:
        """Returns (links_for_this_server, failed_server_id|None)."""
        base_url = _base_url(server)
        auth = await get_auth_kwargs(client, server)
        if not auth:
            log.warning("Пропускаю %s — нет авторизации", server["name"])
            assignment_failure(server, "add", "auth")
            return [], server["id"]
        try:
            mode = await _detect_mode(client, base_url, auth, server)
            version = await _detect_panel_version(client, base_url, auth, server)
            inbounds = await _fetch_inbounds(client, base_url, auth, server["name"])
            eligible = _eligible_inbounds(inbounds, tariff)
            if not eligible:
                return [], None
            # Обход: на origin-ноде оставить клиента ТОЛЬКО на нужных exit-входах
            # (авто-дубли assigned-exit'ов + одна СВОБОДА), а не на всех from-cdn
            # (включая «тест»-инбаунды без маркера «| #id»). Тот же набор, что /sub.
            # ⚠️ Фильтр зовём ВСЕГДА на origin (не только при заданном bypass_assigned_exits):
            # путь с None раньше ПРОПУСКАЛ фильтр → клиент висел на ВСЕХ входах origin, вкл.
            # «тест» (боевой баг окт-2026, налезало по 90+ клиентов на тест-инбаунды). None →
            # set() (нет авто-дублей → оставляем одну СВОБОДУ, НЕ тест). Fail-soft: нет
            # размеченных exit-входов (обычный/прямой origin) → keep=None → eligible как есть.
            if server.get("is_origin"):
                eligible = _filter_origin_eligible(eligible, bypass_assigned_exits or set())
                if not eligible:
                    return [], None
            server_limits = _limits_for_server(limits, bool(server.get("is_origin")))
            if mode == MODE_V32:
                ok, err = await _v32_sync_attachments(
                    client, base_url, auth, email,
                    [inb["id"] for inb in eligible],
                    client_uuid=client_uuid,
                    eligible_inbounds=eligible,
                    version=version,
                    limits=server_limits,
                )
                if not ok:
                    assignment_failure(server, "add", "attachments")
                    await log_error(
                        "Не удалось зарегистрировать клиента (v3.2)",
                        source="xray_api", server_name=server.get("name"),
                        level="warning", details=err,
                        context=_sync_err_context(server, email, version, err),
                    )
                    return [], server["id"]
                if err.startswith("flow-sync-failed:"):
                    assignment_failure(server, "add", "flow")
                    # attach прошёл — не роняем ноду из-за косметического сбоя flow.
                    await log_error(
                        "Flow не синхронизирован (привязки применены, ссылки отданы)",
                        source="xray_api", server_name=server.get("name"),
                        level="warning", details=err,
                        context=_sync_err_context(server, email, version, err),
                    )
                panel_links, link_err = await _v32_get_links(client, base_url, auth, email)
                if link_err:
                    assignment_failure(server, "add", "links")
                    _note_link_failure(server, email, link_err)
                return _apply_overrides_to_links(
                    panel_links, server, inbounds, overrides,
                    plain_client_stream=plain_cs,
                ), None
            else:
                # legacy: по одному на каждый inbound, email с суффиксом.
                fails: list[str] = []
                for inb in eligible:
                    e = _legacy_email(email, inb["id"])
                    ok, err = await _legacy_add(
                        client, base_url, auth, inb["id"], client_uuid, e,
                    )
                    if not ok:
                        fails.append(f"inbound={inb['id']}: {err}")
                if fails:
                    assignment_failure(server, "add", "inbounds")
                    await log_error(
                        "Часть addClient'ов не удалась (legacy)",
                        source="xray_api", server_name=server.get("name"),
                        level="warning", details="; ".join(fails[:5]),
                    )
                inbounds_fresh = await _fetch_inbounds(client, base_url, auth, server["name"])
                fresh_ids = {inb["id"] for inb in eligible}
                eligible_fresh = [inb for inb in inbounds_fresh if inb.get("id") in fresh_ids]
                return _build_links(
                    client_uuid, email, server,
                    eligible_fresh or eligible, overrides,
                ), None
        except Exception as e:
            assignment_failure(server, "add", type(e).__name__)
            log.error("Ошибка Xray на %s: %s", server["name"], e)
            await log_error(
                "Ошибка при добавлении клиента",
                source="xray_api", server_name=server.get("name"),
                level="error", details=f"{type(e).__name__}: {e}",
            )
            return [], server["id"]

    if _assignment.get() is not None:
        results = await assignment_gather(servers, _process_one, "add", lambda s: ([], s["id"]))
    else:
        results = await asyncio.gather(*[_process_one(s) for s in servers], return_exceptions=False)
    gathered: list[str] = []
    failed_ids: list[int] = []
    for links_part, fail_id in results:
        gathered.extend(links_part)
        if fail_id is not None:
            failed_ids.append(fail_id)

    log.info("Собрано ссылок: %s, упало серверов: %s", len(gathered), len(failed_ids))
    return gathered, failed_ids


async def remove_client_from_all_servers(client_uuid: str) -> None:
    """Удаляет клиентов с указанным UUID со всех серверов. Используется для
    legacy-режима и обратной совместимости с прежней моделью «один клиент
    на устройство». В новой shared-client модели предпочтительнее
    remove_client_by_email."""
    servers = await get_active_servers()
    client = await http_client.get_xray_client()
    for server in servers:
        base_url = _base_url(server)
        auth = await get_auth_kwargs(client, server)
        if not auth:
            continue
        try:
            mode = await _detect_mode(client, base_url, auth, server)
            inbounds = await _fetch_inbounds(client, base_url, auth, server["name"])

            if mode == MODE_V32:
                for e in _emails_with_uuid(inbounds, client_uuid):
                    ok, err = await _v32_delete(client, base_url, auth, e)
                    if not ok:
                        log.info("%s: delete %s: %s", server["name"], e, err)
            else:
                # legacy: на каждый inbound где этот UUID — отдельный delClient
                for inb in inbounds:
                    if any(
                        (s.get("uuid") == client_uuid) for s in (inb.get("clientStats") or [])
                    ) or any(
                        (c.get("id") == client_uuid)
                        for c in _parse_json_field(inb.get("settings")).get("clients", [])
                    ):
                        await _legacy_delete(client, base_url, auth, inb["id"], client_uuid)
        except Exception as e:
            log.error("Ошибка удаления на %s: %s", server["name"], e)
            await log_error(
                "Ошибка при удалении клиента",
                source="xray_api", server_name=server.get("name"),
                level="error", details=f"{type(e).__name__}: {e}",
            )


async def remove_client_by_email(email: str,
                                  servers_filter: set[int] | None = None,
                                  ) -> list[int]:
    """Удаляет клиента (с этим email) со всех серверов параллельно
    (Sprint 4.A.2). Возвращает список server_id где упало."""
    servers = await get_active_servers()
    if servers_filter:
        servers = [s for s in servers if s["id"] in servers_filter]

    client = await http_client.get_xray_client()
    async def _process_one(server: dict) -> int | None:
        base_url = _base_url(server)
        auth = await get_auth_kwargs(client, server)
        if not auth:
            assignment_failure(server, "remove", "auth")
            return server["id"]
        try:
            mode = await _detect_mode(client, base_url, auth, server)
            if mode == MODE_V32:
                ok, err = await _v32_delete(client, base_url, auth, email)
                if not ok:
                    assignment_failure(server, "remove", "delete")
                    log.info("%s: delete %s: %s", server["name"], email, err)
            else:
                inbounds = await _fetch_inbounds(client, base_url, auth, server["name"])
                for inb in inbounds:
                    for u in _uuids_with_email(inb, email):
                        deleted = await _legacy_delete(client, base_url, auth, inb["id"], u)
                        if _assignment.get() is not None and not deleted[0]:
                            assignment_failure(server, "remove", "legacy_delete")
            return None
        except Exception as e:
            assignment_failure(server, "remove", type(e).__name__)
            log.error("Ошибка удаления Xray на %s: %s", server["name"], e)
            await log_error(
                "Ошибка при удалении клиента (по email)",
                source="xray_api", server_name=server.get("name"),
                level="error", details=f"{type(e).__name__}: {e}",
            )
            return server["id"]

    if _assignment.get() is not None:
        results = await assignment_gather(servers, _process_one, "remove", lambda s: s["id"])
    else:
        results = await asyncio.gather(*[_process_one(s) for s in servers], return_exceptions=False)
    return [sid for sid in results if sid is not None]


async def update_client_uuid_on_all_servers(old_uuid: str, new_uuid: str, email: str,
                                            tariff: str = "Standard",
                                            servers_filter: set[int] | None = None,
                                            limits: dict | None = None,
                                            bypass_assigned_exits: set[int] | None = None,
                                            ) -> tuple[list[str], list[int]]:
    """Меняет UUID клиента на всех серверах параллельно. Если клиента нет —
    добавляет с новым UUID. Возвращает (vless-ссылки, server_id с которых упало).
    Sprint 4.A.3: одновременно собирает links — экономит отдельный
    pass через get_client_links_from_all_servers (раньше update_device_key
    делал 3 sequential pass'а, теперь 2).

    limits (totalGB hard-stop + limitIp) — как в add_client_to_all_servers: на v3.2
    ротация = delete+recreate, и БЕЗ limits новый клиент создавался с totalGB=0
    (=безлимит) → квота bypass-устройства обнулялась при «обновить ключ» (боевой баг).
    _limits_for_server ставит квоту ТОЛЬКО на origin (паритет с обычным провижном).

    bypass_assigned_exits — как в add_client_to_all_servers: на origin при
    delete+recreate пересоздаём клиента ТОЛЬКО на нужных exit-входах (авто-дубли +
    СВОБОДА), а не на всех. Fail-soft: None / нет маркеров → все eligible."""
    from core import config as _cfg
    plain_cs = bool(_cfg.SUB_PLAIN_CLIENT_STREAM_ENABLED)   # правка инбаунда → plain vless
    overrides = await get_overrides_map()
    await _set_template_cs_ctx()        # карта правок шаблонов (@tpl) → contextvar на сборку
    servers = await get_active_servers()
    if servers_filter:
        servers = [s for s in servers if s["id"] in servers_filter]

    client = await http_client.get_xray_client()
    async def _process_one(server: dict) -> tuple[list[str], int | None]:
        base_url = _base_url(server)
        auth = await get_auth_kwargs(client, server)
        if not auth:
            return [], server["id"]
        try:
            mode = await _detect_mode(client, base_url, auth, server)
            version = await _detect_panel_version(client, base_url, auth, server)
            inbounds = await _fetch_inbounds(client, base_url, auth, server["name"])
            eligible = _eligible_inbounds(inbounds, tariff)
            if not eligible:
                return [], None
            # Обход: на origin пересоздаём клиента только на нужных exit-входах
            # (авто-дубли + СВОБОДА), не на всех. Касается delete+recreate; in-place
            # ротация меняет креды существующих привязок (eligible не трогает).
            # ⚠️ Фильтр зовём ВСЕГДА на origin (как в add_client_to_all_servers): путь с
            # None раньше пропускал фильтр → delete+recreate вешал клиента на ВСЕ входы
            # origin, включая «тест» без маркера (боевой баг окт-2026). None → set().
            if server.get("is_origin"):
                eligible = _filter_origin_eligible(eligible, bypass_assigned_exits or set())
                if not eligible:
                    return [], None
            if mode == MODE_V32:
                # IN-PLACE ротация (флаг SUB_ROTATE_INPLACE, hot-reload): меняем креды у
                # СУЩЕСТВУЮЩЕГО клиента (email не меняется) → счётчик трафика/квота НЕ
                # сбрасываются. Верифицируем пропагацию нового UUID в settings.clients нод;
                # при провале update или непропагации — авто-фолбэк на delete+recreate ниже.
                from core import config as _cfg  # локальный импорт — как в add_bridge_client
                rotated = False
                if getattr(_cfg, "SUB_ROTATE_INPLACE", False):
                    r_ok, r_msg = await _v32_rotate_credentials(
                        client, base_url, auth, email, new_uuid)
                    if r_ok:
                        fresh = await _fetch_inbounds(client, base_url, auth, server["name"])
                        if _rotate_propagated(fresh, new_uuid, old_uuid):
                            rotated = True
                        else:
                            log.warning("%s: in-place ротация НЕ пропагировалась в инбаунды "
                                        "(старый uuid остался бы) → fallback delete+recreate",
                                        server["name"])
                    else:
                        log.warning("%s: in-place ротация не удалась (%s) → fallback delete+recreate",
                                    server["name"], r_msg)
                if not rotated:
                    server_limits = _limits_for_server(limits, bool(server.get("is_origin")))
                    await _v32_delete(client, base_url, auth, email)
                    ok, err = await _v32_sync_attachments(
                        client, base_url, auth, email,
                        [inb["id"] for inb in eligible],
                        client_uuid=new_uuid,
                        eligible_inbounds=eligible,
                        version=version,
                        limits=server_limits,
                    )
                    if not ok:
                        await log_error(
                            "Не удалось пересоздать клиента при обновлении ключа (v3.2)",
                            source="xray_api", server_name=server.get("name"),
                            level="warning", details=err,
                        )
                        return [], server["id"]
                panel_links, link_err = await _v32_get_links(client, base_url, auth, email)
                if link_err:
                    _note_link_failure(server, email, link_err)
                return _apply_overrides_to_links(
                    panel_links, server, inbounds, overrides,
                    plain_client_stream=plain_cs,
                ), None
            else:
                for inb in eligible:
                    leg_email = _legacy_email(email, inb["id"])
                    uuids = _uuids_with_email(inb, leg_email)
                    if uuids:
                        for u in uuids:
                            await _legacy_update(
                                client, base_url, auth, inb["id"], u, new_uuid, leg_email,
                            )
                    else:
                        await _legacy_add(
                            client, base_url, auth, inb["id"], new_uuid, leg_email,
                        )
                inbounds_fresh = await _fetch_inbounds(client, base_url, auth, server["name"])
                fresh_ids = {inb["id"] for inb in eligible}
                eligible_fresh = [inb for inb in inbounds_fresh if inb.get("id") in fresh_ids]
                return _build_links(
                    new_uuid, email, server,
                    eligible_fresh or eligible, overrides,
                ), None
        except Exception as e:
            log.error("Ошибка updateClient на %s: %s", server["name"], e)
            await log_error(
                "Ошибка при обновлении ключа клиента",
                source="xray_api", server_name=server.get("name"),
                level="error", details=f"{type(e).__name__}: {e}",
            )
            return [], server["id"]

    results = await asyncio.gather(
        *[_process_one(s) for s in servers], return_exceptions=False,
    )
    gathered: list[str] = []
    failed_ids: list[int] = []
    for links_part, fail_id in results:
        gathered.extend(links_part)
        if fail_id is not None:
            failed_ids.append(fail_id)
    return gathered, failed_ids


def _conn_type_of_inbound(inb: dict) -> str:
    """Тип подключения инбаунда 3x-ui (токен из pool_overrides.CONN_TYPES) —
    по protocol + streamSettings. Зеркало pool_overrides.conn_type_of, но по
    инбаунду панели (а не по готовой ссылке). Нужен для СОЛО-провижена пула:
    привязать клиента ТОЛЬКО к инбаунду нужного типа."""
    proto = (inb.get("protocol") or "").lower()
    if proto in ("hysteria", "hysteria2"):
        return "hysteria"
    stream = _parse_json_field(inb.get("streamSettings"))
    net = (stream.get("network") or "tcp").lower()
    sec = (stream.get("security") or "none").lower()
    if sec == "reality":
        return "vless-reality"
    if net in ("ws", "websocket"):
        return "vless-ws"
    if net == "grpc":
        return "vless-grpc"
    if net == "xhttp":
        return "vless-xhttp"
    if net == "httpupgrade":
        return "vless-httpupgrade"
    return "vless-tcp"


def _inbound_is_pool_marked(inb: dict) -> bool:
    """Remark инбаунда оканчивается директивой `| pool` (спец-подключение пула)."""
    from stores.bypass import parse_conn_marker
    return parse_conn_marker(inb.get("remark") or "").get("kind") == "pool"


def _filter_eligible_by_conn(eligible: list[dict], conn_types: set[str]) -> list[dict]:
    """Пулы v2 (соло-провижн): оставляет инбаунды нужных conn_types; среди них
    предпочитает `| pool`-меченые (спец-подключение), чтобы не тащить обычный
    инбаунд того же типа. Пустой conn_types → без фильтра. Нет совпадений → []."""
    if not conn_types:
        return eligible
    matched = [inb for inb in eligible if _conn_type_of_inbound(inb) in conn_types]
    if not matched:
        return []
    marked = [inb for inb in matched if _inbound_is_pool_marked(inb)]
    return marked or matched


async def _client_links_for_server(
    client: httpx.AsyncClient, server: dict, *,
    client_uuid: str, email: str, tariff: str, overrides: dict,
    conn_types: set[str] | None = None,
    keep_inbound_ids: set[int] | None = None,
    prefetched_inbounds: list[dict] | None = None,
    apply_client_stream: bool = False,
    plain_client_stream: bool = False,
    err_ctx: dict | None = None,
) -> list[str]:
    """Ссылки клиента для ОДНОГО сервера (регистрирует при отсутствии).
    Вынесено из get_client_links_from_all_servers, чтобы переиспользовать и в
    grouped-варианте (JSON-подписка) без дублирования логики v3.2/legacy.

    conn_types (пулы v2, СОЛО-провижн): если задан — клиент привязывается ТОЛЬКО
    к инбаунду(ам) этих типов (attach нужного + DETACH остальных), т.е. на сервере
    у него будет РОВНО это подключение. Для сервера, который НЕ отдаётся клиенту
    обычными контейнерами (иначе обычный путь привязал бы все eligible). Нет
    совпавшего инбаунда → [] (пул просто не отдаётся)."""
    base_url = _base_url(server)
    auth = await get_auth_kwargs(client, server)
    if not auth:
        assignment_failure(server, "links", "auth")
        return []
    try:
        mode = await _detect_mode(client, base_url, auth, server)
        version = await _detect_panel_version(client, base_url, auth, server)
        inbounds = (prefetched_inbounds if prefetched_inbounds is not None
                    else await _fetch_inbounds(client, base_url, auth, server["name"]))
        eligible = _eligible_inbounds(inbounds, tariff)
        if conn_types is not None:
            eligible = _filter_eligible_by_conn(eligible, conn_types)
        if keep_inbound_ids is not None:
            # Обход/пулы: привязать клиента ТОЛЬКО к этим инбаундам (attach+detach),
            # напр. только используемые exit-входы origin (2 авто + 1 СВОБОДА = 3,
            # а не все 4). Пусто → нет ссылок (вызывающий фолбэкнет).
            eligible = [inb for inb in eligible if int(inb.get("id", -1)) in keep_inbound_ids]
        elif server.get("is_origin"):
            # Нормальный путь (без keep) на ORIGIN: НЕ вешать клиента на НЕразмеченные
            # «тест»-входы (без `| #<id>`). Иначе фолбэк байпас-пути (таймаут панели)
            # копил чужих клиентов на тест-инбаундах. Само-гейтится (не-bypass → no-op).
            eligible = _origin_marked_exits_only(eligible)
        if not eligible:
            return []
        if mode == MODE_V32:
            ok, err = await _v32_sync_attachments(
                client, base_url, auth, email,
                [inb["id"] for inb in eligible],
                client_uuid=client_uuid,
                eligible_inbounds=eligible,
                version=version,
            )
            if not ok:
                assignment_failure(server, "links", "attachments")
                await log_error(
                    "Не удалось синхронизировать привязки клиента (v3.2)",
                    source="xray_api", server_name=server.get("name"),
                    level="warning", details=err,
                    context=_sync_err_context(server, email, version, err),
                )
                return []
            if err.startswith("flow-sync-failed:"):
                # attach прошёл (клиент рабочий, ссылки отдаём), но flow не проставился —
                # обычно из-за битых данных ноды. Логируем предупреждение с контекстом,
                # НЕ роняя ноду (см. _v32_sync_attachments).
                await log_error(
                    "Flow не синхронизирован (привязки применены, ссылки отданы)",
                    source="xray_api", server_name=server.get("name"),
                    level="warning", details=err,
                    context=_sync_err_context(server, email, version, err),
                )
            panel_links, link_err = await _v32_get_links(client, base_url, auth, email)
            if link_err:
                assignment_failure(server, "links", "fetch")
                _note_link_failure(server, email, link_err)
            return _apply_overrides_to_links(
                panel_links, server, inbounds, overrides, apply_client_stream,
                plain_client_stream,
            )
        else:
            added_now = False
            for inb in eligible:
                e = _legacy_email(email, inb["id"])
                if not _has_email_in_inbound(inb, e):
                    ok, err = await _legacy_add(
                        client, base_url, auth, inb["id"], client_uuid, e,
                    )
                    if not ok:
                        assignment_failure(server, "links", "legacy_add")
                        log.info(
                            "%s: addClient(legacy) inbound=%s: %s",
                            server["name"], inb["id"], err,
                        )
                    else:
                        added_now = True
            if added_now:
                inbounds_fresh = await _fetch_inbounds(client, base_url, auth, server["name"])
                fresh_ids = {inb["id"] for inb in eligible}
                eligible = [inb for inb in inbounds_fresh if inb.get("id") in fresh_ids] or eligible
            return _build_links(client_uuid, email, server, eligible, overrides)
    except Exception as e:
        assignment_failure(server, "links", type(e).__name__)
        # Транзиентный таймаут/сбой панели дальней ноды — ОЖИДАЕМ и само-лечится
        # (нода выпадает из выдачи, вернётся на рефреше; /sub отдаёт кэш) → WARNING,
        # не ERROR, чтобы журнал ошибок не засорялся. Реальные сбои — ERROR как было.
        transient = _is_transient_panel_error(e)
        if transient:
            log.warning("getLinks: таймаут/сбой сети к панели %s: %s", server["name"], e)
        else:
            log.error("Ошибка getLinks на %s: %s", server["name"], e)
        # Контекст для «Подробнее» в журнале: КТО звал (caller) и КОГО ждали
        # (device/email/UA/формат) — чтобы видеть, это /sub-рефреш юзера или
        # системный вызов (провижн/ротация/reconcile). err_ctx прокидывает
        # вызывающий; плюс добавляем серверные детали.
        _ctx = {**(err_ctx or {}),
                "exc": type(e).__name__,
                "server_id": server.get("id"),
                "email": email}
        await log_error(
            "Таймаут панели ноды при получении ссылок" if transient
            else "Ошибка при получении ссылок",
            source="xray_api", server_name=server.get("name"),
            level="warning" if transient else "error",
            details=f"{type(e).__name__}: {e}",
            context=_ctx,
        )
        return []


async def _resolve_servers(servers_filter: set[int] | None) -> list[dict]:
    servers = await get_active_servers()
    if servers_filter is not None:
        servers = [s for s in servers if s["id"] in servers_filter]
    # Порядок выдачи — «самый свободный сервер первым» (по трафику за окно
    # SMART_ROUTING_LOAD_WINDOW_HOURS, дефолт сутки — не за месяц, иначе новый
    # сервер месяц был бы «самым свободным» и на него лило бы всех). Стабильная
    # сортировка: при равном трафике сохраняется порядок sort_order/id. Влияет и
    # на JSON-контейнеры, и на plain-ссылки. Карта нагрузки — из кэша
    # (SUB_LOAD_ORDER_TTL_SEC, дефолт сутки): порядок закреплённых серверов
    # обновляется раз в сутки, а не на каждый /sub-рефреш (и дешевле).
    load = await server_load_map_cached()
    if load:
        servers.sort(key=lambda s: load.get(int(s["id"]), 0))
    return servers


def _server_fetch_budget() -> float:
    """Пер-серверный потолок (сек) на синк+чтение ссылок при сборке подписки.
    config.SUB_SERVER_FETCH_BUDGET_SEC (hot). Мусор/ошибка → 8.0; ≤0 = без потолка."""
    from core import config as _cfg
    try:
        return float(_cfg.SUB_SERVER_FETCH_BUDGET_SEC)
    except Exception:
        return 8.0


def _note_link_failure(server: dict, email: str, link_err: str) -> None:
    """Ответ панели на `clients/links` оказался ошибкой: лог + (для «record not found»)
    учёт в алерте о ТИХОЙ деградации панели. Раньше здесь был только `log.warning`, и
    владелец узнавал о том, что нода молча выпала из подписок, от клиентов в поддержке.
    Отправка — фоном: /sub её НЕ ждёт (`stores/node_alerts`)."""
    log.warning("%s: clients/links/%s: %s", server.get("name"), email, link_err)
    try:
        from stores import node_alerts
        if node_alerts.is_degraded(link_err):
            node_alerts.fire(node_alerts.note_link_failure(server, email, link_err))
    except Exception as e:                              # noqa: BLE001 — алерт не трогает выдачу
        log.debug("node_alerts hook: %r", e)


async def _gather_server_links_capped(coros: list, budget: float) -> list:
    """asyncio.gather по пер-серверным coroutine'ам, но КАЖДАЯ капится `budget`
    секундами (asyncio.wait_for). Нода, не уложившаяся в бюджет (панель висит/
    медленная/пакетлосс), → её элемент = None (вызывающий трактует как «нет
    ссылок» → нода ВЫПАДАЕТ из этой выдачи, fail-soft как недоступный член тарифа,
    вернётся на следующем рефреше), и НЕ блокирует весь /sub до клиентского
    тайм-аута приложения — корень «таймаутов обновления подписки». Параллельные
    ноды → худший случай ≈ budget, а не сумма по нодам.

    budget<=0 → без потолка (байт-в-байт прежнее поведение: ждём любую ноду).
    Порядок результатов = порядок `coros` (gather сохраняет позиции). Исключения
    ВНУТРИ coroutine уже глотает _client_links_for_server (→ []), поэтому сюда
    долетает только TimeoutError от wait_for — гасим в None. Чистая по вводу-выводу
    (сама не ходит в сеть), тест=бой.

    ⚠️ Единственная точка сборки /sub по нодам → здесь ставим КОРОТКИЙ connect-таймаут
    (`_sub_links_timeout`): мёртвая дальняя панель отваливается по connect за ~2с, а не
    4с (общий), /sub быстрее отдаёт живые ноды. contextvar копируется в таски wait_for/
    gather (ставим ДО их создания). read не трогаем — живая-но-медленная нода дочитывается."""
    token = _PANEL_TIMEOUT_OVERRIDE.set(_sub_links_timeout())
    try:
        if not (budget and budget > 0):
            return await asyncio.gather(*coros, return_exceptions=False)

        async def _capped(c):
            try:
                return await asyncio.wait_for(c, timeout=budget)
            except TimeoutError:          # py3.11+: asyncio.TimeoutError — алиас builtin
                return None

        return await asyncio.gather(*[_capped(c) for c in coros],
                                    return_exceptions=False)
    finally:
        _PANEL_TIMEOUT_OVERRIDE.reset(token)


async def get_client_links_from_all_servers(client_uuid: str, email: str,
                                            tariff: str = "Standard",
                                            servers_filter: set[int] | None = None,
                                            err_ctx: dict | None = None,
                                            ) -> list[str]:
    """Текущие ссылки для клиента (параллельно по серверам, Sprint 4.A.2).
    Если на сервере его ещё нет — регистрирует.

    REG-055: servers_filter обязателен со стороны /sub-эндпоинта. Без него
    рефреш подписки пробегал по ВСЕМ активным серверам и _v32_sync_attachments
    подписывал клиента к inbound'ам серверов, к которым его тариф не привязан.
    Ошибка была симметрична беклогу 8.1: там мы закрыли add_device, а здесь
    осталась незакрытая калитка в web.get_subscription.

    plain_client_stream (SUB_PLAIN_CLIENT_STREAM_ENABLED) — применить правку инбаунда
    (`client_stream_json`) и к PLAIN vless-ссылкам (query-патч fp/alpn/spx/mode/extra),
    чтобы plain отдавал тот же клиентский конфиг, что и JSON. Флаг off → прежняя выдача."""
    from core import config as _cfg
    plain_cs = bool(_cfg.SUB_PLAIN_CLIENT_STREAM_ENABLED)
    overrides = await get_overrides_map()
    await _set_template_cs_ctx()        # карта правок шаблонов (@tpl) → contextvar на сборку
    servers = await _resolve_servers(servers_filter)
    client = await http_client.get_xray_client()
    def fetch_links(s):
        return _client_links_for_server(client, s, client_uuid=client_uuid, email=email,
                                        tariff=tariff, overrides=overrides,
                                        plain_client_stream=plain_cs, err_ctx=err_ctx)

    budget = _server_fetch_budget()
    if _assignment.get() is not None:
        token = _PANEL_TIMEOUT_OVERRIDE.set(_sub_links_timeout())
        try:
            results = await assignment_gather(servers, fetch_links, "links", lambda s: None,
                                              timeout=budget if budget > 0 else 15)
        finally:
            _PANEL_TIMEOUT_OVERRIDE.reset(token)
    else:
        results = await _gather_server_links_capped([fetch_links(s) for s in servers], budget)
    gathered: list[str] = []
    for part in results:
        if part:                       # None = нода вышла за бюджет (дропнута)
            gathered.extend(part)
    return gathered


async def get_client_links_grouped(client_uuid: str, email: str,
                                   tariff: str = "Standard",
                                   servers_filter: set[int] | None = None,
                                   conn_types: set[str] | None = None,
                                   keep_inbound_ids: set[int] | None = None,
                                   apply_client_stream: bool = False,
                                   err_ctx: dict | None = None,
                                   ) -> list[tuple[dict, list[str]]]:
    """Как get_client_links_from_all_servers, но БЕЗ склейки: возвращает пары
    (server, links) — нужно JSON-подписке, чтобы сделать по контейнеру на
    сервер (имя контейнера = server.display_name). Серверы без ссылок
    отбрасываются. Порядок — как в get_active_servers (sort_order, id).

    conn_types (пулы v2, СОЛО-провижн): привязать клиента ТОЛЬКО к инбаундам этих
    типов (см. _client_links_for_server). Применяется ко ВСЕМ серверам вызова —
    поэтому пул зовёт это отдельно, на свой один сервер.

    apply_client_stream — клиентская правка инбаунда (полный streamSettings из
    админки). Только JSON-путь передаёт True: тогда (при
    SUB_INBOUND_CLIENT_STREAM_ENABLED) в URI кладётся `_sihastream` с сохранённым
    streamSettings инбаунда, который _stream_settings применяет ВЕРБАТИМ (идентичность
    ноды сохраняется). Нет правки у инбаунда / флаг off → паритет (прежняя выдача).
    Провижн/plain зовут БЕЗ него."""
    do_stream = False
    if apply_client_stream:
        from core import config as _cfg               # локальный импорт (как в модуле)
        do_stream = bool(_cfg.SUB_INBOUND_CLIENT_STREAM_ENABLED)
    overrides = await get_overrides_map()
    await _set_template_cs_ctx()        # карта правок шаблонов (@tpl) → contextvar на сборку
    servers = await _resolve_servers(servers_filter)
    client = await http_client.get_xray_client()
    results = await _gather_server_links_capped(
        [_client_links_for_server(client, s, client_uuid=client_uuid,
                                  email=email, tariff=tariff, overrides=overrides,
                                  conn_types=conn_types,
                                  keep_inbound_ids=keep_inbound_ids,
                                  apply_client_stream=do_stream, err_ctx=err_ctx)
         for s in servers],
        _server_fetch_budget(),
    )
    # links=None → нода вышла за бюджет (панель висит) → дропается из выдачи,
    # как и нода, вернувшая [] (нет совпавших инбаундов). Fail-soft, self-heal.
    return [(srv, links) for srv, links in zip(servers, results, strict=True) if links]


async def get_origin_exit_links(server_id: int, client_uuid: str, email: str,
                                decide_keep_exits, tariff: str = "Standard",
                                extra_keep_paths: set[str] | None = None,
                                err_ctx: dict | None = None,
                                ) -> tuple[dict | None, list[str], dict[str, int]]:
    """Обход: за ОДИН fetch инбаундов origin — (а) карта {exit_id: inbound_id} по
    маркерам 'from-cdn | #<exit_id>', (б) решение какие exit'ы оставить
    (callback `decide_keep_exits(set_exit_ids) -> set_exit_ids`: авто-дубли +
    СВОБОДА), (в) провижн клиента ТОЛЬКО к их инбаундам (attach+detach) и ссылки
    только по ним. Возвращает (server, links, path_map) или (None, [], {}).
    `path_map` = {путь_инбаунда: inbound_id} ВСЕХ eligible-инбаундов origin —
    нужна тест-фронтам с явным `test_path` (валидация пути + выбор инбаунда).
    Один fetch вместо двух.

    `extra_keep_paths` — пути ДОП-инбаундов origin (тест-фронты по пути), к которым
    клиента тоже надо довесить (помимо авто-дублей/СВОБОДЫ), чтобы тест через
    конкретный служебный инбаунд аутентифицировался. Матчатся по `path_map`.
    Fail-soft: пустая карта / нет decide → провижн ВСЕХ eligible (keep=None)."""
    from stores.bypass import parse_conn_marker
    servers = await _resolve_servers({int(server_id)})
    if not servers:
        return None, [], {}
    server = servers[0]
    client = await http_client.get_xray_client()
    base_url = _base_url(server)
    auth = await get_auth_kwargs(client, server)
    if not auth:
        return None, [], {}
    try:
        inbounds = await _fetch_inbounds(client, base_url, auth, server["name"])
    except Exception as e:
        log.warning("get_origin_exit_links %s: %s", server.get("name"), e)
        return None, [], {}
    exit_map: dict[int, int] = {}
    path_map: dict[str, int] = {}
    for inb in _eligible_inbounds(inbounds, tariff):
        mk = parse_conn_marker(inb.get("remark") or "")
        if mk.get("kind") == "exit" and mk.get("exit_id") is not None:
            exit_map.setdefault(int(mk["exit_id"]), int(inb["id"]))
        _p = _inbound_path(inb)
        if _p:
            path_map.setdefault(_p, int(inb["id"]))
    keep_ids: set[int] | None = None
    if exit_map and decide_keep_exits is not None:
        keep_exits = decide_keep_exits(set(exit_map)) or set()
        keep_ids = {exit_map[e] for e in keep_exits if e in exit_map} or None
    # Тест-фронты по пути: довешиваем клиента на выбранные инбаунды (если keep_ids
    # вообще сузился — иначе и так провижним все eligible, фолбэк не нужен).
    if extra_keep_paths and keep_ids is not None:
        extra = {path_map[p] for p in extra_keep_paths if p in path_map}
        if extra:
            keep_ids = set(keep_ids) | extra
    overrides = await get_overrides_map()
    await _set_template_cs_ctx()        # карта правок шаблонов (@tpl) → contextvar на сборку
    links = await _client_links_for_server(
        client, server, client_uuid=client_uuid, email=email, tariff=tariff,
        overrides=overrides, keep_inbound_ids=keep_ids,
        prefetched_inbounds=inbounds, err_ctx=err_ctx)  # тот же fetch — без повторного чтения
    return (server, links, path_map) if links else (None, [], path_map)


async def get_lifeline_links(server_id: int) -> tuple[dict | None, list[str]]:
    """READ-ONLY ссылки СЛУЖЕБНОГО lifeline-клиента (LIFELINE_UUID) с ОДНОГО сервера,
    построенные ПРЯМО из lifeline-инбаунда (`_is_lifeline_inbound`), БЕЗ провижна.

    Зачем отдельно от `get_client_links_grouped` (боевой регресс — lifeline перестал
    отдаваться paused/stopped):
      • обычный путь фильтрует инбаунды через `_eligible_inbounds`, который ПРЯЧЕТ
        lifeline-инбаунд от device-подписок → для САМОГО lifeline-клиента давал пусто;
      • обычный путь зовёт `_v32_sync_attachments` (attach/detach) на КАЖДЫЙ /sub, а
        `clients/get` для ОБЩЕГО lifeline-клиента отдаёт 'record not found' (шаред-клиент
        не в реестре сущностей) → sync падал; и провижн на hot-path не нужен — клиент уже
        висит (make_lifeline → add_bridge_client).
    Источник ссылки (ФИКС «показывает, но не коннектит»): `build_lifeline_link` —
    СИНТЕТИЧЕСКАЯ VLESS+WS+**TLS** ссылка к публичному nginx (:443), строго из lifeline-
    инбаунда. Инбаунд на ноде — ws+`security=none` за unix-сокетом (TLS терминирует nginx,
    `node_orchestrator._lifeline_inbound_spec`). И панельная подписка `/clients/links`, и
    ручной `_build_links` отдавали бы ссылку «как в инбаунде» — `security=none` на сокет/
    :10007 → клиент ПОКАЗЫВАЕТ подписку, но НЕ коннектит (нет пинга/ТГ; на проде — «vless ws
    none» вместо «vless ws tls»). Поэтому НЕ зовём ни `_v32_get_links`, ни `_build_links`, ни
    `_v32_sync_attachments` (шаред-клиент не в реестре сущностей → sync падал; провижн на
    hot-path не нужен — клиент уже висит: make_lifeline → add_bridge_client). Итерируем
    ТОЛЬКО lifeline-инбаунды → утечки обычного доступа в ссылке нет by construction (smear
    лишь логируется как сигнал перепрогнать провижн). Возврат (server, links) | (None, [])."""
    from core import config as _cfg
    if not _cfg.LIFELINE_UUID:
        return None, []
    servers = await _resolve_servers({int(server_id)})
    if not servers:
        return None, []
    server = servers[0]
    client = await http_client.get_xray_client()
    base_url = _base_url(server)
    auth = await get_auth_kwargs(client, server)
    if not auth:
        return None, []
    try:
        inbounds = await _fetch_inbounds(client, base_url, auth, server["name"])
    except Exception as e:
        log.warning("get_lifeline_links %s: %s", server.get("name"), e)
        return None, []
    ll = [inb for inb in inbounds if inb.get("enable", True) and _is_lifeline_inbound(inb)]
    if not ll:
        return None, []
    overrides = await get_overrides_map()
    await _set_template_cs_ctx()        # карта правок шаблонов (@tpl) → contextvar на сборку
    # Ссылку строим СТРОГО из lifeline-инбаунда(ов) как VLESS+WS+**TLS** к публичному
    # nginx (:443) через `build_lifeline_link`. Причина (боевой баг «показывает, но не
    # коннектит — нет пинга/ТГ»): инбаунд на ноде — ws+`security=none` за unix-сокетом
    # (TLS терминирует nginx), поэтому и панельная подписка `/clients/links`, и ручной
    # `_build_links` отдают `security=none` на сокет/:10007 — клиент такую ссылку не
    # поднимает. Итерируем ТОЛЬКО `ll` → утечки обычного доступа нет (panel-путь и
    # smear-guard больше не нужны: мы вообще не трогаем панельную подписку).
    # Размаз (LIFELINE_EMAIL на обычном инбаунде) НЕ влияет на нашу ссылку (мы строим
    # строго из lifeline-инбаунда), но это утечка на уровне xray (общий UUID на обычном
    # канале) — логируем, чтобы ops перепрогнал провижн (make-lifeline снимет клиента).
    if _lifeline_email_smeared(inbounds, _cfg.LIFELINE_EMAIL):
        log.warning("get_lifeline_links %s: LIFELINE_EMAIL размазан на не-lifeline "
                    "инбаунд — ссылка leak-safe (строим из lifeline), но перепрогони "
                    "make-lifeline, чтобы снять общий клиент с обычных каналов",
                    server.get("name"))
    links: list[str] = []
    for inb in ll:
        lnk = build_lifeline_link(
            _cfg.LIFELINE_UUID, _cfg.LIFELINE_EMAIL, server, inb, overrides)
        if lnk:
            links.append(lnk)
    return (server, links) if links else (None, [])


# ────────────── Диагностика ──────────────
async def fetch_inbounds_summary(server: dict) -> list[dict]:
    """Лёгкий список inbound'ов сервера для вкладки «Inbounds» админки.
    [{id, port, remark, protocol, network, security, enable}]."""
    base_url = _base_url(server)
    try:
        client = await http_client.get_xray_client()
        auth = await get_auth_kwargs(client, server)
        if not auth:
            return []
        inbounds = await _fetch_inbounds(client, base_url, auth, server["name"])
        out = []
        for inb in inbounds:
            stream = _parse_json_field(inb.get("streamSettings"))
            out.append({
                "id": inb.get("id"),
                "port": inb.get("port"),
                "remark": inb.get("remark") or "",
                "protocol": inb.get("protocol") or "",
                "network": stream.get("network") or "",
                "security": stream.get("security") or "none",
                "enable": bool(inb.get("enable", True)),
                # Сырой streamSettings нужен админ-рендеру клиентской конфигурации
                # инбаунда (render_inbound_client_outbound). В ответ /api/inbounds/all
                # не уходит — только срендеренный клиентский outbound.
                "streamSettings": stream,
            })
        return out
    except Exception as e:
        log.warning("fetch_inbounds_summary %s: %s", server.get("name"), e)
        return []


async def _add_inbound_via_api(client, base_url: str, auth: dict, payload: dict) -> tuple[bool, str]:
    """Тонкий POST /panel/api/inbounds/add. (ok, msg)."""
    url = f"{base_url}{URL_INBOUND_ADD}"
    try:
        resp = await client.post(url, json=payload, timeout=_panel_timeout(), **auth)
    except Exception as e:                       # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"
    data = _safe_json(resp)
    if resp.status_code == 200 and data.get("success", False):
        return True, ""
    msg = data.get("msg") or data.get("message") or (resp.text or "")[:200]
    return False, f"HTTP {resp.status_code} {msg!r}"


async def apply_templates_to_server(server: dict, templates: list[dict],
                                    *, dry_run: bool = True) -> dict:
    """Создать на НОДЕ инбаунды из ВКЛючённых шаблонов через 3x-ui API (не сырой SQL —
    требование владельца). templates: [{id, name, spec}] (conn_templates.enabled_inbound_specs).
    Идемпотентно: пропускаем шаблон, если на ноде уже есть инбаунд с маркером @tpl<id> ИЛИ
    занят его порт. dry_run → только план (без записи). Маркер @tpl<id> штампуется в remark
    (по нему /sub находит fp-правила). Возвращает {ok, created, skipped, failed, dry_run,
    results:[{name,port,status,msg}]}."""
    from stores import conn_templates as _ct
    from stores import server_flags as _sf
    base_url = _base_url(server)
    # Флаг для префикса remark-ов (кнопка «Применить шаблоны» на СУЩЕСТВУЮЩЕЙ ноде) берём
    # из клиентского имени карточки (display_name): эмодзи + код для [flag-tag].
    _disp = str(server.get("display_name") or "")
    _emoji, _code = _sf.flag_emoji(_disp), _sf.flag_code(_disp)
    # Домен ЭТОЙ ноды для host/SNI-полей (шаблон несёт домен исходной ноды) — тот же, что
    # отдаётся клиентам (client_host, иначе host). reality-камуфляж не трогаем (reality_sni=None:
    # кнопка не интерактивна; при нужде владелец правит realitySettings в панели вручную).
    _node_domain = (str(server.get("client_host") or "").strip() or str(server.get("host") or "").strip())
    results: list[dict] = []
    created = skipped = failed = 0
    try:
        client = await http_client.get_xray_client()
        auth = await get_auth_kwargs(client, server)
        if not auth:
            return {"ok": False, "error": "нет авторизации на панели", "results": []}
        existing = await _fetch_inbounds(client, base_url, auth, server.get("name", "?"))
        used_ports, used_markers = set(), set()
        for inb in existing:
            try:
                used_ports.add(int(inb.get("port")))
            except (TypeError, ValueError):
                pass
            mtid = _ct.template_id_from_remark(inb.get("remark") or "")
            if mtid:
                used_markers.add(mtid)
        for t in templates:
            spec = t.get("spec") or {}
            name = t.get("name") or ""
            tid = int(t.get("id"))
            try:
                port = int(spec.get("port") or 0)
            except (TypeError, ValueError):
                port = 0
            if tid in used_markers:
                skipped += 1
                results.append({"name": name, "port": port, "status": "skip", "msg": "уже применён (@tpl)"})
                continue
            if port in used_ports:
                skipped += 1
                results.append({"name": name, "port": port, "status": "skip", "msg": f"порт {port} занят"})
                continue
            if dry_run:
                created += 1
                results.append({"name": name, "port": port, "status": "would-create", "msg": ""})
                continue
            ok, msg = await _add_inbound_via_api(
                client, base_url, auth,
                _ct.build_inbound_add_payload(spec, name, tid, _emoji, _code,
                                              node_domain=_node_domain))
            if ok:
                created += 1
                used_ports.add(port)
                used_markers.add(tid)
                results.append({"name": name, "port": port, "status": "created", "msg": ""})
            else:
                failed += 1
                results.append({"name": name, "port": port, "status": "error", "msg": msg})
        return {"ok": failed == 0, "created": created, "skipped": skipped,
                "failed": failed, "dry_run": dry_run, "results": results}
    except Exception as e:                       # noqa: BLE001
        log.warning("apply_templates_to_server %s: %s", server.get("name"), e)
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "results": results}


async def get_all_clients_bulk(server: dict) -> list[dict]:
    """П.10 v3: bulk-сбор трафика через 3x-ui `GET /panel/api/clients/list`.

    Панель отдаёт единый массив клиентов с уже консолидированным трафиком:
      {"success": true, "obj": [
          {"id": ..., "email": "...", "inboundIds": [...],
           "traffic": {"up": ..., "down": ...}},
          ...
      ]}
    Один объект traffic per client — даже если клиент висит на нескольких
    inbound'ах, панель сама складывает up/down правильно. Double-count
    на уровне xray отсутствует; drill-down до inbound'а невозможен
    (панель не отдаёт per-inbound разбивку).

    Возвращает список [{"email": str, "up": int, "down": int}, ...].
    Пустой список при ошибке.
    """
    base_url = _base_url(server)
    try:
        client = await http_client.get_xray_client()
        auth = await get_auth_kwargs(client, server)
        if auth is None:
            return []
        url = f"{base_url}{URL_CLIENTS_LIST}"
        resp = await client.get(url, timeout=_panel_timeout(), **auth)
        if resp.status_code != 200:
            log.warning("%s: clients/list HTTP %s (body=%r)", server.get("name"),
                        resp.status_code, (resp.text or "")[:200])
            return []
        body = _safe_json(resp)
        if not body.get("success"):
            log.warning("%s: clients/list success=false: %s",
                        server.get("name"), body.get("msg"))
            return []
        out: list[dict] = []
        for c in (body.get("obj") or []):
            email = (c.get("email") or "").strip()
            if not email:
                continue
            t = c.get("traffic") or {}
            out.append({
                "email": email,
                "up":    int(t.get("up") or 0),
                "down":  int(t.get("down") or 0),
            })
        return out
    except Exception as e:
        log.warning("get_all_clients_bulk %s: %s", server.get("name"), e)
        return []


async def _bulk_toggle(server: dict, emails: list[str], url_path: str,
                       op_label: str) -> tuple[int, str]:
    """Общая реализация bulk_disable_clients / bulk_enable_clients.
    Возвращает (сколько email'ов панель приняла, error_msg). Идемпотентно:
    повторный disable / enable для клиента без изменения — success=true.
    Пустой emails — nop (0, '').
    """
    if not emails:
        return 0, ""
    base_url = _base_url(server)
    try:
        client = await http_client.get_xray_client()
        auth = await get_auth_kwargs(client, server)
        if auth is None:
            return 0, "auth failed"
        url = f"{base_url}{url_path}"
        resp = await client.post(url, timeout=_panel_timeout(), **auth,
                                 json={"emails": list(emails)})
        if resp.status_code != 200:
            body = (resp.text or "")[:200]
            log.warning("%s: %s HTTP %s body=%r",
                        server.get("name"), op_label, resp.status_code, body)
            return 0, f"HTTP {resp.status_code}"
        data = _safe_json(resp)
        if not data.get("success"):
            msg = data.get("msg") or "success=false"
            log.warning("%s: %s не удалось: %s", server.get("name"), op_label, msg)
            return 0, str(msg)
        return len(emails), ""
    except Exception as e:
        log.warning("%s: %s исключение: %s", server.get("name"), op_label, e)
        return 0, f"{type(e).__name__}: {e}"


async def bulk_disable_clients(server: dict, emails: list[str]) -> tuple[int, str]:
    """POST /panel/api/clients/bulkDisable — выключает клиентов панели одной
    транзакцией (enable=false). Клиент остаётся в БД панели, только не
    маршрутит трафик. Используется daily-биллингом при переходе юзера в
    'подписка остановлена' — экономнее чем удалять+пересоздавать.
    Возвращает (кол-во отправленных email'ов при success, error)."""
    return await _bulk_toggle(server, emails, URL_CLIENTS_BULK_DISABLE,
                              "bulkDisable")


async def bulk_enable_clients(server: dict, emails: list[str]) -> tuple[int, str]:
    """POST /panel/api/clients/bulkEnable — включает клиентов панели обратно.
    Обратная операция bulk_disable_clients. Вызывается при пополнении баланса
    (maybe_resume_subscription). Идемпотентно: enable для уже enabled клиента —
    success=true.
    Возвращает (кол-во отправленных email'ов при success, error)."""
    return await _bulk_toggle(server, emails, URL_CLIENTS_BULK_ENABLE,
                              "bulkEnable")


async def toggle_client_enable(server: dict, email: str,
                                enable: bool) -> tuple[bool, str]:
    """Одиночный disable/enable для одного клиента через
    POST /panel/api/clients/update/{email}. Используется как fallback в
    xray_retry когда bulk-endpoint для сервера недоступен (старая панель или
    временный 502 у bulk-URL). Тянет GET клиента и патчит только enable."""
    base_url = _base_url(server)
    try:
        client = await http_client.get_xray_client()
        auth = await get_auth_kwargs(client, server)
        if auth is None:
            return False, "auth failed"
        client_obj, _ids, err = await _v32_get(client, base_url, auth, email)
        if err and not _get_says_absent(err):
            # Сеть / 5xx / auth — клиент мог быть живым: это реальная ошибка, повторим.
            return False, f"get: {err}"
        if client_obj is None:
            # Клиента на этой ноде НЕТ (пустой ответ ИЛИ «record not found» — панель так
            # отвечает про несуществующего). Для disable цель уже достигнута, для enable
            # включать нечего: клиента на ноду вернёт reconcile (его зона — присутствие).
            # Раньше «record not found» считался ошибкой → операция 20 раз повторялась и
            # падала в dead-letter навсегда (боевой ноя-2026: три disable на ноды, которых
            # у подписки в assigned нет, висели мёртвыми в админке).
            if err:
                log.info("%s: %s %s — клиента на ноде нет (%s), считаю выполненным",
                         server.get("name"), "enable" if enable else "disable", email, err)
            return True, "client absent"
        if bool(client_obj.get("enable", True)) == enable:
            return True, ""
        # Fix для 3.2.5+ где GET client.id — это row id, а UPDATE ждёт UUID-string.
        # Для disable/enable без смены flow это не критично (панель обновляет
        # только enable), но если panel всё же требует UUID — берём из
        # inbounds settings.clients[].
        uuid_str: str | None = None
        try:
            inbounds = await _fetch_inbounds(client, base_url, auth, server["name"])
            uuid_str = _find_client_uuid_in_inbounds(inbounds, email)
        except Exception:
            pass
        # НЕ `dict(client_obj)`: allowedIPs строкой из GET роняет update (см. _client_update_payload).
        payload = _client_update_payload(email, client_obj, client_id=uuid_str,
                                         enable=bool(enable))
        url = f"{base_url}{URL_CLIENT_UPDATE.format(email=_quote(email))}"
        resp = await client.post(url, timeout=_panel_timeout(), **auth, json=payload)
        data = _safe_json(resp)
        if resp.status_code == 200 and data.get("success"):
            return True, ""
        msg = data.get("msg") or (resp.text or "")[:200]
        return False, f"HTTP {resp.status_code} {msg!r}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


async def bulk_toggle_on_all_servers(emails: list[str], enable: bool,
                                      servers_filter: set[int] | None = None,
                                      ) -> tuple[int, list[int]]:
    """Параллельно вызывает bulk_disable_clients / bulk_enable_clients на всех
    активных серверах. Возвращает (сумма accepted, список упавших server_id).
    """
    if not emails:
        return 0, []
    servers = await get_active_servers()
    if servers_filter:
        servers = [s for s in servers if s["id"] in servers_filter]
    if not servers:
        return 0, []
    op = bulk_enable_clients if enable else bulk_disable_clients
    if _assignment.get() is not None:
        results = await assignment_gather(servers, lambda s: op(s, emails), "toggle", lambda s: (0, "failed"))
    else:
        results = await asyncio.gather(*(op(s, emails) for s in servers), return_exceptions=True)
    accepted = 0
    failed_ids: list[int] = []
    for srv, res in zip(servers, results, strict=False):
        if isinstance(res, Exception):
            log.warning("bulk_toggle %s: %s", srv.get("name"), res)
            failed_ids.append(srv["id"])
            continue
        n, err = res
        if err:
            failed_ids.append(srv["id"])
        accepted += n
    return accepted, failed_ids


async def set_client_limits(server: dict, email: str,
                            limits: dict | None) -> tuple[bool, str]:
    """IN-PLACE смена totalGB/limitIp клиента (по email) на ОДНОМ сервере через
    POST /panel/api/clients/update/{email} — БЕЗ delete+recreate, поэтому счётчик
    трафика (used, привязан к email) НЕ сбрасывается.

    Для докупки ГБ и смены тира квоты: меняется ТОЛЬКО лимит totalGB (+limitIp),
    потраченный трафик сохраняется. Раньше эти операции делали remove+add
    (delete+recreate) ради нового totalGB — и обнуляли used (боевой баг: докупка
    ГБ / смена числа пользователей сбрасывала трафик, как когда-то «обновить ключ»).
    Тот же приём, что in-place ротация (`_v32_rotate_credentials`): GET клиента →
    update с новым totalGB, сохраняя остальные поля.

    limits None/пусто → no-op (True). Клиента нет на сервере → (True, 'client absent')
    (нечего обновлять). На не-v3.2 панелях вернёт ошибку GET — на проде origin v3.2."""
    if not limits:
        return True, ""
    base_url = _base_url(server)
    try:
        client = await http_client.get_xray_client()
        auth = await get_auth_kwargs(client, server)
        if auth is None:
            return False, "auth failed"
        client_obj, _ids, err = await _v32_get(client, base_url, auth, email)
        if err:
            return False, f"get: {err}"
        if client_obj is None:
            return True, "client absent"
        # UUID из инбаундов (GET отдаёт id row-id'ом — update затёр бы UUID, см.
        # _client_update_payload). Берём как в toggle_client_enable.
        uuid_str: str | None = None
        try:
            inbounds = await _fetch_inbounds(client, base_url, auth, server["name"])
            uuid_str = _find_client_uuid_in_inbounds(inbounds, email)
        except Exception:
            pass
        ov: dict = {}
        if limits.get("totalGB") is not None:
            ov["totalGB"] = int(limits["totalGB"])
        if limits.get("limitIp") is not None:
            ov["limitIp"] = int(limits["limitIp"])
        if not ov:
            return True, ""
        payload = _client_update_payload(email, client_obj, client_id=uuid_str, **ov)
        url = f"{base_url}{URL_CLIENT_UPDATE.format(email=_quote(email))}"
        resp = await client.post(url, timeout=_panel_timeout(), **auth, json=payload)
        data = _safe_json(resp)
        if resp.status_code == 200 and data.get("success"):
            return True, ""
        msg = data.get("msg") or (resp.text or "")[:200]
        return False, f"HTTP {resp.status_code} {msg!r}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


async def update_client_limits_on_all_servers(email: str, limits: dict | None,
                                              servers_filter: set[int] | None = None,
                                              ) -> list[int]:
    """IN-PLACE смена totalGB/limitIp клиента на серверах параллельно (origin-мост:
    квота обхода). Возвращает список server_id где не удалось. Счётчик трафика
    (used) СОХРАНЯЕТСЯ — в отличие от remove+add. Для докупки ГБ / смены тира.
    limits пусто → no-op."""
    if not limits:
        return []
    servers = await get_active_servers()
    if servers_filter:
        servers = [s for s in servers if s["id"] in servers_filter]
    if not servers:
        return []
    results = await asyncio.gather(
        *(set_client_limits(s, email, limits) for s in servers),
        return_exceptions=True,
    )
    failed: list[int] = []
    for srv, res in zip(servers, results, strict=True):
        ok = res[0] if isinstance(res, tuple) else False
        if not ok:
            if isinstance(res, Exception):
                log.warning("set_client_limits %s: %s", srv.get("name"), res)
            failed.append(srv["id"])
    return failed


async def get_onlines(server: dict) -> list[dict]:
    """П.12: POST /panel/api/clients/onlines — активные клиенты сейчас.
    Возвращает список `[{"email": str, "ip": str}]`. IP может быть пустой —
    некоторые версии 3x-ui отдают только массив email-строк без адресов; в
    этом случае anti-share IP-alibi проверка degrade'ится и мы полагаемся
    только на grace-period+kick (см. xray_anti_share).

    Fail-soft: пустой список при 404/error/success=false — anti-share cron
    крутится каждые 3 мин, потерянный тик ничего не сломает.

    Формат ответа 3x-ui:
      • {"success": true, "obj": ["email1", "email2", ...]}     — старые
      • {"success": true, "obj": [{"email":..., "ip":...}, ...]} — новые
    Оба варианта нормализуем в единый список dict'ов.
    """
    base_url = _base_url(server)
    try:
        client = await http_client.get_xray_client()
        auth = await get_auth_kwargs(client, server)
        if auth is None:
            return []
        url = f"{base_url}{URL_CLIENTS_ONLINES}"
        resp = await client.post(url, timeout=_panel_timeout(), **auth)
        if resp.status_code != 200:
            log.warning("%s: onlines HTTP %s", server.get("name"),
                        resp.status_code)
            return []
        body = _safe_json(resp)
        if not body.get("success"):
            log.warning("%s: onlines success=false: %s",
                        server.get("name"), body.get("msg"))
            return []
        out: list[dict] = []
        for item in (body.get("obj") or []):
            if isinstance(item, dict):
                email = str(item.get("email") or "").strip()
                ip = str(item.get("ip") or item.get("clientIp")
                        or item.get("addr") or "").strip()
            elif isinstance(item, str):
                email, ip = item.strip(), ""
            else:
                continue
            if email:
                out.append({"email": email, "ip": ip})
        return out
    except Exception as e:
        log.warning("get_onlines %s: %s", server.get("name"), e)
        return []


async def get_last_online(server: dict) -> dict[str, int]:
    """POST /panel/api/clients/lastOnline — карта email → last-seen unix (мс).
    То самое панельное «Был(а) в сети». 0 = ни разу не был онлайн.

    Fail-soft: пустой dict при 404 (старая панель без эндпоинта) / error /
    success=false. Часовой traffic_collector переживёт потерянный тик.
    Значения не парсим тут (сырые ms из панели) — конвертация в
    workers.traffic_collector (чистые функции + тесты)."""
    base_url = _base_url(server)
    try:
        client = await http_client.get_xray_client()
        auth = await get_auth_kwargs(client, server)
        if auth is None:
            return {}
        url = f"{base_url}{URL_CLIENTS_LAST_ONLINE}"
        resp = await client.post(url, timeout=_panel_timeout(), **auth)
        if resp.status_code != 200:
            log.warning("%s: lastOnline HTTP %s", server.get("name"),
                        resp.status_code)
            return {}
        body = _safe_json(resp)
        if not body.get("success"):
            log.warning("%s: lastOnline success=false: %s",
                        server.get("name"), body.get("msg"))
            return {}
        obj = body.get("obj") or {}
        if not isinstance(obj, dict):
            return {}
        out: dict[str, int] = {}
        for email, ts in obj.items():
            try:
                out[str(email)] = int(ts)
            except (TypeError, ValueError):
                continue
        return out
    except Exception as e:
        log.warning("get_last_online %s: %s", server.get("name"), e)
        return {}


async def get_client_traffics(server: dict) -> dict[str, dict[str, int]]:
    """Bulk-сбор трафика по всем клиентам с одного сервера.

    Обратная совместимость (используется в device_service._capture_device_
    traffic_now при удалении устройства): сигнатура сохранена, реализация
    делегирует в get_all_clients_bulk через `/panel/api/clients/list`."""
    clients = await get_all_clients_bulk(server)
    return {c["email"]: {"up": c["up"], "down": c["down"]} for c in clients}


async def fetch_all_inbounds(servers: list[dict]) -> list[dict]:
    """Параллельно собирает inbound'ы со всех переданных серверов.
    Возвращает [{server_id, server_name, server_host, inbound: {...}}, ...]."""
    if not servers:
        return []
    results = await asyncio.gather(
        *(fetch_inbounds_summary(s) for s in servers), return_exceptions=True,
    )
    out: list[dict] = []
    for srv, res in zip(servers, results, strict=False):
        if isinstance(res, Exception):
            log.warning("fetch_all_inbounds %s: %s", srv.get("name"), res)
            continue
        for inb in res:
            out.append({
                "server_id": srv.get("id"),
                "server_name": srv.get("name"),
                "server_host": srv.get("host"),
                "server_client_host": srv.get("client_host") or "",
                "inbound": inb,
            })
    return out


def panel_path_label(server: dict, proxy_enabled: bool) -> str:
    """ЧИСТАЯ (тест=бой): каким путём мастер ходит к панели этой ноды — для диагностики
    «почему таймауты при получении ссылок».

    ⚠️ Порт 443 в карточке = панель УЖЕ за nginx ноды (`isolate_panel_behind_nginx`,
    enroll шлёт 443 при `PANEL_ISOLATED=1`) → это и есть надёжный путь, никакой
    panel-over-443 сверху не нужен; таймауты такой ноды ищем НЕ в фильтрации порта
    (ноя-2026: сначала советовал включить panel-proxy там, где он уже не нужен).
    Отдельный `panel_proxy_path` нужен ноде, чья панель слушает свой порт."""
    pp = (server.get("panel_proxy_path") or "").strip()
    if proxy_enabled and pp:
        return "через 443 (секретный путь)"
    try:
        port = int(server.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    from core import config  # локальный импорт — как по всему модулю
    if port == int(getattr(config, "PANEL_PROXY_PORT", 443) or 443):
        return "через 443 (панель за nginx ноды)"
    if pp:
        return f"прямой порт {port} (443-путь размечен, но PANEL_PROXY_ENABLED выключен)"
    return f"прямой порт {port} (ТСПУ его режет — кнопка «proxy панели 443»)"


def _panel_path_label(server: dict) -> str:
    from core import config  # локальный импорт — как по всему модулю
    return panel_path_label(server, bool(getattr(config, "PANEL_PROXY_ENABLED", False)))


async def test_server(server: dict) -> tuple[bool, str]:
    base_url = _base_url(server)
    # Время ответа + ПУТЬ к панели: без них по «Недоступен» не понять, виновата нода
    # или фильтрация прямого панель-порта (боевой разбор таймаутов ссылок, ноя-2026).
    t0 = time.monotonic()
    path = _panel_path_label(server)
    try:
        client = await http_client.get_xray_client()
        auth = await get_auth_kwargs(client, server)
        if not auth:
            return False, f"Авторизация не удалась (логин/пароль или токен) · {path}"
        lst = await client.get(
            f"{base_url}{URL_INBOUNDS_LIST}",
            timeout=_panel_timeout(), **auth,
        )
        took = time.monotonic() - t0
        data = _safe_json(lst)
        if lst.status_code == 200 and data.get("success"):
            inbounds = data.get("obj") or []
            mode = await _detect_mode(client, base_url, auth, server)
            return True, (f"OK — {mode}, inbound'ов: {len(inbounds)} · "
                          f"{took * 1000:.0f} мс · {path}")
        return False, f"Ошибка API (HTTP {lst.status_code}) · {took * 1000:.0f} мс · {path}"
    except Exception as e:
        took = time.monotonic() - t0
        return False, f"Недоступен: {type(e).__name__}: {e} · {took:.1f} с · {path}"


async def test_servers_parallel(servers: list[dict]) -> list[dict]:
    if not servers:
        return []
    results = await asyncio.gather(
        *(test_server(s) for s in servers), return_exceptions=True,
    )
    out = []
    for s, r in zip(servers, results, strict=False):
        if isinstance(r, Exception):
            ok, msg = False, f"{type(r).__name__}: {r}"
        else:
            ok, msg = r
        out.append({"id": s.get("id"), "ok": ok, "msg": msg})
    return out


# Read the scoped template AND test the running router. Neither endpoint writes
# settings. No probe with a permanent credential and no global routing update.
async def inspect_lifeline(panel, domains, *, preflight=False):
    from core import config
    from stores.node_orchestrator import _lifeline_routing_rules
    from panel.slot_adapter import PanelError, _validate_result
    port=config.NODE_LIFELINE_PORT
    tag=f"in-{port}-ws"
    path=config.NODE_LIFELINE_PATH
    sock=config.NODE_LIFELINE_SOCKET
    opts=await panel.request("/panel/api/inbounds/options")
    candidates=[i for i in opts if i["port"]==port or i.get("tag")==tag or
                (i.get("listen") or "").split(",")[0]==sock]
    if not candidates and not preflight:
        raise PanelError("missing")
    if candidates:
        if len(candidates)!=1:
            raise PanelError("ambiguous")
        r=candidates[0]
        if not (_is_lifeline_inbound(r) and r.get("enable") is True
                and r.get("protocol")=="vless" and r["port"]==port and r.get("tag")==tag
                and r.get("network")=="ws" and r.get("security") in ("none","")
                and r.get("listen","").split(",")[0]==sock):
            raise PanelError("unsafe_inbound")
        detail=await panel.request("/panel/api/inbounds/get/"+str(int(r["id"])))
        stream=detail["streamSettings"]
        if isinstance(stream,str):
            stream=json.loads(stream)
        if stream.get("wsSettings",{}).get("path")!=path or detail.get("tag")!=tag:
            raise PanelError("unexpected_path")
    obj=await panel.request("/panel/api/xray/",{})
    if isinstance(obj,str):
        obj=json.loads(obj)
    root=obj["xraySetting"]
    if isinstance(root,str):
        root=json.loads(root)
    rules=root["routing"]["rules"]
    out={o.get("tag"):o.get("protocol") for o in root["outbounds"]}
    for key,protocol in (("direct","freedom"),("block","blackhole")):
        if out.get(key,protocol if preflight else None)!=protocol:
            raise PanelError("bad_outbound")
    scoped=[rule for rule in rules if tag in (rule.get("inboundTag") or [])]
    if any(rule.get("inboundTag")!=[tag] for rule in scoped) or (not candidates and scoped):
        raise PanelError("shared_tag")
    if preflight:
        # A non-existent GeoSite would prevent Xray from starting after the agent writes the rules.
        groups=[v[8:] for v in domains if v.startswith("geosite:")]
        if groups:
            inventory=await panel.request("/panel/api/xray/geodata/categories",params={"file":"geosite.dat"})
            available={entry["code"].lower() for entry in inventory["items"]}
            if any(name.split("@",1)[0] not in available for name in groups):
                raise PanelError("geosite_missing")
        return bool(candidates)
    expected=_lifeline_routing_rules(tag,allow_domains=domains,
                                       allow_ips=config.lifeline_allow_ips())
    if rules[:len(expected)]!=expected or scoped!=expected:
        raise PanelError("rules_mismatch")
    headers,cookie=await panel.authenticate()
    tests=[("lifeline-deny.invalid","block")]
    # routeTest simulates routing, never connects to these hosts. A matcher is not a DNS name.
    matchers=expected[0].get("domain",[])
    if "geosite:telegram" in matchers:
        tests.append(("t.me","direct"))
    for value in matchers:
        kind,_,name=value.partition(":")
        if kind in ("domain","full"):
            tests.append((name,"direct"))
            if kind=="domain" and len(name)<248:
                tests.append(("check."+name,"direct"))
            break
    for host,outbound in tests:
        reply=await panel._send("POST",panel.base+"/panel/api/xray/routeTest",
            headers=headers,session=cookie,data={"domain":host,"port":"443","network":"tcp","inboundTag":tag})
        route=_validate_result(reply.json())
        if not route or route.get("outboundTag")!=outbound:
            raise PanelError("route_mismatch")
    host=panel.host
    return r["id"],tag,{"protocol":"vless","settings":{"vnext":[{"address":host,"port":443,
        "users":[{"id":"{uuid}","encryption":"none"}]}]},
        "streamSettings":{"network":"ws","security":"tls","tlsSettings":{"serverName":host},
        "wsSettings":{"path":path,"headers":{"Host":host}}}}
