"""Веб-сервер личного кабинета + API устройств + сервер подписок (/sub/{id})."""

from core.log_setup import configure_logging
from core.time_utils import utc_now
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
import uuid
from core.time_utils import iso_utc, browser_zone, date_boundary
from contextlib import asynccontextmanager
from datetime import datetime, UTC
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

import asyncpg
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from pydantic import BaseModel

from core import auth

from bot import bot_content as bc

from stores import sub_settings
from stores import sub_buttons
from stores import entry_tokens

from core import captcha

from core import config

from core import db

from core import app_links

from core import app_registry

from core import brand as _brand

from stores import device_service
from stores import short_uuid
from stores import activation as _activation
from stores import hwid_connections
from stores import trial_store
from stores import partner_store

from core import mail

from core import metrics

from stores import notifications_store

from stores import landing_store
from stores import payments

from stores import promo_store

from stores import site_content_store

from core import rapira
from core import ratelimit

from core import redis_store

from core import security_headers

from stores import sub_cache
from stores import sub_swr

from asyncpg.exceptions import UniqueViolationError

from api import support_widget

from stores import support_store

from stores import telemetry_store
from stores import bypass
from stores import bypass_settings
from stores import cdn_fronts_store

from stores import users_store
from stores import conn_templates

from core import utils

from panel import xray_api
from panel import xray_json

from prometheus_fastapi_instrumentator import Instrumentator

configure_logging(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("web")

ROUTING_PATH = Path(__file__).resolve().parent.parent / "core" / "routing.json"
SUB_REFRESH_SECONDS = 3600  # как часто обновлять ссылки в кэше /sub
VERIFY_MAX_ATTEMPTS = 5     # макс. неверных попыток ввода 6-значного email-кода
MAGIC_TOKEN_TTL_DAYS = 90   # sliding TTL: продлевается при каждом использовании


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("Веб-сервер подключается к БД...")
    app.state.db = await db.create_pool()
    # Инвалидируем все time-based кеши при старте — чтобы изменения на панели
    # (новые/включённые/отключённые inbound'ы) подхватились без ожидания TTL.
    # devices.links_updated_at = NULL → следующий /sub запрос делает ресинк
    # и берёт свежие ссылки. Ленивая инвалидация: устройство, к которому
    # никто не обращается, лишний раз не дёргает панель.
    try:
        async with app.state.db.acquire() as conn:
            result = await conn.execute(
                "UPDATE devices SET links_updated_at = NULL "
                "WHERE links_updated_at IS NOT NULL"
            )
        # asyncpg возвращает 'UPDATE N' — вычленяем число
        n = int(result.split()[-1]) if result and result.startswith("UPDATE") else 0
        log.info("Инвалидирован кеш подписок для %s устройств", n)
    except Exception as e:
        log.warning("Не смог инвалидировать кеш подписок: %s", e)
    # Sprint 14: subscribe на bot_content.invalidate — мгновенный апдейт
    # cache когда admin что-то меняет. start_subscriber() сохраняет ссылку
    # на task в module-level переменной (защита от GC).
    bc.start_subscriber()
    # Sprint 4: то же для sub_settings (заголовки подписки из админки).
    sub_settings.start_subscriber()
    # Hot-reload business_settings.json (бонусы/лимиты/URL'ы). После
    # сохранения через /admin публикует Redis-invalidate, все процессы
    # перечитывают JSON без рестарта.
    from core import business_settings as _bs_hot
    _bs_hot.start_subscriber()
    # П.4: подписка на site_content.invalidate — админ жмёт «Сохранить» в
    # редакторе контента → мгновенная инвалидация локального кэша
    # (без ожидания TTL 1h). Fire-and-forget task; при падении redis
    # процесс НЕ упадёт, просто уснёт TTL-fallback.
    import asyncio as _asyncio
    app.state._site_content_task = _asyncio.create_task(
        site_content_store.start_invalidation_listener()
    )
    # Часть 2: дублирующий маршрут подписки по новому пути (SUB_PATH) — для CDN-
    # фронтинга origin→master. Старый /sub остаётся навсегда. Регистрируем при
    # старте, если SUB_PATH валиден (8 букв/цифр) и не совпадает с системным
    # префиксом. Смена SUB_PATH требует рестарта sihaweb (маршрут фиксируется тут).
    _sp = config.SUB_PATH
    _sp_reserved = {"sub", "api", "app", "connect", "geo", "tgapp", "payment",
                    "admin", "static", "health", "metrics", "ref", "auth", "pay"}
    if _sp and _sp.lower() not in _sp_reserved:
        try:
            app.add_api_route(f"/{_sp}/{{device_id}}", get_subscription,
                              methods=["GET"], include_in_schema=False)
            log.info("Подписка: доп. маршрут /%s/{device_id} активен", _sp)
        except Exception as e:
            log.warning("Не зарегистрирован маршрут подписки /%s: %s", _sp, e)
    try:
        yield
    finally:
        # Уборка multiprocess-метрик: удаляет gauge-файлы ЭТОГО pid. Без этого
        # каталог PROMETHEUS_MULTIPROC_DIR рос с каждым рестартом воркера, а
        # /metrics mmap'ит все файлы каталога → ответ деградирует.
        metrics.mark_process_dead()
        await app.state.db.close()


# Sprint 1.D.1: multiprocess metrics dir для multi-worker uvicorn.
# Вызвать ДО создания app — чтобы prometheus_client подцепил env var.
metrics.init_multiprocess_dir()
# Лог снимка состояния prometheus_client — нужно для диагностики
# 'почему мои счётчики не пишутся в .db'. Видно в journalctl -u sihaweb.
try:
    log.info("metrics state: %s", metrics.diagnose_state())
except Exception as e:
    log.warning("metrics diagnose_state failed: %s", e)

# Swagger/ReDoc/OpenAPI наружу НЕ отдаём: домены обслуживают клиентов, а схема
# API — готовая карта всех эндпоинтов для сканеров. В проекте /docs нигде не
# используется (аудит дек-2026: публично отдавалось 75 КБ openapi.json).
app = FastAPI(title="SihaVPN Cabinet", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
# Sprint 5.A: security headers middleware (HSTS, CSP на HTML, anti-clickjacking).
app.middleware("http")(security_headers.security_headers_middleware)
# Sprint 1.A.5c: admin_router больше НЕ подключается к sihaweb.
# Админка живёт в отдельном процессе sihaadmin (admin_app.py на :8001).
# Nginx роутит /admin/* → :8001, всё прочее → :8000 (этот процесс).
# Изоляция: компрометация публичных эндпоинтов /api/* /sub/* в sihaweb
# не даёт автомата доступа к admin-руту в том же процессе.


# ──────────── CSRF (Sprint 3.A.3) ────────────
# Double-submit cookie pattern:
#   - GET /api/csrf → выдаёт токен в JSON (для JS) и в HTTP-only=false cookie
#   - JS читает cookie, на каждый state-changing POST шлёт X-CSRF-Token header
#   - csrf_middleware проверяет header == cookie + подпись токена
# CSRF-токен — ОСНОВНАЯ защита (double-submit). SameSite session-cookie — лишь
# defense-in-depth; поэтому его можно ослабить до None ради Telegram-webview,
# не теряя реальную CSRF-защиту (см. _session_samesite ниже).
CSRF_COOKIE_NAME = "siha_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"


def _session_samesite() -> str:
    """SameSite для сессионной куки. На проде (https) — `none`, чтобы ЛК
    открывался внутри cross-site iframe Telegram Desktop (меню-кнопка «Сайт» —
    Telegram Web App): `Lax` не отправляется в cross-site iframe → юзер лендил
    на логин. CSRF держит подписанный double-submit токен (csrf_middleware),
    не SameSite. На локалке (http) — `lax`: браузер отвергает `None` без
    `Secure`, а iframe-сценария там нет."""
    return "none" if config.CABINET_BASE_URL.startswith("https") else "lax"

# Эндпоинты которые НЕ требуют CSRF:
#   - webhooks от платёжных провайдеров (платега не знает наш токен)
#   - pre-auth эндпоинты (юзер ещё без сессии, CSRF бессмысленен)
#   - /api/csrf сам (это issuer)
_CSRF_EXEMPT_PREFIXES = (
    "/api/payment/webhook/",
    "/api/platega/webhook",
    "/api/csrf",
    "/api/auth/register",
    "/api/auth/verify",
    "/api/auth/login",
    "/api/auth/google",        # pre-auth: вход через Google (id_token в теле)
    "/api/auth/resend_code",   # тоже pre-auth
    "/api/auth/tgwebapp",      # Telegram Main Mini App: юзер ещё без сессии,
                               # подпись держит сам Telegram (initData от бота)
    "/api/node-notify",        # реле TG для нод appaz-vpn (bridge): machine-to-machine,
                               # авторизация — deploy-токен ноды (не cookie-сессия),
                               # поэтому CSRF-куки тут нет и быть не может.
    "/api/node/",              # саморегистрация ноды (enroll-exit/enroll-bek/token-auth):
                               # ТОЖЕ machine-to-machine (деплой-токен + HMAC-тикет в теле/
                               # заголовке, не cookie-сессия) → CSRF-куки нет. Без этого
                               # enroll падал «CSRF токен отсутствует» (HTTP 403, ноя-2026).
    # ВАЖНО: /api/support/* НЕ в исключениях. Сессионная кука SameSite=None
    # (нужна для iframe Telegram) долетает на cross-site POST, поэтому без CSRF
    # сторонний сайт мог бы ОТ ИМЕНИ залогиненного юзера слать сообщения/грузить
    # файлы в поддержку (impersonation в приватном форуме владельца). Виджет сам
    # бутстрапит siha_csrf (GET /api/csrf) и шлёт X-CSRF-Token на open/message/
    # upload; аноним-open вдобавок прикрыт Turnstile + строгим IP-rate-limit.
)


@app.middleware("http")
async def csrf_middleware(request: Request, call_next):
    """Проверка CSRF на state-changing запросах к /api/*. Защита dependent
    на cookie sessions — для эндпоинтов которые не требуют сессии,
    включены в _CSRF_EXEMPT_PREFIXES."""
    if (
        request.method in ("POST", "PUT", "DELETE", "PATCH")
        and request.url.path.startswith("/api/")
        and not any(request.url.path.startswith(p) for p in _CSRF_EXEMPT_PREFIXES)
    ):
        header_token = request.headers.get(CSRF_HEADER_NAME, "")
        cookie_token = request.cookies.get(CSRF_COOKIE_NAME, "")
        if not header_token or not cookie_token:
            log.warning("CSRF reject: %s %s — missing header/cookie",
                        request.method, request.url.path)
            return JSONResponse(
                {"status": "error", "msg": "CSRF токен отсутствует. Обновите страницу."},
                status_code=403,
            )
        if not hmac.compare_digest(header_token, cookie_token):
            log.warning("CSRF reject: %s %s — header != cookie",
                        request.method, request.url.path)
            return JSONResponse(
                {"status": "error", "msg": "CSRF токен не совпал. Обновите страницу."},
                status_code=403,
            )
        if not auth.verify_csrf_token(cookie_token):
            log.warning("CSRF reject: %s %s — invalid signature",
                        request.method, request.url.path)
            return JSONResponse(
                {"status": "error", "msg": "CSRF токен невалиден. Обновите страницу."},
                status_code=403,
            )
    return await call_next(request)


@app.get("/api/csrf")
async def issue_csrf_endpoint():
    """Выдать свежий CSRF-токен. JS-код в HTML делает fetch('/api/csrf') при
    загрузке страницы и сохраняет токен. samesite=none на https (иначе кука не
    долетит в cross-site iframe Telegram Desktop → POST-действия в ЛК-webview
    падают с CSRF 403). Защита double-submit не страдает: атакующий всё равно
    НЕ может прочитать значение куки, чтобы подделать X-CSRF-Token header."""
    token = auth.issue_csrf_token()
    resp = JSONResponse(
        {"token": token},
        # ИСПРАВЛЕНИЕ: Запрещаем кэшировать этот ответ. Safari на iOS (и иногда прокси)
        # любят кэшировать GET-запросы. Если закэшируют, токен перестанет обновляться
        # при возврате с Platega, и вылезет ошибка "CSRF токен отсутствует".
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"}
    )
    resp.set_cookie(
        CSRF_COOKIE_NAME, token,
        httponly=False,   # JS должен прочитать cookie
        samesite=_session_samesite(),
        secure=True,
        path="/",
        max_age=24 * 3600,
    )
    return resp

# Sprint 1.D.1: авто-instrumentation HTTP-роутов
# (http_requests_total, http_request_duration_seconds — с labels по handler).
# /metrics endpoint вынесен ниже отдельно — Instrumentator.expose() умеет
# только single-process REGISTRY, нам нужен multiprocess collector.
_instrumentator = Instrumentator(
    should_group_status_codes=True,    # 2xx/4xx/5xx вместо точных кодов = меньше cardinality
    should_ignore_untemplated=True,    # игнорируем 404-маршруты
    excluded_handlers=["/metrics", "/health", "/health/ready"],
)
_instrumentator.instrument(app)


@app.get("/metrics", include_in_schema=False)
async def _metrics(request: Request):
    """Prometheus-format метрики. В multi-worker режиме (PROMETHEUS_MULTIPROC_DIR
    задан) — агрегирует значения по всем worker-процессам.

    Агрегация уходит в отдельный ПОТОК и кэшируется на METRICS_CACHE_TTL_SEC
    (`metrics.metrics_response_body_cached`). Раньше она выполнялась синхронно
    в корутине и mmap'ила ВСЕ .db файлы каталога → блокировка event loop на
    десятки-сотни мс, растущая с числом файлов; а эндпоинт без auth делал эту
    дорогую операцию доступной кому угодно (amplification-DoS + утечка
    бизнес-метрик). `METRICS_ALLOW_IPS`, если задан, ограничивает источники.
    """
    if not metrics.metrics_access_allowed(_real_ip(request)):
        # 404, а не 403 — не подтверждаем существование эндпоинта.
        return Response(status_code=404)
    body, content_type = await metrics.metrics_response_body_cached()
    return Response(content=body, media_type=content_type)


@app.get("/health", include_in_schema=False)
async def _health():
    """Liveness-проба для nginx/мониторинга. Не трогает БД, просто 200.
    Отвечает «жив ли процесс» — если /health 500, перезапустить процесс."""
    return {"status": "ok"}


@app.get("/health/ready", include_in_schema=False)
async def _health_ready():
    """Readiness-проба: реальные проверки зависимостей. 503 если что-то
    не доступно — nginx-upstream может вывести этот worker из ротации.
    Проверяем:
      • Postgres: SELECT 1 (~1ms)
      • Redis sub_cache: PING (~1ms)
    Xray-панели НЕ проверяем — они на удалённых хостах, проверка может
    тянуться секунды; для них есть собственные probes."""
    issues = []
    # DB
    try:
        async with app.state.db.acquire() as conn:
            await conn.fetchval("SELECT 1")
    except Exception as e:
        issues.append(f"db: {type(e).__name__}: {e}")
    # Redis (sub_cache db)
    try:
        r = await sub_cache._get_redis()
        await r.ping()
    except Exception as e:
        issues.append(f"redis: {type(e).__name__}: {e}")
    if issues:
        return JSONResponse(
            {"status": "degraded", "issues": issues}, status_code=503,
        )
    return {"status": "ready"}


class DeviceCreate(BaseModel):
    token: str
    os: str = "any"
    name: str
    plan_id: int | None = None  # если не указан — берётся дефолтный (Standard)
    user_count: int | None = None  # число пользователей (тир) для месячного обход-тарифа


class DeviceManage(BaseModel):
    token: str
    device_id: str
    new_name: str = ""


class DevicePlanChange(BaseModel):
    token: str
    device_id: str
    new_plan_id: int


class DeviceUserCount(BaseModel):
    token: str
    device_id: str
    user_count: int


class DeviceAutoRenew(BaseModel):
    token: str
    device_id: str
    enabled: bool


class DeviceBuyGb(BaseModel):
    token: str
    device_id: str
    gb: int | None = None  # None → дефолтный пак (gb_pack_size)


class PaymentCreate(BaseModel):
    token: str
    amount: float
    # id способа из реестра payment_methods.json (ЛК показывает выбор только тем, кому
    # включён `PAYMENT_METHOD_PICKER_USERS`). Пусто → как раньше: метод выбирается
    # на форме провайдера.
    method: str | None = None


class RefundRequest(BaseModel):
    token: str
    amount: float
    reason: str = ""


class PromoActivate(BaseModel):
    code: str
    token: str = ""  # опциональный magic-token (для legacy-flow из старых ссылок)


class PartnerPromoConfirm(BaseModel):
    code: str
    action: str = "new"          # 'new' | 'extend'
    device_id: str = ""          # для action='extend'
    os: str = "Android"          # для action='new' — ОС нового устройства (app-picker/store)
    token: str = ""


class EmailRegister(BaseModel):
    email: str
    password: str
    password_confirm: str
    captcha_token: str = ""
    captcha_answer: str = ""
    turnstile_token: str = ""
    # REG-043 рефералка v2: user_short инвайтера из ?ref=<short> URL-параметра.
    # Опционально; пустая строка трактуется как «без реферала».
    ref: str = ""


class EmailVerify(BaseModel):
    email: str
    code: str


class EmailLogin(BaseModel):
    email: str
    password: str
    captcha_token: str = ""
    captcha_answer: str = ""
    turnstile_token: str = ""


class GoogleAuth(BaseModel):
    credential: str = ""   # id_token (JWT) от Google Identity Services
    ref: str | None = None  # реф-ссылка (user_short) — атрибуция реферера, как email-флоу


class PasswordChange(BaseModel):
    """REG-013 smart password change. current_password опционален: если у юзера
    password_hash IS NULL (свежая reactivation / TG-only) — поле не требуется
    и фронт его скрывает. Backend перепроверяет это инвариант независимо от UI."""
    current_password: str = ""
    new_password: str
    new_password_confirm: str


class LinkEmailRequest(BaseModel):
    """REG-019: TG-only юзер привязывает email через ЛК. На указанный email
    отправляется OTP-код, после ввода в LinkEmailConfirm — email/password
    привязываются к session_uid + antifraud bonus-flags (см. attach_tg_via_token)."""
    email: str
    password: str
    password_confirm: str


class LinkEmailConfirm(BaseModel):
    email: str
    code: str


class TgWebAppAuth(BaseModel):
    """Main Mini App «Open»: фронт-лоадер /tgapp шлёт сюда сырой initData из
    URL-фрагмента webview. Бэкенд проверяет подпись бота и заводит сессию."""
    init_data: str


# Sprint 2.B: _real_ip → utils.real_ip (общий хелпер с admin_panel/bot).
_real_ip = utils.real_ip


async def _is_vpn_server_ip(conn, ip: str) -> bool:
    """True если ip совпадает с host любого активного VPN-сервера. Нужно
    чтобы не считать визиты, когда юзер подключён к собственному VPN и
    /sub летит исходящим IP сервера."""
    if not ip:
        return False
    rows = await conn.fetch("SELECT host FROM servers WHERE is_active = TRUE")
    return any((r["host"] or "") == ip for r in rows)


_SUBNET_COUNT_SQL = """
    SELECT COUNT(DISTINCT
        CASE WHEN family(ip::inet) = 4
             THEN host(network(set_masklen(ip::inet, $2)))
             ELSE host(network(set_masklen(ip::inet, $3)))
        END
    ) FROM device_ip_log
    WHERE device_id = $1
      AND last_seen_at > NOW() - INTERVAL '{window} days'
"""


async def _track_device_ip_db(conn, device_id: str, ip: str) -> int:
    """DB-fallback для подсчёта уникальных подсетей (когда Redis недоступен
    или IP серверный/exempt). Используется только если sub_cache.track_ip
    вернул 0 (ошибка Redis) — основной путь идёт через Redis ZSET.

    Sliding window: IP с last_seen_at старше окна не считаются — юзеры
    с CGNAT/мобильной сетью могут «продышаться» через SUB_IP_WINDOW_DAYS.
    Счёт идёт по DISTINCT subnet (см. SUB_IP_GROUP_PREFIX_V4/V6) — иначе
    мобильный юзер на смене IP быстро упирался в лимит.
    """
    sql = _SUBNET_COUNT_SQL.format(window=config.SUB_IP_WINDOW_DAYS)
    if not ip or ip in config.SUB_EXEMPT_IPS or await _is_vpn_server_ip(conn, ip):
        return await conn.fetchval(
            sql, device_id,
            config.SUB_IP_GROUP_PREFIX_V4, config.SUB_IP_GROUP_PREFIX_V6,
        ) or 0
    await conn.execute(
        """INSERT INTO device_ip_log (device_id, ip)
           VALUES ($1, $2)
           ON CONFLICT (device_id, ip) DO UPDATE SET last_seen_at = NOW()""",
        device_id, ip,
    )
    return await conn.fetchval(
        sql, device_id,
        config.SUB_IP_GROUP_PREFIX_V4, config.SUB_IP_GROUP_PREFIX_V6,
    ) or 0


# ── fp ПО УСТРОЙСТВУ (serve-time, поверх кэша; за флагом SUB_FP_PER_DEVICE_ENABLED) ──
# Правила fp (пер-шаблон + глоб-fallback) кэшируются В ПРОЦЕССЕ на короткий TTL (меняются
# редко, 1 дешёвый DB-запрос на воркер раз в _FP_RULES_TTL) — НЕ ходим в Redis/БД на каждый
# /sub. round-robin продвигается НА КАЖДОЕ ПОДКЛЮЧЕНИЕ в порядке тела (fp_sequencer).
# РОЛЛИНГ МЕЖДУ ЗАПРОСАМИ: счётчик пер-(key,os,app) живёт в процессе (_fp_rr) и продвигается
# на число пройденных подключений → следующий /sub (того же/другого устройства на этом воркере)
# ПРОДОЛЖАЕТ round-robin с места прошлого, а не стартует с 0 (раскладка вращается между
# рефрешами). Per-worker, сбрасывается на рестарт — ок (цель: равномерность + вариативность,
# не строгая глобальная синхронизация). Итог: подмена fp НЕ пересобирает тело и не делает I/O.
_FP_RULES_TTL = 30.0
_fp_rules_cache: dict = {"ts": 0.0, "map": {}}   # {ts, map:{tpl_id|0 -> [rules]}}
_fp_rr: dict = {}                                # {(key,os,app) -> позиция round-robin}


async def _fp_rules_snapshot() -> dict:
    """Карта {template_id|0 -> распарсенные fp-правила} из БД, кэш в процессе на TTL.
    Ключ 0 — глобальный fallback (инбаунды без маркера @tpl). Пусто / сбой → {} (fp не
    трогаем). Один запрос на воркер раз в _FP_RULES_TTL."""
    now = time.monotonic()
    if _fp_rules_cache["map"] and (now - _fp_rules_cache["ts"]) < _FP_RULES_TTL:
        return _fp_rules_cache["map"]
    try:
        async with app.state.db.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, is_fallback, fp_rules_json FROM connection_templates")
        m: dict = {}
        for r in rows:
            rules = conn_templates.parse_fp_rules(r["fp_rules_json"])
            if not rules:
                continue
            m[0 if r["is_fallback"] else int(r["id"])] = rules
        _fp_rules_cache["map"] = m
        _fp_rules_cache["ts"] = now
        return m
    except Exception as e:                       # noqa: BLE001 — fp не критичен
        log.warning("fp rules snapshot fail-soft: %s", e)
        return _fp_rules_cache.get("map") or {}


async def _apply_fp_to_body(content: str, fmt: str, request: Request) -> str:
    """Подменить uTLS-fp в ГОТОВОМ теле /sub под ОС/приложение УСТРОЙСТВА-ЗАПРОСА (одно тело =
    много устройств). round-robin продвигается НА КАЖДОЕ ПОДКЛЮЧЕНИЕ в порядке тела
    (fp_sequencer): по весам `chrome:3,qq:1,android:2` подключения 0,1,2→chrome, 3→qq,
    4,5→android. Пер-шаблон правила по маркеру @tpl (свой счётчик, исключает глобальные),
    иначе глоб-fallback (ключ 0). РОЛЛИНГ: старт round-robin берётся из _fp_rr[(key,os,app)] и
    после отдачи продвигается на число пройденных подключений → следующий /sub вращает
    раскладку дальше. Fail-soft → исходное тело."""
    rules_map = await _fp_rules_snapshot()
    if not rules_map:
        return content
    ua = request.headers.get("user-agent", "")
    os_ = conn_templates.os_from_ua(ua)
    app_ = xray_json.client_kind_from_ua(ua)

    def _start(key):
        return _fp_rr.get((key, os_, app_), 0)

    pick = conn_templates.fp_sequencer(rules_map, os_, app_, _start)
    out = conn_templates.apply_fp_per_device(content, fmt, pick)
    # Сдвигаем базу на число пройденных подключений (round-robin переживает запрос).
    for key, cnt in getattr(pick, "consumed", {}).items():
        if cnt:
            _fp_rr[(key, os_, app_)] = _start(key) + cnt
    return out


# UA-тип клиента (client_kind_from_ua) → ключ приложения в apps.json (для link_slots).
_KIND_TO_APP = {"incy": "incy", "happ": "happ", "generic": "v2raytun"}


async def _user_auth_methods(user_id: int | None) -> tuple[bool, bool]:
    """(has_tg, has_web_login) юзера — способы входа, для «умных» кнопок карточки
    подписки (SUB_LINK_SMART_ENABLED). Второй флаг = есть ли ВЕБ-вход (почта ИЛИ
    привязанный Google): для TG-only юзера без веб-входа «Сайт» бесполезен (не
    войти) → отдаём бота; с Google он МОЖЕТ войти на сайте → отдаём сайт. Считается
    на cache-miss и кладётся в кэш-запись (на cache-hit в БД не ходим). Фолбэк →
    (False, False)."""
    if not user_id:
        return (False, False)
    try:
        async with app.state.db.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT tg_id, email, google_id FROM users WHERE user_id = $1",
                int(user_id))
    except Exception as e:                       # noqa: BLE001 — кнопки не критичны
        log.warning("sub auth-methods uid=%s: %s", user_id, e)
        return (False, False)
    if not row:
        return (False, False)
    has_web_login = bool((row["email"] or "").strip()) or row["google_id"] is not None
    return (row["tg_id"] is not None, has_web_login)


async def _build_sub_response(
    *,
    content: str,
    expires_at_unix: int | None,
    stopped: bool,
    request: Request,
    apply_fp: bool = False,
    has_tg: bool | None = None,
    has_email: bool | None = None,
    happ_routing: str | None = None,
    announce_override: str | None = None,
    title_override: str | None = None,
    banner_text: str | None = None,
    banner_button: str | None = None,
    total_bytes: int = 0,
    used_bytes: int = 0,
    content_type: str = "text/plain; charset=utf-8",
) -> Response:
    """Готовый Response с общей шапкой /sub. Покрывает V2Box/HAPP/
    Hiddify/V2RayTun:
      • profile-title / profile-update-interval — все клиенты
      • subscription-userinfo expire=<unix> — все, «Истекает: ДД.ММ»
      • support-url / profile-web-page-url — Hiddify TG-кнопки
      • announce / announce-url — «Важно»-блок (Hiddify-Next), текст
        редактируется через bot_messages.subscription_announce
      • banner-text / banner-* — заметная плашка (INCY-премиум), шлём
        только при UA=incy; используется для HWID-блока

    ASCII headers идут через обычный init_headers (latin-1). announce
    содержит кириллицу — передаётся **UTF-8 raw bytes** через
    response.raw_headers.append, обходя latin-1 валидацию starlette.
    Это нестрого по RFC 7230, но на практике все целевые клиенты
    корректно парсят UTF-8 в header value (точно так же ElbrusWay
    VPN и другие отдают свой Russian announce).

    stopped=True → expire=NOW()-1d (UI «истекло»), title с суффиксом
    'Top up balance', update-interval=1 (быстрее подхватит unstop
    после оплаты).
    """
    # Все 5 настроек подписки тянутся из sub_settings (БД, hot-reload через
    # pub/sub). Пустые значения → fallback на config-default (env).
    if stopped:
        title = await sub_settings.get("profile_title_stopped")
        # 1 час hardcoded для stopped — быстрее подхватит unstop после
        # оплаты, чем дефолтные 24ч. Не настраиваем через UI: это
        # техническое требование, а не product-конфиг.
        update_interval = "1"
        expire_ts = int(time.time()) - 86400
    else:
        title = await sub_settings.get("profile_title")
        update_interval = await sub_settings.get(
            "profile_update_interval",
            str(config.SUB_PROFILE_UPDATE_INTERVAL),
        )
        # expire=0 = «бессрочно» в спецификации; ставим 0 если нет устройств.
        expire_ts = expires_at_unix if expires_at_unix else 0

    # title_override — для «системных» ответов (например, HWID-блок), чтобы имя
    # профиля говорило по делу, а не «пополните баланс» из stopped-заголовка.
    if title_override:
        title = title_override

    web_page_url = await sub_settings.get("web_page_url", config.SUB_WEB_PAGE_URL)
    # Кнопки карточки подписки — ПО ТИПУ КЛИЕНТА (SUB_SUPPORT_BUTTONS_V2, деф. True):
    # «Поддержка» (support-url, INCY/HAPP) → бот поддержки; «Канал/Бот» форков
    # (announce-url у incy/happ) → ВПН-бот; v2raytun (generic) читает ТОЛЬКО
    # announce-url — его единственная бот-ссылка → бот поддержки. banner → ВПН-бот.
    # legacy (флаг OFF): всё = sub_settings.support_url (прежнее поведение, откат).
    _kind_btn = xray_json.client_kind_from_ua(request.headers.get("user-agent", ""))
    _support_bot = await sub_settings.get("support_url", config.SUPPORT_URL)
    _btns = xray_json.subscription_button_urls(
        _kind_btn, _support_bot, config.BOT_URL,
        v2=config.SUB_SUPPORT_BUTTONS_V2,
        legacy_url=(await sub_settings.get("support_url", config.BOT_URL)))
    support_url = _btns["support"]  # совместимость с нижним кодом (announce/banner — из _btns)
    # «Умные» ссылки (SUB_LINK_SMART_ENABLED): НАБОР кнопок по способам входа юзера
    # (has_tg/has_email) × числу слотов приложения (apps.json link_slots). Только
    # TG→бот; только почта→сайт; оба → 1=сайт, 2=бот+сайт, 3=сайт+бот+бот поддержки.
    # Сайт = CABINET_BASE_URL (лендинг сразу открывает вход, БЕЗ токенов). Пустой
    # заголовок → кнопка скрыта. Чистая логика — stores.sub_buttons (тест=бой).
    smart_buttons = (config.SUB_LINK_SMART_ENABLED
                     and has_tg is not None and has_email is not None)
    if smart_buttons:
        _slots = app_registry.link_slots(_KIND_TO_APP.get(_kind_btn, _kind_btn))
        # «Сайт» → лендинг с ?login=1 (сразу открывает модалку входа, без токенов).
        _site_login = f"{config.CABINET_BASE_URL.rstrip('/')}/?login=1"
        _h = sub_buttons.sub_button_urls(
            _kind_btn, bool(has_tg), bool(has_email), _slots,
            site_url=_site_login, bot_url=config.BOT_URL,
            support_url=_support_bot)
        support_url = _h["support"]
        web_page_url = _h["web_page"]
        _btns["announce"] = _h["announce"]
        _btns["banner"] = config.BOT_URL
    elif config.SUB_LOGIN_LINK_ENABLED:
        # SUB_LOGIN_LINK_ENABLED (легаси-упрощение): все кнопки → САЙТ (лендинг).
        # Лендинг сам делает cookie→ЛК, иначе форма входа. Ссылка НЕ авторизует.
        _login_url = config.CABINET_BASE_URL
        support_url = _login_url
        web_page_url = _login_url
        _btns["announce"] = _login_url
        _btns["banner"] = _login_url
    ascii_headers = {
        "Content-Type": content_type,
        # no-store — тело подписки ПЕРСОНАЛЬНОЕ и РАЗНОЕ по типу клиента
        # (INCY/HAPP/v2raytun — geo/inbounds/формат). При раздаче через CDN (Часть 2:
        # /<SUB_PATH>/) это защищает от кэширования промежуточным CDN по URL без учёта
        # UA (иначе второму приложению устройства прилетел бы чужой формат). Клиенты
        # заголовок игнорируют (перечитывают по profile-update-interval). Наш серверный
        # кэш (Redis, пер-kind) — отдельный, на него не влияет.
        "Cache-Control": "no-store",
        "profile-update-interval": update_interval,
        # total/download — квота обход-тарифа (ГБ) и потраченное (обновляется на
        # каждом /sub-miss, кэш 60с). total=0 → безлимит (клиент покажет ∞).
        # upload не считаем (обход-квота — суммарный трафик в download-канале).
        "subscription-userinfo": (
            f"upload=0; download={int(used_bytes or 0)}; "
            f"total={int(total_bytes or 0)}; expire={expire_ts}"
        ),
        "Content-Disposition": "attachment; filename=sub.txt",
    }
    # support-url / profile-web-page-url: в «умном» режиме пустое значение =
    # кнопку НЕ показываем (заголовок не отдаём); в легаси — всегда отдаём.
    if support_url or not smart_buttons:
        ascii_headers["support-url"] = support_url
    if web_page_url or not smart_buttons:
        ascii_headers["profile-web-page-url"] = web_page_url
    # routing-заголовок понимают оба форка (INCY и HAPP), не только HAPP.
    # Раньше гейт был "happ" → на INCY маршрутизация не работала вовсе.
    if happ_routing and xray_json.client_supports_routing_header(
        request.headers.get("user-agent", "")
    ):
        ascii_headers["routing"] = happ_routing
    # fp ПО УСТРОЙСТВУ (serve-time): подменяем uTLS-fp в теле под UA ЗАПРОСА, ПОВЕРХ кэша
    # (тело не пересобирается, на ноды не ходим). Только реальные подписки (apply_fp=True из
    # cache-hit/свежего билда), не stub/hwid/lifeline. Деф. off (SUB_FP_PER_DEVICE_ENABLED).
    if apply_fp and content and config.SUB_FP_PER_DEVICE_ENABLED:
        _fp_fmt = "json" if "json" in (content_type or "") else "plain"
        content = await _apply_fp_to_body(content, _fp_fmt, request)
    response = Response(content=content, headers=ascii_headers)
    # profile-title через base64-префикс (конвенция 3x-ui) — позволяет
    # эмодзи 🛡️ и кириллицу в title без падения uvicorn-валидации.
    title_b64 = base64.b64encode(title.encode("utf-8")).decode("ascii")
    response.raw_headers.append(
        (b"profile-title", f"base64:{title_b64}".encode("ascii")),
    )
    # announce_override (напр. HWID-блок) имеет ПРИОРИТЕТ над обычным
    # рекламным subscription_announce — юзер должен увидеть именно ошибку.
    announce_text = announce_override or await bc.get_message("subscription_announce")
    if announce_text:
        # Конвенция 3x-ui: префикс "base64:<...>" — клиенты (V2RayTun,
        # Hiddify-Next, HAPP, V2Box) видят префикс и декодируют. Это
        # пробивает две проблемы разом: (1) uvicorn HEADER_VALUE_RE
        # отвергает \n и control bytes — в base64 их нет; (2) кириллица
        # без транслитерации — UTF-8 кодируется внутрь base64. Юзер
        # пишет multi-line кириллицу/латиницу в админке, клиент видит
        # с переносами строк.
        encoded = base64.b64encode(announce_text.encode("utf-8")).decode("ascii")
        response.raw_headers.append(
            (b"announce", f"base64:{encoded}".encode("ascii")),
        )
        # announce-url делает текст кликабельным. В «умном» режиме пустой URL =
        # не отдаём (текст-объявление остаётся, но без ссылки-кнопки).
        if _btns["announce"] or not smart_buttons:
            response.raw_headers.append(
                (b"announce-url", _btns["announce"].encode("ascii")),
            )
    # INCY-премиум: banner-text — заметная красная плашка поверх карточки
    # подписки (виднее, чем announce). Шлём ТОЛЬКО INCY (UA содержит "incy");
    # у не-INCY этого заголовка нет в спеке — announce остаётся основным путём.
    # У не-премиум INCY заголовок игнорируется — announce тоже отработает.
    # Текст/кнопка редактируются в админке (hwid_block_banner*). base64 —
    # обязателен для кириллицы (HTTP header value не несёт non-ASCII).
    if banner_text and "incy" in request.headers.get("user-agent", "").lower():
        b_enc = base64.b64encode(banner_text.encode("utf-8")).decode("ascii")
        response.raw_headers.append(
            (b"banner-text", f"base64:{b_enc}".encode("ascii")),
        )
        response.raw_headers.append((b"banner-bg-color", b"#E53E3E"))  # красный = ошибка
        if banner_button:
            bb_enc = base64.b64encode(banner_button.encode("utf-8")).decode("ascii")
            response.raw_headers.append(
                (b"banner-button-text", f"base64:{bb_enc}".encode("ascii")),
            )
            response.raw_headers.append(
                (b"banner-button-url", _btns["banner"].encode("ascii")),
            )
    # ── INCY hide-url (docs/apps/incy/app-management.md) ──
    # Прячет URL подписки от Share/Copy/QR/backup ВНУТРИ приложения — конфиг
    # нельзя выгрузить/переслать. Работает без ключа и без API. Заголовок с
    # наивысшим приоритетом (перекрывает #hide-url в теле). Только UA=incy,
    # за флагом SUB_INCY_HIDE_URL (дефолт вкл). Значение ASCII → raw-заголовок.
    if config.SUB_INCY_HIDE_URL and "incy" in request.headers.get("user-agent", "").lower():
        response.raw_headers.append((b"hide-url", b"1"))
    # ── INCY no-limit-enabled (docs/apps/incy/app-management.md) ──
    # Память-экономный режим Network Extension на iOS: держит фоновый процесс под
    # лимитом 50 МБ, чтобы наш xhttp-обход не убивался системой (VPN не отваливается).
    # Только ВКЛючает (ручной выбор юзера не трогает); Android/Desktop игнорируют.
    # Только UA=incy, за флагом SUB_INCY_NO_LIMIT (дефолт вкл).
    if config.SUB_INCY_NO_LIMIT and "incy" in request.headers.get("user-agent", "").lower():
        response.raw_headers.append((b"no-limit-enabled", b"1"))
    # ── HAPP управление через подписку (happ.su → dev-docs/app-management) ──
    # Карта HAPP_SUB_HEADERS (business_settings, JSON {header:value}) → заголовки
    # HAPP-клиенту: MTU (xray-tun-enable+xray-tun-mtu против дропа крупных UDP-пакетов
    # в играх), tun-type, custom-tunnel-config (десктоп-MTU), mux/sniffing и т.п.
    # Деф. выкл; только UA=happ. Санитизация — xray_json.happ_sub_headers (ASCII, без CRLF).
    if config.HAPP_SUB_HEADERS_ENABLED and "happ" in request.headers.get("user-agent", "").lower():
        for _hn, _hv in xray_json.happ_sub_headers(config.HAPP_SUB_HEADERS):
            response.raw_headers.append((_hn.encode("ascii"), _hv.encode("ascii")))
    # ── Per-app split tunneling (docs/apps/incy/app-management.md:264) ──
    # INCY-Android читает три заголовка и переопределяет пользовательский
    # per-app список. HAPP/v2raytun/iOS их не понимают → выдаём ТОЛЬКО
    # UA=incy, чтобы не тратить header-байты и не путать логи. INCY-Desktop
    # читает те же заголовки, но per-app у него — только через UI (клиент
    # сам проигнорирует). Значение per_app_enable="0" мы НЕ отправляем:
    # выключить чужой per-app без явного product-решения — плохо для UX;
    # если владельцу сервиса надо принудительно выключить, он поставит
    # per_app_list пустым (тогда мы просто не пошлём заголовки).
    if "incy" in request.headers.get("user-agent", "").lower():
        enable = await sub_settings.get("per_app_enable")
        pkgs = await sub_settings.get("per_app_list")
        if enable == "1" and pkgs:
            mode = (await sub_settings.get("per_app_mode")) or "bypass"
            response.raw_headers.append((b"per-app-proxy-enable", b"1"))
            response.raw_headers.append((b"per-app-proxy-mode", mode.encode("ascii")))
            # CSV без base64: package names — ASCII, кириллицы нет, длина ~2КБ
            # укладывается в стандартный header-лимит nginx (8КБ).
            response.raw_headers.append(
                (b"per-app-proxy-list", pkgs.encode("ascii")),
            )
    return response


# ─── 8.3.3 Pull-based GC: fire-and-forget корутин для удаления клиента со
# старых серверов после физического pull'а подписки. Держим глобальный set
# ссылок на активные задачи, чтобы event loop не собрал их GC'ом до
# завершения (asyncio.create_task возвращает task, но без owner'а task
# считается finalizable даже в running состоянии). ─────────────────────
_PULL_GC_TASKS: set[asyncio.Task] = set()


async def _pull_gc_remove(device_id: str, email: str, server_ids: set[int]) -> None:
    """Реально снимает клиента с указанных серверов и enqueue'ит упавшие
    в xray_retry. Fail-soft: любая ошибка попадает в WARN-лог, но не
    поднимается наверх — задача fire-and-forget.

    Обновление synced_server_ids уже сделано СИНХРОННО в get_subscription
    ПЕРЕД запуском этой задачи — если panel-remove упадёт, отправляем
    в retry-mesh; при следующем /sub мы уже не будем повторно GC'ить
    эти же ID (synced := assigned уже произошло)."""
    try:
        failed = await xray_api.remove_client_by_email(
            email, servers_filter=server_ids,
        )
        if failed:
            pool = await db.get_pool()
            async with pool.acquire() as conn:
                from panel import xray_retry as _xr

                for sid in failed:
                    await _xr.enqueue_op(
                        conn, "remove", sid, email,
                        error="pull-gc remove failed",
                    )
            log.info(
                "Pull-based GC %s: %d панелей упали, поставлены в retry",
                device_id, len(failed),
            )
    except Exception as e:
        log.warning("Pull-based GC %s: неожиданная ошибка: %s", device_id, e)


def _fire_and_forget_gc(device_id: str, email: str, server_ids: set[int]) -> None:
    """Запуск _pull_gc_remove без ожидания. Держим ссылку в _PULL_GC_TASKS
    до завершения, чтобы event loop не собрал task GC'ом."""
    task = asyncio.create_task(_pull_gc_remove(device_id, email, server_ids))
    _PULL_GC_TASKS.add(task)
    task.add_done_callback(_PULL_GC_TASKS.discard)


# ─── Телеметрия клиентских устройств (этап исследования) ─────────────────────
# Сырьё о каждом GET /sub складываем fire-and-forget: ответ клиенту не ждёт
# записи (нулевая задержка), а ошибка телеметрии не может уронить выдачу
# подписки. Держим ссылки на задачи, чтобы event loop не собрал их GC'ом.
_TELEMETRY_TASKS: set[asyncio.Task] = set()


def _capture_sub_telemetry(request: Request, device_id: str, real_ip: str) -> None:
    """Снимает метаданные запроса /sub и пишет их в фоне (fire-and-forget).

    Значения (заголовки, URL) снимаем СИНХРОННО здесь, пока request жив, и
    передаём в задачу простыми объектами — так фоновая корутина не держит
    ссылку на Request. Всё в try/except: телеметрия — вспомогательная, любой
    сбой на этом шаге не должен помешать отдать подписку."""
    if not config.SUB_TELEMETRY_ENABLED:
        return
    try:
        headers = dict(request.headers)
        user_agent = request.headers.get("user-agent")
        url = str(request.url)
        pool = request.app.state.db
    except Exception as e:  # noqa: BLE001 — снятие метаданных не должно падать
        log.debug("Телеметрия /sub: не удалось снять метаданные: %s", e)
        return
    task = asyncio.create_task(telemetry_store.record(
        pool, sub_id=device_id, user_agent=user_agent, ip=real_ip or None,
        url=url, raw_headers=headers,
    ))
    _TELEMETRY_TASKS.add(task)
    task.add_done_callback(_TELEMETRY_TASKS.discard)


# ─── Уведомления о подключении устройства к подписке (fire-and-forget) ────────
# «Подписка активирована» (первый /sub) и «добавлено новое устройство» (новый
# HWID-слот) шлём в фоне: ответ /sub не ждёт TG-отправки, а сбой уведомления не
# роняет выдачу. Держим ссылки на задачи, чтобы loop не собрал их GC'ом.
_CONNECT_NOTIFY_TASKS: set[asyncio.Task] = set()


def _connect_notify_done(task: "asyncio.Task") -> None:
    """Сняли ссылку на задачу + ЗАЛОГИРОВАЛИ её ошибку. Без этого сбой отправки
    (TG, шаблон сообщения, БД) тонул молча: «уведомление не пришло», а в логе
    sihaweb — ни строки (asyncio пишет «Task exception was never retrieved»
    только при сборке мусора, без контекста)."""
    _CONNECT_NOTIFY_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.warning("connect-notify: отправка не удалась: %s: %s",
                    type(exc).__name__, exc)


def _fire_connect_notify(coro) -> None:
    """Запуск notify-корутины без ожидания (fire-and-forget)."""
    try:
        task = asyncio.create_task(coro)
    except Exception as e:  # noqa: BLE001 — уведомление не должно ронять /sub
        log.debug("connect-notify: не удалось запланировать: %s", e)
        return
    _CONNECT_NOTIFY_TASKS.add(task)
    task.add_done_callback(_connect_notify_done)


# ─── Ленивая миграция vless-id длинный→HEX12 на нодах (анти-ТСПУ, fire-and-forget) ──
# На /sub-рефреше у устройства с длинным device_id (без client_uuid) запускаем в ФОНЕ
# миграцию vless-id на нодах длинный→HEX12 (device_service.migrate_node_uuid): НЕ блокируем
# ответ /sub (2 прохода по нодам = секунды, у клиента таймаут). URL (device_id) НЕ меняется;
# короткий id отдастся на СЛЕДУЮЩЕМ рефреше (client_uuid проставлен + кэш сброшен). Дедуп —
# Redis-лок на device_id (SET NX EX), чтобы параллельные /sub не запускали миграцию дважды
# (она идемпотентна, но лишний node-трафик ни к чему). Держим ссылки на задачи от GC.
_SHORT_MIG_TASKS: set[asyncio.Task] = set()
# Кап на параллельные фоновые миграции В ЭТОМ воркере: каждая держит conn пула на время
# node-I/O (~секунды). Без капа всплеск после включения флага (много /sub разом) мог бы
# выбрать пул. Лишние устройства мигрируют на последующих /sub, когда слот освободится.
_SHORT_MIG_MAX = 2


async def _short_migrate_bg(device_id: str, email: str,
                            servers_filter: set[int] | None) -> None:
    """Фоновая ленивая миграция vless-id на нодах (fire-and-forget). Берёт свой conn,
    зовёт device_service.migrate_node_uuid, снимает Redis-лок. Любая ошибка — в WARN,
    наверх не поднимается (не влияет на уже отданный /sub)."""
    try:
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            await device_service.migrate_node_uuid(conn, device_id, email, servers_filter)
    except Exception as e:  # noqa: BLE001
        log.warning("short_uuid bg dev=%s: %s", device_id, e)
    finally:
        try:
            await redis_store.delete(f"short_mig:{device_id}")
        except Exception:
            pass


def _fire_short_migration(device_id: str, email: str,
                          servers_filter: set[int] | None) -> None:
    """Запуск _short_migrate_bg без ожидания (fire-and-forget)."""
    try:
        task = asyncio.create_task(
            _short_migrate_bg(device_id, email, servers_filter))
    except Exception as e:  # noqa: BLE001 — миграция не должна ронять /sub
        log.debug("short_uuid: не удалось запланировать dev=%s: %s", device_id, e)
        return
    _SHORT_MIG_TASKS.add(task)
    task.add_done_callback(_SHORT_MIG_TASKS.discard)


# ─── Фоновая пересборка кэша /sub (Phase 3e, ноя-2026) ───────────────────────
# Несвежую (stale) запись НЕ пересобираем синхронно на горячем пути — клиент ждал бы
# медленный веер к панелям (через CDN-фронт это рвалось «неизвестным типом контента»,
# т.к. origin-таймаут CDN срабатывал раньше первого байта). Вместо этого ВСЕГДА отдаём
# last-good мгновенно, а пересборку гоним в фоне. Жёсткий потолок одновременных задач
# на воркер — защита 100к (при массовом флаше не плодим тысячи коннектов к панелям).
_SUB_WARM_TASKS: set[asyncio.Task] = set()
_SUB_WARM_INFLIGHT = 0   # число активных фоновых пересборок В ЭТОМ воркере (asyncio → без лока)


def _fire_sub_warm(request: Request, device_id: str) -> bool:
    """Фоновая пересборка кэша /sub (fire-and-forget). True — задача запущена; False —
    достигнут потолок SUB_BG_REBUILD_MAX_CONCURRENCY (клиент уже получил last-good,
    обновится на следующем опросе). Потолок+инкремент атомарны (asyncio: нет await между).
    Пер-устройство троттлит вызывающий (Redis-лок sub:rebuild:{id}). Сама пересборка идёт
    тем же _get_subscription_impl(warm=True): cached=None (форс-билд), БЕЗ телеметрии/HWID/
    IP/активации/GC/нотификаций — только построить конфиг и записать кэш."""
    global _SUB_WARM_INFLIGHT
    if not sub_swr.warm_admit(_SUB_WARM_INFLIGHT, config.SUB_BG_REBUILD_MAX_CONCURRENCY):
        return False
    _SUB_WARM_INFLIGHT += 1

    async def _run():
        global _SUB_WARM_INFLIGHT
        try:
            await _get_subscription_impl(request, device_id, warm=True)
        except Exception as e:  # noqa: BLE001 — фон не влияет на уже отданный ответ
            log.warning("sub warm rebuild dev=%s: %s", device_id, e)
        finally:
            _SUB_WARM_INFLIGHT -= 1

    try:
        task = asyncio.create_task(_run())
    except Exception as e:  # noqa: BLE001 — не должно ронять /sub
        _SUB_WARM_INFLIGHT -= 1
        log.debug("sub warm: не удалось запланировать dev=%s: %s", device_id, e)
        return False
    _SUB_WARM_TASKS.add(task)
    task.add_done_callback(_SUB_WARM_TASKS.discard)
    return True


# ─── HWID-привязка подписки к устройству ─────────────────────────────────────
# Замыкаем подписку на первое устройство по x-hwid (TOFU). Замок ТОЛЬКО по
# hwid — app/os/model записываем для инфо. Проверка идёт РАНО (до cache-hit),
# иначе кэш её обойдёт. dry-run vs enforce — SUB_HWID_ENFORCE.
def _hwid_fingerprint(request: Request) -> dict:
    """Отпечаток устройства из заголовков (INCY/HAPP/v2raytun). Fail-soft.

    Берём ТОЛЬКО осмысленные поля из спец-заголовков (не парсим мусор из UA):
      • x-hwid        → hwid
      • x-client      → имя приложения (INCY); иначе первый токен user-agent
      • x-app-version → версия приложения (фолбэк — версия из UA, regex)
      • x-device-model→ модель устройства
      • x-device-os   → ОС (напр. «Android»)
      • x-ver-os      → версия ОС (напр. «14»)
    """
    h = request.headers
    ua = h.get("user-agent") or ""
    # app_name: x-client (INCY) приоритетнее, иначе «первая часть» UA.
    app = (h.get("x-client") or "").strip() or ua.split("/", 1)[0].strip()
    app = app[:50] or None
    # app_version: чистый заголовок x-app-version; иначе — regex-версия из UA.
    app_ver = (h.get("x-app-version") or "").strip()[:32] or hwid_connections.parse_app_version(ua)
    return {
        "hwid": (h.get("x-hwid") or "").strip()[:64] or None,
        "app_name": app,
        "app_version": app_ver,
        "device_os": (h.get("x-device-os") or "").strip()[:50] or None,
        "device_model": (h.get("x-device-model") or "").strip()[:128] or None,
        "os_version": (h.get("x-ver-os") or "").strip()[:32] or None,
    }


async def _hwid_gate(pool, device_id: str, fp: dict, *, cap_override: int = 0
                     ) -> tuple[bool, str | None, dict | None]:
    """Замок HWID. Возвращает (deny, bound_hwid, slot_event):
      • deny=True — hwid не разрешён (чужой при одиночном замке ИЛИ исчерпан
        лимит N у месячной подписки); вызывающий сам решает enforce/лог.
      • bound_hwid — «свой» hwid (для exempt IP-лимита).
      • slot_event — None, либо {count, cap, user_id, device_short, plan_name}
        когда СЕЙЧАС зарегистрирован НОВЫЙ hwid-слот (для уведомления «добавлено
        новое устройство» при count>=2; count=1 = первое устройство/активация).

    Подневные тарифы — одиночный TOFU по `devices.hwid` (поведение не менялось).
    МЕСЯЧНЫЕ (обход/СВОБОДА) — N-HWID по таблице `device_hwids`, cap =
    `devices.user_count` (подписка на N человек → до N уникальных hwid; TOFU 1→N,
    ту же логику даёт `bypass.hwid_decision`). Fail-soft: ошибка → (False, None)."""
    hwid = fp["hwid"]
    try:
        async with pool.acquire() as conn:
            # Пер-устройство блок HWID («Удалить» с кулдауном / «Заблокировать»
            # permanent из ЛК) — deny ДО TOFU/N-HWID: иначе удалённый клиент тут же
            # заново занял бы слот. Чистая hwid_connections.block_active (тест=бой).
            if hwid and await hwid_connections.is_hwid_blocked(conn, device_id, hwid):
                return (True, None, None)
            row = await conn.fetchrow(
                "SELECT d.hwid AS single, COALESCE(d.user_count, 1) AS n, "
                "COALESCE(p.billing_period, 'day') AS bp, "
                "p.device_slots, "
                "d.user_id, d.device_short, d.activated_at, "
                "COALESCE(p.name, '') AS plan_name "
                "FROM devices d LEFT JOIN plans p ON p.id = d.plan_id "
                "WHERE d.id = $1", device_id,
            )
            if not row:
                return (False, None, None)
            # cap = N человек (user_count) независимо от периода — мульти-устройство
            # и у ДНЕВНЫХ подписок (не только месячных). user_count=1 → 1 (TOFU).
            # cap_override>0 (debug-ключ с device_limit) перебивает user_count: владелец
            # задаёт лимит слотов для теста HWID (1..6), не завися от тарифа устройства.
            # cap = max(купленные места, минимум тарифа): `plans.device_slots`
            # (карточка тарифа) / hot `DAILY_DEVICE_SLOTS` для подневных —
            # ЕДИНАЯ точка `hwid_connections.cap_for_device` (тест=бой).
            _row = dict(row)   # .get(): строка без колонки (легаси/тест) → минимума нет
            cap = cap_override if cap_override else hwid_connections.cap_for_device(
                {"billing_period": _row.get("bp"), "user_count": _row.get("n"),
                 "device_slots": _row.get("device_slots")})
            # Подписка УЖЕ была активна ДО этого запроса (читаем до activate_device,
            # который сработает позже в /sub) → первое устройство после сброса слотов
            # («Обновить ключ») должно слать «добавлено устройство», т.к. «активирована»
            # повторно не придёт. Свежая активация (pending) — activated_at ещё NULL.
            _already_active = row["activated_at"] is not None

            def _slot_ev(count: int, bound_at=None) -> dict:
                # Событие «новый HWID-слот» для уведомлений (/sub шлёт по
                # hwid_connections.notify_on_slot: count>=2 всегда, count==1 — только
                # при повторном добавлении на уже активной подписке).
                # `bound_at` — МОМЕНТ привязки слота: идёт в ключ дедупа
                # (hwid_connections.slot_ref_key), иначе повторно добавленное
                # устройство молчало бы навсегда.
                return {"count": int(count), "cap": int(cap),
                        "user_id": row["user_id"],
                        "device_short": row["device_short"],
                        "plan_name": row["plan_name"],
                        "already_active": _already_active,
                        "bound_at": bound_at}

            if cap <= 1:
                # Одиночный TOFU (легаси-путь, race-safe через WHERE hwid IS NULL).
                bound = row["single"]
                if bound:
                    if bound == hwid:
                        # Свой hwid — освежим метаданные/last_seen (троттл 30 мин),
                        # best-effort (не влияет на allow/deny).
                        try:
                            await conn.execute(
                                """UPDATE devices SET hwid_last_seen = NOW(),
                                      app_name = COALESCE($3, app_name),
                                      device_os = COALESCE($4, device_os),
                                      device_model = COALESCE($5, device_model),
                                      app_version = COALESCE($6, app_version),
                                      os_version = COALESCE($7, os_version)
                                    WHERE id = $1 AND hwid = $2
                                      AND (hwid_last_seen IS NULL OR
                                           hwid_last_seen < NOW() - INTERVAL '30 minutes')""",
                                device_id, hwid, fp["app_name"], fp["device_os"],
                                fp["device_model"], fp["app_version"], fp["os_version"],
                            )
                        except Exception:  # noqa: BLE001 — метаданные не критичны
                            pass
                    return (bound != hwid and bool(hwid), bound, None)
                if hwid:
                    bound_at = await conn.fetchval(
                        """UPDATE devices SET hwid = $1, app_name = $2,
                              device_os = $3, device_model = $4, app_version = $5,
                              os_version = $6,
                              hwid_bound_at = NOW(), hwid_last_seen = NOW()
                            WHERE id = $7 AND hwid IS NULL
                        RETURNING hwid_bound_at""",
                        hwid, fp["app_name"], fp["device_os"],
                        fp["device_model"], fp["app_version"], fp["os_version"],
                        device_id,
                    )
                    if bound_at is None and cap_override:
                        current = await conn.fetchval("SELECT hwid FROM devices WHERE id=$1",device_id)
                        return (current != hwid, current, None)
                    metrics.sub_hwid_total.labels(result="bound").inc()
                    # первый слот (одиночный замок)
                    return (False, hwid, _slot_ev(1, bound_at))
                return (False, None, None)

            # N-HWID (месячная подписка на N человек).
            if not hwid:
                return (False, None, None)  # без hwid не форсим (как и одиночный замок)
            # БЫСТРЫЙ путь без локов: hwid уже зарегистрирован — занимать нечего.
            # Это абсолютное большинство запросов /sub, поэтому цена прежняя:
            # один индексированный SELECT.
            if await conn.fetchval(
                "SELECT 1 FROM device_hwids WHERE device_id = $1 AND hwid = $2",
                device_id, hwid,
            ):
                # Известный hwid — освежим метаданные/last_seen (троттл 30 мин),
                # best-effort (allow/deny не трогает).
                try:
                    await conn.execute(
                        """UPDATE device_hwids SET last_seen = NOW(),
                              app_name = COALESCE($3, app_name),
                              device_os = COALESCE($4, device_os),
                              device_model = COALESCE($5, device_model),
                              app_version = COALESCE($6, app_version),
                              os_version = COALESCE($7, os_version)
                            WHERE device_id = $1 AND hwid = $2
                              AND (last_seen IS NULL OR
                                   last_seen < NOW() - INTERVAL '30 minutes')""",
                        device_id, hwid, fp["app_name"], fp["device_os"],
                        fp["device_model"], fp["app_version"], fp["os_version"],
                    )
                except Exception:  # noqa: BLE001 — метаданные не критичны
                    pass
                return (False, hwid, None)   # известный hwid — не новый слот
            # МЕДЛЕННЫЙ путь — РЕГИСТРАЦИЯ нового hwid, под сериализацией.
            #
            # Раньше слот занимался одиночным `WITH cur AS (SELECT count(*))
            # INSERT … WHERE cur.c < cap` в автокоммите. Под READ COMMITTED это
            # TOCTOU: два конкурентных /sub с РАЗНЫМИ hwid, видя один свободный
            # слот, оба проходили проверку и оба вставляли (конфликта по PK нет)
            # → cap превышался. Хуже того, лишний слот оставался НАВСЕГДА: на
            # следующих /sub такой hwid уже «known» → всегда разрешён. То есть
            # платный лимит «подписка на N человек» обходился накоплением гонок.
            # `FOR UPDATE` на строку devices сериализует claim'ы ОДНОГО
            # устройства (между разными устройствами конкуренции нет).
            _new_count = None   # новый слот → число hwid ПОСЛЕ регистрации
            _bound_at = None    # момент привязки слота (ключ дедупа уведомления)
            async with conn.transaction():
                if cap_override and row["bp"]=="term":
                    current_cap = await conn.fetchval(
                        "SELECT user_count FROM devices WHERE id = $1 FOR UPDATE",device_id)
                    if current_cap!=cap:
                        return (True,None,None)
                else:
                    await conn.execute(
                        "SELECT 1 FROM devices WHERE id = $1 FOR UPDATE", device_id,
                    )
                rows = await conn.fetch(
                    "SELECT hwid FROM device_hwids WHERE device_id = $1", device_id,
                )
                known = [r["hwid"] for r in rows]
                # ЛЕГАСИ-слот: подписка была одиночной (cap=1, hwid лежит в
                # `devices.hwid`), а теперь cap>1 (тарифу подняли `device_slots` или
                # докупили места) → переносим её владельца ПЕРВЫМ слотом в
                # device_hwids. Иначе он остался бы вне списка подключений ЛК/бота и
                # мог проиграть слот чужому устройству, успевшему прийти раньше.
                # Разово на устройство (дальше hwid уже «известен»), метаданные — из
                # той же строки devices.
                if row["single"] and row["single"] not in known:
                    await conn.execute(
                        """INSERT INTO device_hwids
                               (device_id, hwid, app_name, device_os, device_model,
                                app_version, os_version, first_seen, last_seen)
                           SELECT id, hwid, app_name, device_os, device_model,
                                  app_version, os_version,
                                  COALESCE(hwid_bound_at, NOW()), hwid_last_seen
                             FROM devices WHERE id = $1 AND hwid IS NOT NULL
                           ON CONFLICT (device_id, hwid) DO NOTHING""",
                        device_id,
                    )
                    known.append(row["single"])
                # Решение — ЧИСТОЙ функцией `bypass.hwid_decision`, той же, что
                # покрыта тестами (боевой путь = тестируемый путь). Раньше это
                # правило было продублировано внутри SQL и мимо тестов.
                allowed, register = bypass.hwid_decision(known, hwid, cap)
                if not allowed:
                    return (True, None, None)   # лимит N HWID честно исчерпан
                if register:
                    # Схема device_hwids теперь несёт метаданные (app/os/model/
                    # version/last_seen, окт-2026) — для экрана «Подключённые
                    # приложения» в ЛК. Пишем их при регистрации нового hwid.
                    # RETURNING first_seen — момент привязки для ключа дедупа
                    # уведомления (повторное добавление должно уведомить снова).
                    _bound_at = await conn.fetchval(
                        """INSERT INTO device_hwids
                               (device_id, hwid, app_name, device_os,
                                device_model, app_version, os_version, last_seen)
                           VALUES ($1, $2, $3, $4, $5, $6, $7, NOW())
                           ON CONFLICT (device_id, hwid) DO NOTHING
                        RETURNING first_seen""",
                        device_id, hwid, fp["app_name"], fp["device_os"],
                        fp["device_model"], fp["app_version"], fp["os_version"],
                    )
                    metrics.sub_hwid_total.labels(result="bound").inc()
                    _new_count = len(known) + 1   # было len(known), стало +1
            return (False, hwid,
                    _slot_ev(_new_count, _bound_at) if _new_count else None)
    except Exception as e:  # noqa: BLE001 — HWID не должен ронять выдачу
        log.warning("HWID gate для %s не удался: %s", device_id, e)
        return (bool(cap_override), None, None)


async def _hwid_record_mismatch(pool, device_id: str) -> None:
    """Инкремент счётчика попыток захода с чужого hwid (видно в «Исследовании
    логов»). Fail-soft — учёт не должен мешать выдаче."""
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                """UPDATE devices
                      SET hwid_mismatch_count = hwid_mismatch_count + 1,
                          hwid_last_mismatch_at = NOW()
                    WHERE id = $1""",
                device_id,
            )
    except Exception as e:  # noqa: BLE001
        log.debug("HWID mismatch-счётчик %s: %s", device_id, e)


# HWID-блок: сам текст ошибки уходит в announce (приоритетно; v2raytun/incy/
# happ показывают его баннером). Два коротких «фейковых сервера» — универсальный
# fallback для клиентов, которые announce не показывают (видно прямо в списке).
# Для INCY-премиум дополнительно уходит banner-text (заметная красная плашка).
# Все тексты редактируются через админку (bot_messages, ключи hwid_block_*);
# константы ниже — только hard-fallback, если БД/дефолт вернули пусто.
_HWID_BLOCK_TITLE = "🔒 Ключ привязан к другому устройству"
_HWID_BLOCK_REMARKS = (
    "Обновите ключ в боте или на сайте",
    "Bound to another device",
)
_HWID_BLOCK_ANNOUNCE = (
    "🔒 Этот ключ привязан к другому устройству.\n"
    "Обновите ключ в боте или на сайте, чтобы пользоваться на этом устройстве.\n\n"
    "🔒 This key is bound to another device.\n"
    "Update the key in the bot or on the website to use it here."
)
_HWID_BLOCK_BANNER = "🔒 Ключ привязан к другому устройству. Обновите его в боте или на сайте."
_HWID_BLOCK_BANNER_BUTTON = "Обновить ключ"

# Announce для partial billing: устройство приостановлено (is_paused=TRUE),
# т.к. баланса не хватило на все устройства. Дефолт; правится через
# админку (bot_messages ключ subscription_paused_announce).
_SUB_PAUSED_ANNOUNCE = (
    "⏸ Эта подписка приостановлена: на балансе не хватило средств, "
    "чтобы оплатить сразу все ваши подписки. Более ранние подписки "
    "продолжают работать. Пополните счёт — и эта подписка автоматически "
    "включится снова.\n\n"
    "⏸ This device is paused: your balance didn't cover all of your "
    "devices. Your older devices keep working. Top up your balance and "
    "this device will resume automatically."
)

# Announce для замороженного (спор по платежу, Platega Disputed): VPN не работает
# до разрешения спора. Отдаётся тем же lifeline/stub-путём, что и stopped.
_SUB_FROZEN_ANNOUNCE = (
    "🧊 Доступ временно заморожен: по одному из ваших платежей открыт спор. "
    "На время рассмотрения VPN недоступен. Если спор завершится в нашу пользу — "
    "доступ восстановится автоматически. Вопросы — в поддержку.\n\n"
    "🧊 Access is temporarily frozen: a dispute was opened on one of your "
    "payments. VPN is unavailable while it's reviewed. If resolved in our favor, "
    "access will be restored automatically."
)

# No-HWID блок: announce клиенту без x-hwid (взломанный клиент / curl). Нейтральный
# текст «приложение не поддерживается» — БЕЗ слова hwid/ID (иначе подделают в curl).
# Правится через админку (bot_messages ключ sub_unsupported_announce).
_SUB_UNSUPPORTED_ANNOUNCE = (
    "⚠️ Ваше приложение не поддерживается. Установите официальное приложение "
    "из личного кабинета и подключите подписку заново.\n\n"
    "⚠️ Your app is not supported. Install the official app from your account "
    "and re-add the subscription."
)
_SUB_UNSUPPORTED_REMARK = "⚠ Приложение не поддерживается"


def _sub_hwid_secret_ok(request: Request) -> bool:
    """Секрет-байпас No-HWID-блока: заголовок `X-Sub-Debug` совпал с
    `config.SUB_HWID_BYPASS_SECRET` (constant-time). Пустой секрет → всегда False
    (байпас выключен). Для теста ключей владельцем через curl без x-hwid."""
    secret = (config.SUB_HWID_BYPASS_SECRET or "").strip()
    if not secret:
        return False
    got = (request.headers.get("x-sub-debug") or "").strip()
    if not got:
        return False
    return hmac.compare_digest(got, secret)


async def _hwid_block_response(request: Request):
    """Ответ «ключ привязан к другому устройству» (не ошибка — 200 с заглушкой).
    Текст ошибки → announce (приоритет над рекламным), плюс 2 фейковых сервера
    как fallback в списке. Для INCY-премиум — ещё и banner-text (плашка).
    Все тексты редактируются в админке (bot_messages, ключи hwid_block_*);
    get_message сам фолбэчит на DEFAULT_MESSAGES, `or` — на hard-константы."""
    title = await bc.get_message("hwid_block_title") or _HWID_BLOCK_TITLE
    announce = await bc.get_message("hwid_block_announce") or _HWID_BLOCK_ANNOUNCE
    remark1 = await bc.get_message("hwid_block_server1") or _HWID_BLOCK_REMARKS[0]
    remark2 = await bc.get_message("hwid_block_server2") or _HWID_BLOCK_REMARKS[1]
    banner = await bc.get_message("hwid_block_banner") or _HWID_BLOCK_BANNER
    banner_btn = await bc.get_message("hwid_block_banner_button") or _HWID_BLOCK_BANNER_BUTTON
    stub_lines = [
        f"vless://00000000-0000-0000-0000-000000000000@127.0.0.1:{i + 1}"
        f"?type=tcp&security=none#{quote(remark)}"
        for i, remark in enumerate((remark1, remark2))
    ]
    stub_b64 = base64.b64encode("\n".join(stub_lines).encode("utf-8")).decode("utf-8")
    return await _build_sub_response(
        content=stub_b64, expires_at_unix=None, stopped=True, request=request,
        announce_override=announce, title_override=title,
        banner_text=banner, banner_button=banner_btn,
    )


# ─── /sub/{id} — сервер подписок (Sprint 3.C: Redis-кеш + write-behind IP) ───
def _applink_copy_page(sub_url: str) -> str:
    """Мини-страница-фолбэк для кнопки «Добавить», когда у приложения нет
    deep-link'а (напр. HAPP при недоступном crypto.happ.su): показывает ссылку
    подписки с кнопкой «Скопировать». Самодостаточный HTML, тёмная тема."""
    import html as _html
    safe = _html.escape(sub_url)
    tpl = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ссылка подписки</title>
<style>
body{font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;background:#0f172a;
color:#e2e8f0;margin:0;padding:24px;box-sizing:border-box;min-height:100vh;display:flex;
align-items:center;justify-content:center}
.card{max-width:520px;width:100%;background:#1e293b;border-radius:16px;padding:24px}
h1{font-size:18px;margin:0 0 12px}
p{color:#94a3b8;line-height:1.5;font-size:14px}
.url{word-break:break-all;background:#0f172a;border:1px solid #334155;border-radius:10px;
padding:12px;font-size:13px;margin:14px 0}
button{width:100%;padding:12px;border:0;border-radius:10px;background:#3b82f6;color:#fff;
font-size:15px;font-weight:600;cursor:pointer}
.ok{color:#4ade80;text-align:center;margin-top:10px;height:18px;font-size:13px}
</style></head><body><div class="card">
<h1>&#128203; Скопируйте ссылку подписки</h1>
<p>Откройте приложение &rarr; «Добавить подписку» &rarr; вставьте эту ссылку:</p>
<div class="url" id="u">__URL__</div>
<button onclick="navigator.clipboard.writeText(document.getElementById('u').innerText).then(function(){document.getElementById('m').innerText='✓ Скопировано'})">Скопировать</button>
<div class="ok" id="m"></div>
</div></body></html>"""
    return tpl.replace("__URL__", safe)


@app.get("/app/{app_id}/{device_id}")
async def app_link_bridge(request: Request, app_id: str, device_id: str):
    """HTTP-бридж «Добавить в приложение». Telegram inline-кнопки допускают
    только http/https/tg — кастомные схемы (incy://…) как URL кнопки нельзя,
    поэтому кнопка «Добавить» ведёт сюда (https), а мы 302-редиректим на
    deep-link приложения. Единая точка шифрования+фолбэка (build_app_link
    никогда не бросает). Доступ по неугадываемому device_id (как /sub)."""
    async with app.state.db.acquire() as conn:
        device = await conn.fetchrow(
            "SELECT id, os FROM devices WHERE id = $1", device_id,
        )
    if not device:
        return HTMLResponse("<p>Устройство не найдено.</p>", status_code=404)
    sub_url = await device_service._sub_url(device_id)
    link = await app_links.build_app_link_cached(device_id, app_id, sub_url, device["os"])
    if link.deeplink:
        return RedirectResponse(url=link.deeplink, status_code=302)
    # deeplink нет (напр. HAPP-фолбэк) → страница «скопируйте ссылку».
    return HTMLResponse(_applink_copy_page(sub_url))


def _qr_data_uri(text: str, max_level: str = "H") -> str:
    """QR как data:image/png;base64 для встраивания на /connect (без JS-либ и
    без отправки QR в бот). Fail-soft → '' при ошибке. `max_level` — верхняя
    планка коррекции ошибок ('H'|'Q'|'M'|'L'): по умолчанию H (максимум), для
    длинной HAPP crypt5 передают 'M' (иначе QR слишком плотный)."""
    try:
        import io as _io

        import qrcode as _qrcode
        from qrcode.exceptions import DataOverflowError as _Overflow
        _C = _qrcode.constants
        # МАКСИМАЛЬНАЯ коррекция ошибок (скан С ЭКРАНА телефон→телефон часто читает
        # модули неверно — блики/муар/пиксельная сетка; correction их исправляет).
        # Берём самую сильную ECC (начиная с `max_level`), при которой данные
        # влезают в QR. Для коротких INCY/v2raytun — H; у HAPP crypt5 ссылка
        # длинная, при H QR становится слишком плотным (v24) → для неё caller
        # передаёт max_level='M' (разреженнее, но модулей меньше). border=4.
        _order = [_C.ERROR_CORRECT_H, _C.ERROR_CORRECT_Q,
                  _C.ERROR_CORRECT_M, _C.ERROR_CORRECT_L]
        _lvl_idx = {"H": 0, "Q": 1, "M": 2, "L": 3}.get(max_level, 0)
        qr = None
        for _ec in _order[_lvl_idx:]:
            try:
                _q = _qrcode.QRCode(error_correction=_ec, border=4)
                _q.add_data(text)
                _q.make(fit=True)
                qr = _q
                break
            except _Overflow:
                continue
        if qr is None:  # страховка: данные не влезли даже в L (не должно случаться)
            qr = _qrcode.QRCode(error_correction=_C.ERROR_CORRECT_L, border=4)
            qr.add_data(text)
            qr.make(fit=True)
        # Высокое разрешение (~2560px, QHD/2K): box_size = target / общее число
        # модулей (с «тихой зоной»). Крупный исходник → чёткие модули при показе
        # на любом экране. PNG чёрно-белый → data-uri всё равно лёгкий.
        _total_modules = qr.modules_count + qr.border * 2
        qr.box_size = max(8, round(2560 / _total_modules))
        img = qr.make_image(fill_color="black", back_color="white")
        buf = _io.BytesIO()
        img.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception as e:
        log.warning("qr data-uri fail: %s", e)
        return ""


@app.get("/connect/{device_id}", response_class=HTMLResponse)
async def connect_page(request: Request, device_id: str):
    """Публичная страница подключения устройства (открывается из бота ОДНОЙ
    кнопкой — минимум сообщений в чате). Доступ по неугадываемому device UUID
    (как /sub). Показывает выбранное приложение: QR + ссылка + «Скачать»
    (App Store / Google Play / Windows) + «Добавить в приложение». Без
    параметра `?app=` — карточки выбора приложения по ОС устройства."""
    import html as _html
    async with app.state.db.acquire() as conn:
        device = await conn.fetchrow(
            "SELECT id, os, name FROM devices WHERE id = $1", device_id,
        )
    if not device:
        return HTMLResponse(
            _doc_page("Подписка не найдена",
                      "<p class='text-gray-300'>Ссылка недействительна или "
                      "подписка удалена.</p>"),
            status_code=404)
    os_value = device["os"]
    app_id = (request.query_params.get("app") or "").strip()
    dev_name = _html.escape(device["name"] or "")

    # ── Экран выбора приложения (нет ?app= или неизвестное) ──
    if not app_registry.is_known_app(app_id):
        cards = []
        for a in app_registry.os_layout(os_value):
            badge = (f'<span class="text-[11px] text-emerald-400">{_html.escape(a["badge"])}</span>'
                     if a.get("badge") else "")
            cards.append(
                f'<a href="/connect/{_html.escape(device_id, quote=True)}?app={_html.escape(a["app_id"], quote=True)}" '
                f'class="flex items-center justify-between bg-gray-800 hover:bg-gray-700 '
                f'border border-gray-700 hover:border-green-500/50 rounded-2xl px-4 py-3 mb-3 '
                f'transition duration-200 hover:-translate-y-0.5 no-underline">'
                f'<span class="font-semibold text-white">{_html.escape(a["title"])}</span>'
                f'<span class="flex items-center gap-2">{badge}'
                f'<i class="fa-solid fa-chevron-right text-gray-500"></i></span></a>'
            )
        body = (
            f'<p class="text-gray-400 mb-5">Подписка <b>{dev_name or "—"}</b>. '
            f'Выберите приложение — дальше QR-код, ссылка и установка в пару касаний.</p>'
            f'{"".join(cards)}'
        )
        return HTMLResponse(_doc_page("Подключение подписки", body,
                                      title_full="Подключение | SihaVPN"))

    # ── Экран конкретного приложения ──
    meta = app_registry.app_meta(app_id) or {}
    app_title = _html.escape(meta.get("title", app_id))
    sub_url = await device_service._sub_url(device_id)
    link = await app_links.build_app_link_cached(device_id, app_id, sub_url, os_value)
    # Планка коррекции ошибок по приложению: HAPP crypt5 → M (на ступень выше L,
    # компромисс плотность/устойчивость); v2raytun → Q; остальные (INCY) → H.
    _qr_lvl = {"happ": "M", "v2raytun": "Q"}.get(app_id, "H")
    qr = _qr_data_uri(link.qr_payload, max_level=_qr_lvl)
    link_esc = _html.escape(link.qr_payload)
    lock = "🔒 " if link.encrypted else ""

    # Скачать — ПЛОСКИЕ бренд-кнопки в ряд. Группа с 1 вариантом → прямая ссылка
    # с подписью/иконкой ВАРИАНТА (App Store / dmg (Mac) / Google Play / Android
    # (apk) / Windows); с 2+ → кнопка с подписью ГРУППЫ (iOS / Mac, Android) →
    # модалка выбора по центру ЭКРАНА (вынесена из контейнера; inline onclick).
    def _dl_row_btn(icon: str, label: str, href: str | None, onclick: str | None) -> str:
        cls = ('flex-1 min-w-[104px] flex items-center justify-center gap-2 bg-gray-700 '
               'hover:bg-gray-600 rounded-xl px-3 py-2.5 text-sm text-white no-underline')
        inner = (f'<i class="{_html.escape(icon or "fa-solid fa-download", quote=True)}"></i>'
                 f'<span>{_html.escape(label)}</span>')
        if href is not None:
            return (f'<a href="{_html.escape(href, quote=True)}" target="_blank" '
                    f'rel="noopener" class="{cls}">{inner}</a>')
        return f'<button type="button" onclick="{onclick}" class="{cls}">{inner}</button>'

    def _dl_opt_btn(url: str, icon: str, label: str) -> str:
        return (
            f'<a href="{_html.escape(url, quote=True)}" target="_blank" rel="noopener" '
            f'class="flex items-center gap-2.5 bg-gray-700 hover:bg-gray-600 rounded-xl '
            f'px-4 py-3 text-sm text-white no-underline">'
            f'<i class="{_html.escape(icon or "fa-solid fa-download", quote=True)} w-5 text-center text-gray-300"></i>'
            f'<span>{_html.escape(label)}</span></a>'
        )
    dl_btns, dl_modals = [], []
    for gi, g in enumerate(app_registry.store_groups(app_id)):
        opts = g.get("options") or []
        if len(opts) == 1:
            o = opts[0]
            dl_btns.append(_dl_row_btn(o.get("icon"), o["label"], o["url"], None))
        elif opts:
            mid = f"dlg-{gi}"
            dl_btns.append(_dl_row_btn(
                g.get("icon"), g.get("label"), None,
                f"document.getElementById('{mid}').classList.remove('hidden')"))
            sub = "".join(_dl_opt_btn(o["url"], o.get("icon"), o["label"]) for o in opts)
            dl_modals.append(
                f'<div id="{mid}" class="hidden fixed inset-0 z-50 bg-black/60 flex items-center '
                f'justify-center p-4" onclick="this.classList.add(\'hidden\')">'
                f'<div class="bg-gray-800 rounded-2xl p-5 w-full max-w-sm border border-gray-700" '
                f'onclick="event.stopPropagation()">'
                f'<div class="flex justify-between items-center mb-3">'
                f'<h3 class="font-bold text-white">{_html.escape(g.get("label") or "")}</h3>'
                f'<button type="button" onclick="document.getElementById(\'{mid}\').classList.add(\'hidden\')" '
                f'class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark"></i></button></div>'
                f'<div class="flex flex-col gap-2">{sub}</div></div></div>'
            )
    dl_block = (f'<div class="mt-4"><div class="text-xs text-gray-400 mb-2">Скачать приложение:</div>'
                f'<div class="flex flex-wrap gap-2">{"".join(dl_btns)}</div></div>') if dl_btns else ""
    dl_modals_html = "".join(dl_modals)
    # ⚠️ <main class="siha-fade"> держит transform (animation ... both → translateY(0)),
    # а transform делает его containing-block'ом для position:fixed → модалка центрировалась
    # бы по <main>, а не по экрану. Переносим модалки в document.body → fixed = viewport.
    if dl_modals_html:
        dl_modals_html += ('<script>document.querySelectorAll("[id^=\'dlg-\']")'
                           '.forEach(function(m){document.body.appendChild(m);});</script>')

    add_block = ""
    if link.deeplink:
        add_block = (
            f'<a href="/app/{_html.escape(app_id, quote=True)}/{_html.escape(device_id, quote=True)}" '
            f'class="block text-center bg-blue-600 hover:bg-blue-500 rounded-xl px-4 py-3 '
            f'font-semibold text-white no-underline mt-4"><i class="fa-solid fa-circle-plus mr-2"></i>'
            f'Добавить в {app_title}</a>'
        )

    # QR во всю ширину карточки (до 440px). Исходник высокого разрешения (~2540px),
    # поэтому даём браузеру качественно уменьшить (smooth) — модули остаются
    # чёткими, без артефактов nearest-neighbor при дробном масштабе.
    qr_img = (f'<img src="{qr}" alt="QR" '
              f'class="mx-auto rounded-xl bg-white p-3 w-full max-w-[440px] h-auto">') if qr else ""

    body = (
        f'<div class="max-w-md mx-auto">'
        f'<div class="flex items-center justify-between mb-4">'
        f'<div class="text-xl font-bold text-white">{lock}{app_title}</div>'
        f'<a href="/connect/{_html.escape(device_id, quote=True)}" '
        f'class="text-sm text-gray-400 hover:text-white no-underline">‹ Другое приложение</a>'
        f'</div>'
        f'{qr_img}'
        f'<div class="mt-4 bg-gray-800 border border-gray-700 rounded-xl p-3 break-all '
        f'text-[12px] text-emerald-300 font-mono" id="lnk">{link_esc}</div>'
        f'<button onclick="_copyLink()" class="w-full mt-2 bg-gray-700 hover:bg-gray-600 '
        f'rounded-xl px-4 py-2 text-sm text-white"><i class="fa-regular fa-copy mr-1"></i>'
        f'Скопировать ссылку</button>'
        f'{add_block}'
        f'{dl_block}'
        f'<div id="copied" class="text-center text-emerald-400 text-sm mt-3 hidden">Скопировано ✓</div>'
        f'</div>'
        f'{dl_modals_html}'
        f'<script>function _copyLink(){{'
        f'var t=document.getElementById("lnk").innerText;'
        f'navigator.clipboard.writeText(t).then(function(){{'
        f'var c=document.getElementById("copied");c.classList.remove("hidden");'
        f'setTimeout(function(){{c.classList.add("hidden")}},2000);}});}}</script>'
    )
    return HTMLResponse(_doc_page(f"Подключение — {app_title}", body,
                                  title_full=f"Подключение {app_title} | SihaVPN"))


@app.get("/unlock/{token}", response_class=HTMLResponse)
async def admin_ip_unlock(token: str, request: Request):
    """Публичный (НЕ под firewall'ом /admin) разовый разблокиратор IP для входа в
    админку. Одноразовая ссылка из /unlock в VPN-боте: ловит РЕАЛЬНЫЙ IP запроса и
    временно вносит его в geo-whitelist мастера (`stores/admin_unlock`). Файрвол /admin
    не снимаем. Выключена фича / чужой токен → нейтральный ответ. Рунбук —
    docs/runbooks/admin-ip-unlock.md."""
    import html
    from stores import admin_unlock
    if not config.ADMIN_UNLOCK_ENABLED:
        return HTMLResponse(_doc_page("Недоступно", "<p>Функция недоступна.</p>",
                                      title_full="SihaVPN"), status_code=404)
    ip = _real_ip(request)
    try:
        rl = await ratelimit.check("admin_unlock", ip)
        if not rl.allowed:
            return HTMLResponse(_doc_page(
                "Слишком часто",
                f"<p>Слишком много попыток. Повтори через {rl.retry_after} сек.</p>",
                title_full="SihaVPN"), status_code=429)
    except Exception:  # noqa: BLE001 — ratelimit не должен ронять разблокировку
        pass
    tg_id = await admin_unlock.consume_token(token)
    if tg_id is None:
        return HTMLResponse(_doc_page(
            "Ссылка недействительна",
            "<p>Ссылка просрочена или уже использована. Запроси новую: <b>/unlock</b> в боте.</p>",
            title_full="SihaVPN"), status_code=410)
    r = await admin_unlock.add_ip(ip)
    if not r.get("ok"):
        log.warning("admin_unlock add_ip fail ip=%s: %s", ip, r.get("msg"))
        return HTMLResponse(_doc_page(
            "Не удалось",
            "<p>Не удалось применить разблокировку. Попробуй ещё раз.</p>",
            title_full="SihaVPN"), status_code=500)
    log.info("admin_unlock ok ip=%s tg=%s ttl=%sh", ip, tg_id, r.get("ttl_hours"))
    body = (f'<p>✅ IP <b>{html.escape(ip)}</b> разблокирован на {r.get("ttl_hours")} ч.</p>'
            f'<p>Теперь войди в админку: <a href="/admin/login">/admin/login</a></p>'
            f'<p style="color:#888;font-size:13px">Открывай админку с ЭТОГО устройства/сети '
            f'(IP должен совпасть). Когда срок выйдет — запроси /unlock заново.</p>')
    return HTMLResponse(_doc_page("Доступ разблокирован", body, title_full="SihaVPN"))


def _sub_filter_decision(
    plan_id, assigned_ids, member_ids,
) -> tuple[str, set[int] | None, bool]:
    """Какие серверы отдавать в подписке `/sub` — ЧИСТОЕ решение (без БД).

    ГЛАВНОЕ: `/sub` («Обновить подписку» в приложении) отдаёт ЗАКРЕПЛЁННЫЕ за
    устройством серверы (`assigned_server_ids`), а НЕ пересчитывает least-loaded
    на каждый запрос — иначе добавление нового (пустого) сервера перекидывало
    всех, кто рефрешнул подписку, на него. Ребаланс (выбор НОВЫХ серверов) —
    только add_device / update_key / ручной admin-ребаланс (они и пишут
    assigned_server_ids).

    НО подхватывать УДАЛЕНИЕ из тарифа обязаны: `member_ids` — членство тарифа
    (`plan_member_servers`: plan_servers ∪ пулы, БЕЗ is_active). Сервер, УБРАННЫЙ
    из тарифа, больше не член → отсекаем из выдачи и фиксируем (иначе «висит»).
    Это НЕ ребаланс: новые серверы тарифа сюда не добавляются, только исчезнувшие
    отсекаются.

    ВАЖНО (self-healing, req 3): критерий отсечения — ЧЛЕНСТВО, а НЕ доступность.
    Временно ВЫКЛЮЧЕННЫЙ/недоступный сервер, который ОСТАЁТСЯ членом тарифа, тут
    попадает в `member` → в `binding` → НЕ отсекается из assigned. Он отфильтруется
    лишь на рендере (get_active_servers), а когда поднимется — снова в выдаче.
    Поэтому `member_ids` идёт БЕЗ is_active — иначе выключенный член потерялся бы
    из assigned навсегда (на /sub не ребалансим → назад бы не вернулся).

    Возврат `(action, servers_set|None, changed)`; `changed=True` = состав
    закреплённых изменился (зафиксировать в БД + форснуть рефреш ссылок):
      • нет plan_id                     → ("all", None, False)   — легаси без тарифа
      • assigned пусто                  → ("backfill", None, False) — закрепить (легаси)
      • member неизвестно/пусто         → ("use", set(assigned), False) — fail-soft,
                                           отдаём как есть (сбой/тариф без биндингов)
      • assigned ∩ member непусто       → ("use", binding, binding≠assigned)
      • все assigned убрали из тарифа   → ("backfill", None, True) — пере-закрепить
    """
    if not plan_id:
        return ("all", None, False)
    assigned = {int(x) for x in (assigned_ids or [])}
    if not assigned:
        return ("backfill", None, False)
    if not member_ids:
        # Членство не определить (сбой запроса или тариф вовсе без биндингов) —
        # не отсекаем ничего, отдаём закреплённое как есть. Иначе транзиентный
        # misconfig мог бы обнулить рабочую подписку.
        return ("use", assigned, False)
    member = {int(x) for x in member_ids}
    binding = assigned & member
    if binding:
        return ("use", binding, binding != assigned)
    # Все закреплённые серверы убрали из тарифа, но у тарифа есть другие
    # серверы — пере-закрепить (устройству нужен хотя бы один сервер тарифа).
    return ("backfill", None, True)


async def _sub_servers_filter(device: dict, device_id: str) -> tuple[set[int] | None, bool]:
    """Обёртка над `_sub_filter_decision` + I/O. Возвращает
    `(servers_set|None, changed)`: set серверов подписки (или None — все серверы,
    легаси без тарифа) и флаг «состав изменился» (форсит рефреш ссылок в
    get_subscription). «use» с изменением — фиксирует состав БЕЗ убранных из
    тарифа серверов в `assigned_server_ids` (временно выключенные ЧЛЕНЫ при этом
    сохраняются — они в member); «backfill» — резолвит least-loaded ОДИН раз и
    пишет, дальше держим стабильно (НЕ ребалансим на каждый /sub)."""
    if device.get("period_pools") is not None:
        # Only the confirmed destinations of this period, including trials without plan_id.
        # A partial sync must never expand an empty set to all active servers.
        assigned = set(device["assigned_server_ids"] or [])
        if device["term_sync"] == "partial":
            assigned.intersection_update(device["synced_server_ids"] or [])
        return assigned, False
    plan_id = device["plan_id"]
    member: set[int] | None = None
    if plan_id:
        from stores import server_store as _ss
        try:
            async with app.state.db.acquire() as conn:
                member = await _ss.plan_member_servers(conn, int(plan_id))
        except Exception as e:
            # fail-soft: не смогли определить членство → member=None → отдаём
            # закреплённое как есть (ничего не отсекаем, ничего не пишем).
            log.warning("plan_member_servers fail (plan=%s, dev=%s): %s",
                        plan_id, device_id, e)
            member = None
    action, flt, changed = _sub_filter_decision(
        plan_id, device["assigned_server_ids"], member,
    )
    if action == "all":
        return (None, False)
    if action == "use":
        if changed and flt is not None:
            # Отсекли УБРАННЫЙ из тарифа сервер (не выключенный член!) — фиксируем
            # чистый состав, чтобы pull-based GC снял клиента с него, а кэш
            # пересобрался без него.
            async with app.state.db.acquire() as conn:
                await conn.execute(
                    "UPDATE devices SET assigned_server_ids = $1::int[] WHERE id = $2",
                    sorted(flt), device_id,
                )
        return (flt, changed)
    # backfill: легаси без закрепления ИЛИ все серверы устройства убрали из тарифа
    from stores import server_store as _ss
    async with app.state.db.acquire() as conn:
        assigned = await _ss.resolve_servers_for_plan(conn, int(plan_id))
        if assigned:
            await conn.execute(
                "UPDATE devices SET assigned_server_ids = $1::int[] WHERE id = $2",
                assigned, device_id,
            )
    # changed=True: собрали новый состав → нужен свежий рендер ссылок.
    return (set(assigned), bool(assigned))


async def _bypass_plain_links(
    device: dict, device_id: str, email: str, assigned: set[int],
    *, vless_id: str | None = None,
) -> tuple[list[str], set[int]]:
    """PLAIN-подписка обход-устройства: origin-входы (`from-cdn | #<exit_id>`) отдаём
    per-exit РАБОЧИМИ ссылками (свой домен origin + CDN-фронт, xhttp+TLS, `path=/exit-N`)
    ВМЕСТО сырых from-cdn инбаундов (`security=none` — у клиента не поднимается). Релей
    (`from-origin-vision` на exit'ах) сюда не попадает (не origin-вход, `_eligible_inbounds`
    его и так прячет). Возврат `(per_exit_links, normal_ids)`: `normal_ids` = assigned БЕЗ
    origin (их отдаёт обычный рендер). Числа/пути/хосты — из config (`SUB_CDN_*`/
    `SUB_BYPASS_PLAIN_HOSTS`), без хардкода."""
    from urllib.parse import parse_qs as _pq
    from urllib.parse import unquote as _uq
    from urllib.parse import urlparse as _up

    _vid = vless_id or device_id      # эффективный vless-id (мигрированный client_uuid или device_id)
    from stores import server_store as _ss
    async with app.state.db.acquire() as conn:
        origin_ids = set(await _ss.origin_server_ids(conn))
        fronts = await cdn_fronts_store.list_fronts(conn, enabled_only=True)
        rows = await conn.fetch(
            "SELECT id, COALESCE(NULLIF(display_name, ''), name) AS dname, "
            "COALESCE(NULLIF(client_host, ''), host) AS domain FROM servers")
    sname = {int(r["id"]): (r["dname"] or f"#{r['id']}") for r in rows}
    sdomain = {int(r["id"]): (r["domain"] or "").strip() for r in rows}
    assigned_origins = sorted(o for o in origin_ids if o in assigned)
    normal_ids = {s for s in assigned if s not in origin_ids}
    if not assigned_origins:
        return [], normal_ids
    _front = bypass.pick_front(fronts, device_id) if fronts else None
    cdn_domain = (_front or {}).get("domain") or ""
    # Механизм обхода — из карточки фронта (колонка uplink_method + params) поверх
    # дефолтов config.SUB_CDN_*: ТОТ ЖЕ резолв, что в JSON-подписке
    # (`bypass.front_params` → `build_cdn_outbound`). Раньше тут стоял хардкод
    # config.SUB_CDN_UPLINK_METHOD → per-front метод (напр. POST для обхода ТСПУ,
    # который глушит OPTIONS) НЕ долетал в plain-ссылки — «бэкенд слал только OPTIONS».
    _mech = bypass.front_params(_front, {
        "uplink_method": config.SUB_CDN_UPLINK_METHOD,
        "padding_key": config.SUB_CDN_PADDING_KEY,
    })
    # xhttpSettings.extra per-exit ссылки — 1:1 с рабочим CDN-outbound JSON-подписки
    # (`xray_json.build_cdn_outbound`): padding/`uplinkHTTPMethod`/`sc*`. Клиент читает их
    # из query-параметра `extra` (плоские xhttp-поля он игнорирует — плоская ссылка без
    # `extra` давала клиентские дефолты, рукопожатие packet-up не сходилось → нет пинга).
    xhttp_extra = {
        "mode": "packet-up",
        "xPaddingBytes": "100-1000",
        "xPaddingObfsMode": True,
        "xPaddingKey": _mech.get("padding_key") or config.SUB_CDN_PADDING_KEY,
        "xPaddingHeader": "X-Cache",
        "xPaddingMethod": "tokenish",
        "xPaddingPlacement": "queryInHeader",
        "uplinkHTTPMethod": _mech.get("uplink_method") or config.SUB_CDN_UPLINK_METHOD,
        "scMaxEachPostBytes": config.SUB_CDN_SC_MAX_EACH_POST_BYTES,
        "scMinPostsIntervalMs": config.SUB_CDN_SC_MIN_POSTS_INTERVAL_MS,
        "scMaxBufferedPosts": config.SUB_CDN_SC_MAX_BUFFERED_POSTS,
    }
    # Прямые camelCase-оверрайды механизма из карточки фронта (xPadding*/sc*/mode) —
    # паритет с build_cdn_outbound (_XHTTP_OVERRIDABLE); path/host в plain — per-exit.
    for _k, _v in _mech.items():
        if (_k in xray_json._XHTTP_OVERRIDABLE and _k not in ("path", "host")
                and _v is not None):
            xhttp_extra[_k] = _v
    links: list[str] = []
    # PLAIN отдаёт КАЖДЫЙ реальный exit-вход origin (`<name> | #<id>`) отдельной
    # ссылкой. Привязываем клиента через get_origin_exit_links с keep=ВСЕ размеченные
    # exit'ы (identity decide) — он делает attach ТОЛЬКО к `| #id`-входам и DETACH
    # остальных, поэтому «тестовые»/служебные инбаунды (без `|` и `#` в имени — так
    # размечает их админ) клиенту НЕ отдаются и не висят на нём. Раньше тут был
    # get_client_links_grouped БЕЗ keep → клиент привязывался ко ВСЕМ eligible,
    # включая тест-входы (баг окт-2026: «тест-подключения висят на клиентах origin»).
    for oid in assigned_origins:
        _osrv, uris, _ = await xray_api.get_origin_exit_links(
            oid, _vid, email, decide_keep_exits=lambda s: s)
        if not _osrv:
            continue
        for _u in uris:
            mk = bypass.parse_conn_marker(_uq(_up(_u).fragment or ""))
            if mk.get("kind") != "exit":
                continue
            eid = int(mk["exit_id"])
            path = (_pq(_up(_u).query).get("path") or ["/"])[0]
            hosts = bypass.plain_host_labels(
                origin_domain=sdomain.get(oid, ""), cdn_domain=cdn_domain,
                allowed=config.SUB_BYPASS_PLAIN_HOSTS)
            links.extend(xray_api.build_exit_plain_links(
                _vid, exit_id=eid, exit_name=sname.get(eid, f"#{eid}"),
                path=path, hosts=hosts, xhttp_extra=xhttp_extra))
    return links, normal_ids


def _pool_global_defaults() -> dict:
    """Глобальные дефолты пер-пул overrides (NULL в пуле → сюда, без хардкода)."""
    return {
        "routing_ref": None,
        "balancer_strategy": config.SUB_JSON_BALANCER_STRATEGY,
        "observatory_interval": config.SUB_JSON_OBSERVATORY_INTERVAL,
        "observatory_interval_happ": config.SUB_JSON_OBSERVATORY_INTERVAL_HAPP,
        "observatory_timeout": config.SUB_JSON_OBSERVATORY_TIMEOUT,
        "policy_uplink_only": None,      # None → _policy применит RELAX-логику
        "policy_downlink_only": None,
    }


def _sub_cache_kind(client_kind: str, user_agent: str) -> str:
    """Дискриминатор кэша /sub (JSON-тело). У generic тело различается по
    ПЛАТФОРМЕ: desktop-vanilla (sing-box ≥1.12) получает гео-вырезанное, mobile-
    vanilla (Xray) — с гео. Оба client_kind='generic', поэтому без этого
    разделения Windows получил бы закэшированное гео-тело Android и упал бы на
    sing-box. Форки и desktop-generic — по client_kind как есть; mobile-generic —
    отдельным видом кэша."""
    if client_kind == "generic" and xray_json.ua_keeps_geo(user_agent):
        return "generic+geo"
    return client_kind


async def _pool_connection_profiles(device, device_id: str, email: str, kind: str,
                                    served_ids: set[int] | None = None,
                                    user_agent: str = "", keep_geo: bool = False,
                                    vless_id: str | None = None):
    """Пулы v2: доп-контейнеры connection- и ПАРНЫХ (split) пулов тарифа (по одному
    на пул, в очереди sort_order). Connection-пул = наименее нагруженный сервер пула
    → одно его подключение нужного типа; split-пул (SUB_POOL_SPLIT_ENABLED) = тот же
    сервер, но ДВА его подключения в одном контейнере (tcp→одно, udp→другое,
    build_split_profile). Оба — без observatory/балансировщика и БЕЗ АВТО-дублей.
    Контейнеры ДОБАВЛЯЮТСЯ к обычной подписке (и к bypass-записям) — не заменяют;
    вызывающий кладёт их в build_subscription(pool_profiles). Работает и на
    bypass-, и на обычных тарифах. Возвращает list[dict] (пустой → нет пулов).

    Имя контейнера — имя ПОДКЛЮЧЕНИЯ (remark до '|'), НИКОГДА имя пула; пусто →
    фолбэк на имя сервера. Спец-подключения (`| pool`, напр. Gemini-xHTTP)
    выбираются приоритетно (prefer_pool) и в обычные контейнеры не попадают.

    ПРОВИЖН: если сервер пула УЖЕ отдаётся клиенту обычными контейнерами
    (`served_ids`) — клиент там уже привязан ко всем инбаундам, отдельно не
    трогаем (обычный синк). Если НЕ отдаётся — СОЛО-провижн: клиента привязываем
    ТОЛЬКО к инбаунду нужного типа (conn_types → attach+detach), т.е. ровно одно
    подключение. Несколько пулов на одном сервере → объединяем их conn_types в
    один синк (не отпинываем друг друга)."""
    from stores import pool_overrides, pool_store
    from stores import server_store as _ss
    _vid = vless_id or device_id      # эффективный vless-id (мигрированный client_uuid или device_id)
    async with app.state.db.acquire() as conn:
        pools = await pool_store.get_connection_pools_for_plan(
            conn, int(device["plan_id"]))
        # ПАРНЫЕ (split) пулы — только при SUB_POOL_SPLIT_ENABLED (иначе инертны).
        split_pools = (await pool_store.get_split_pools_for_plan(conn, int(device["plan_id"]))
                       if config.SUB_POOL_SPLIT_ENABLED else [])
    if device.get("period_pools") is not None:
        allowed = set(device["period_pools"])
        pools = [p for p in pools if p["pool"]["id"] in allowed]
        split_pools = [p for p in split_pools if p["pool"]["id"] in allowed]
    if not pools and not split_pools:
        return []
    served = served_ids or set()
    load_map = await _ss.server_load_map_cached()
    # Фаза 1: по каждому пулу выбрать сервер+подключение (без похода в панель).
    picks: list[dict] = []          # {pool, chosen}
    by_server: dict[int, set[str]] = {}   # server_id → нужные conn_types (для соло)
    for cp in pools:
        if not cp["connections"]:
            continue
        chosen = pool_overrides.resolve_pool_connection(cp["connections"], load_map)
        if not chosen:
            continue
        sid = int(chosen["server_id"])
        picks.append({"pool": cp["pool"], "chosen": chosen})
        if sid not in served:
            ct = (chosen.get("conn_type") or "").strip().lower()
            if ct:
                by_server.setdefault(sid, set()).add(ct)
            else:
                by_server.setdefault(sid, set())   # пусто = любое (без фильтра)
    # ПАРНЫЕ (split) пулы: тот же выбор сервера (наименее нагруженный), но у строки
    # ДВА типа — conn_type=UDP-сторона, conn_type2=TCP-сторона (обе с ЭТОГО сервера).
    for cp in split_pools:
        if not cp["connections"]:
            continue
        chosen = pool_overrides.resolve_pool_connection(cp["connections"], load_map)
        if not chosen:
            continue
        sid = int(chosen["server_id"])
        picks.append({"pool": cp["pool"], "chosen": chosen, "split": True})
        if sid not in served:
            udp_t, tcp_t = pool_overrides.split_pair(chosen)
            b = by_server.setdefault(sid, set())   # обе пустые → без фильтра (fail-soft)
            for _t in (udp_t, tcp_t):
                if _t:
                    b.add(_t)
    if not picks:
        return []
    # Фаза 2: собрать ссылки по серверам. Не-served → СОЛО (conn_types объединены);
    # served → обычный синк (клиент уже привязан ко всему).
    links_by_server: dict[int, list[tuple[dict, list[str]]]] = {}
    for sid in {int(p["chosen"]["server_id"]) for p in picks}:
        if sid in served:
            grouped = await xray_api.get_client_links_grouped(
                _vid, email, servers_filter={sid},
                apply_client_stream=True)   # правка инбаунда и для пул-подключений (за флагом)
        else:
            cts = by_server.get(sid) or set()
            grouped = await xray_api.get_client_links_grouped(
                _vid, email, servers_filter={sid},
                conn_types=(cts or None),
                apply_client_stream=True)   # правка инбаунда и для пул-подключений (за флагом)
        links_by_server[sid] = grouped
    # Фаза 3: собрать контейнеры.
    out: list[dict] = []
    for p in picks:
        chosen = p["chosen"]
        sid = int(chosen["server_id"])
        grouped = links_by_server.get(sid) or []
        if not grouped:
            continue
        uris = [u for _s, us in grouped for u in us]
        ov = pool_overrides.resolve_pool_overrides(
            p["pool"], _pool_global_defaults())
        hr = xray_json.load_routing_config(ov.get("routing_ref"))
        ibp = (p["pool"].get("inbound_protocol") or None)
        if p.get("split"):
            # ПАРНЫЙ контейнер: по URI под каждую сторону (udp/tcp) с этого сервера.
            udp_t, tcp_t = pool_overrides.split_pair(chosen)
            uri_udp = pool_overrides.pick_uri_for_conn(uris, udp_t, prefer_pool=True)
            uri_tcp = pool_overrides.pick_uri_for_conn(uris, tcp_t, prefer_pool=True)
            # Какая сторона главная (имя + первый outbound): ПЕР-ПУЛ split_primary,
            # иначе глобальный SUB_SPLIT_PRIMARY_PROTO (частное поверх общего).
            _primary = (p["pool"].get("split_primary") or "").strip() \
                or config.SUB_SPLIT_PRIMARY_PROTO
            primary_udp = pool_overrides.split_primary_is_udp(udp_t, tcp_t, _primary)
            # имя — с главной стороны (fail-soft: нет её URI → другая сторона → сервер)
            name_uri = (uri_udp if primary_udp else uri_tcp) or uri_tcp or uri_udp
            shown = (pool_overrides.conn_display_name(name_uri, email) if name_uri else "") \
                or xray_json.server_shown_name(grouped[0][0])
            prof = xray_json.build_split_profile(
                shown, uri_tcp, uri_udp, kind, happ_routing=hr, overrides=ov,
                inbound_protocol=ibp, user_agent=user_agent, primary_udp=primary_udp,
                keep_geo=keep_geo,
            )
            if prof:
                out.append(prof)
            continue
        uri = pool_overrides.pick_uri_for_conn(
            uris, chosen.get("conn_type", ""), prefer_pool=True)
        if uri is None:                   # тип не нашёлся → любое подключение
            uri = uris[0] if uris else None
        if not uri:
            continue
        shown = pool_overrides.conn_display_name(uri, email) \
            or xray_json.server_shown_name(grouped[0][0])
        prof = xray_json.build_connection_profile(
            shown, uri, kind, happ_routing=hr, overrides=ov,
            inbound_protocol=ibp,
            user_agent=user_agent, keep_geo=keep_geo,
        )
        if prof:
            out.append(prof)
    # Диагностика «почему не отдаётся» (только когда у тарифа ЕСТЬ split-пул → low-volume):
    # split_pools=0 и этой строки нет → пул не привязан к тарифу (plan_pools) или флаг off.
    if split_pools:
        _n_split = sum(1 for p in picks if p.get("split"))
        log.info("pool v2 split: dev=%s plan=%s split_pools=%d picks=%d контейнеров=%d",
                 device_id, device.get("plan_id"), len(split_pools), _n_split, len(out))
    return out


def _sub_stub_lines(remarks: list[str]) -> list[str]:
    """«Не работает»-заглушки: vless на 127.0.0.1, по одной на remark — чтобы в списке
    клиента (V2Box/HAPP/Hiddify) было видно состояние stopped/paused. Короткие remark
    (≤22 симв.; длинные UI обрезает). Чистая; используется в /sub и в админ-превью."""
    return [
        f"vless://00000000-0000-0000-0000-000000000000@127.0.0.1:{i + 1}"
        f"?type=tcp&security=none#{quote(r)}"
        for i, r in enumerate(remarks)
    ]


def _sub_stub_b64(remarks: list[str]) -> str:
    """base64-тело stub-подписки для `_build_sub_response`."""
    return base64.b64encode("\n".join(_sub_stub_lines(remarks)).encode("utf-8")).decode("utf-8")


async def _sub_failsoft_response(request: Request, device_id: str) -> Response:
    """Аварийная отдача /sub, когда основной обработчик упал с необработанной
    ошибкой (транзиентный сбой БД/xray/Redis на cache-miss). /sub на боевом НЕ
    должен отдавать 500 — всегда отдаём последнюю известную конфигурацию:
      1) Redis-кэш последнего ответа (`sub_cache`);
      2) последние собранные ссылки из БД (`devices.key_string` — durable-кэш,
         переживает рестарт/протухание Redis);
      3) stub «временная ошибка, повторите» — чтобы клиент не падал, но 200, не 500.
    Каждый шаг в своём try — любой сбой проваливается к следующему; абсолютный
    минимум — сырой Response (не 500)."""
    # 1) Redis-кэш.
    try:
        cached = await sub_cache.get_cached_response(device_id)
        if cached:
            _json = cached.get("fmt") == "json"
            return await _build_sub_response(
                content=cached["body"],
                expires_at_unix=cached.get("expires_at_unix"),
                stopped=False, request=request,
                total_bytes=cached.get("total_bytes", 0),
                used_bytes=cached.get("used_bytes", 0),
                announce_override=cached.get("announce"),
                happ_routing=None if _json else cached.get("happ_routing"),
                content_type=("application/json; charset=utf-8" if _json
                              else "text/plain; charset=utf-8"),
            )
    except Exception as e:
        log.warning("sub failsoft: кэш недоступен dev=%s: %s", device_id, e)
    # 2) Durable last-good из БД (devices.key_string).
    try:
        async with app.state.db.acquire() as conn:
            ks = await conn.fetchval(
                "SELECT key_string FROM devices WHERE id = $1", device_id)
        if ks:
            body = base64.b64encode(ks.encode("utf-8")).decode("utf-8")
            return await _build_sub_response(
                content=body, expires_at_unix=None, stopped=False, request=request)
    except Exception as e:
        log.warning("sub failsoft: key_string недоступен dev=%s: %s", device_id, e)
    # 3) Абсолютный минимум — stub, но 200 (клиент повторит позже), не 500.
    try:
        return await _build_sub_response(
            content=_sub_stub_b64(["⚠ Временная ошибка", "Повторите позже"]),
            expires_at_unix=None, stopped=True, request=request)
    except Exception:
        return Response(
            content=_sub_stub_b64(["⚠ Временная ошибка"]),
            media_type="text/plain; charset=utf-8")


async def _serve_cached_entry(entry: dict, request: Request, device_id: str) -> Response:
    """Отдать готовое тело из кэш-записи /sub (json/plain) — общий путь для cache-hit и
    serve-stale (Phase 3): точно повторяет формат, что писал set_cached_response. Для
    stale-отдачи вызывающий уже решил, что kind подходит (JSON отдаём только того же вида).

    Phase 3c (квота отвязана от тела): заголовок «X из Y ГБ» ДИНАМИЧЕН, поэтому для
    обход-тарифа считаем его СВЕЖИМ на каждую отдачу (used — из 5-мин-кэша origin, total —
    из БД; 1 дешёвый indexed-запрос ТОЛЬКО у bypass, обычные квоты не имеют и не платят), а
    не берём устаревший из тела → bypass живёт на длинном TTL как все, без костыля 300с.
    fail-soft: сбой пересчёта → отдаём квоту из записи. Легаси-запись без is_bypass → как есть."""
    total_b = entry.get("total_bytes", 0)
    used_b = entry.get("used_bytes", 0)
    if (entry.get("is_bypass") or total_b) and entry.get("user_id"):
        try:
            async with app.state.db.acquire() as conn:
                _q = await device_service.bypass_quota_bytes(
                    conn, int(entry["user_id"]), device_id)
            if _q:
                used_b, total_b = _q
            else:
                used_b, total_b = 0, 0
        except Exception as e:                       # noqa: BLE001 — квота не критична
            log.warning("sub quota refresh (cache) dev=%s: %s", device_id, e)
    if entry.get("fmt") == "json":
        return await _build_sub_response(
            content=entry["body"], expires_at_unix=entry.get("expires_at_unix"),
            stopped=False, request=request, apply_fp=True,
            total_bytes=total_b, used_bytes=used_b,
            announce_override=entry.get("announce"),
            has_tg=entry.get("has_tg"), has_email=entry.get("has_email"),
            content_type="application/json; charset=utf-8")
    return await _build_sub_response(
        content=entry["body"], expires_at_unix=entry.get("expires_at_unix"),
        stopped=False, request=request, apply_fp=True,
        total_bytes=total_b, used_bytes=used_b,
        announce_override=entry.get("announce"), happ_routing=entry.get("happ_routing"),
        has_tg=entry.get("has_tg"), has_email=entry.get("has_email"))


async def _lifeline_sub(device, request, *, notice_remarks=None):
    """Пулы v2 / M4: lifeline для остановленных/на паузе JSON-подписок. Отдаёт
    TG-only контейнер (Telegram→proxy, остальное→direct) через ОБЩИЙ
    LIFELINE_UUID (не глушится bulkDisable) с наименее нагруженного сервера
    lifeline-пула. Возвращает (kind, json_body) или None (флаг off / нет пула /
    нет LIFELINE_UUID / не собралось → вызывающий отдаёт обычный stub).

    ⚠ Реальная защита от абуза — СЕРВЕРНЫЙ routing lifeline-инбаунда на ноде
    (только TG, остальное block); клиентский TG-only routing — лишь UX."""
    if not config.SUB_LIFELINE_ENABLED or not config.LIFELINE_UUID:
        return None
    if (device["sub_format"] or "plain") != "json":
        return None      # lifeline только для JSON (plain так не порулить)
    from core import db as _lldb
    from stores import pool_overrides, pool_store
    from stores import server_store as _ss
    # ВАЖНО: общий db.get_pool(), НЕ app.state.db — зовётся и из sihaweb (/sub), и из
    # sihaadmin (превью подписки), где web-app.state.db не поднят (был AttributeError,
    # маскировался в превью под «stub»).
    pool = await _lldb.get_pool()
    async with pool.acquire() as conn:
        lp = await pool_store.get_lifeline_pool(conn)
    if not lp or not lp["connections"]:
        return None
    load_map = await _ss.server_load_map_cached()
    chosen = pool_overrides.resolve_pool_connection(lp["connections"], load_map)
    if not chosen:
        return None
    # READ-ONLY ссылки lifeline-клиента ПРЯМО из lifeline-инбаунда (без провижна и без
    # исключающего `_eligible_inbounds`-фильтра — иначе для самого lifeline-клиента пусто,
    # боевой регресс). Гарантированно только lifeline-инбаунд → не утечёт обычный доступ.
    srv, uris = await xray_api.get_lifeline_links(int(chosen["server_id"]))
    if not uris:
        return None
    uri = pool_overrides.pick_uri_for_conn(uris, chosen.get("conn_type", ""))
    if uri is None:
        uri = uris[0] if uris else None
    if not uri:
        return None
    kind = xray_json.client_kind_from_ua(request.headers.get("user-agent", ""))
    ov = pool_overrides.resolve_pool_overrides(lp["pool"], _pool_global_defaults())
    hr = xray_json.load_routing_config(ov.get("routing_ref"))
    # Имя контейнера — фиксированное «Телеграм» (config, не имя ноды): юзер должен
    # видеть, что это TG-канал, а не «NL Нидерланды», и не переименовывать вручную.
    prof = xray_json.build_connection_profile(
        (config.LIFELINE_CONTAINER_NAME or "").strip() or xray_json.server_shown_name(srv),
        uri, kind, happ_routing=hr, overrides=ov, telegram_only=True,
        user_agent=request.headers.get("user-agent", ""),
    )
    if not prof:
        return None
    # Фейковые «пополните баланс» контейнеры ПОД TG-каналом (blackhole, не работают)
    # — чтобы paused/expired юзер точно заметил, что на паузе, а не думал что всё ок.
    profiles = [prof]
    for rm in (notice_remarks or []):
        try:
            np = xray_json.build_notice_profile(rm, kind)
            if np:
                profiles.append(np)
        except Exception:
            pass
    return kind, json.dumps(profiles, ensure_ascii=False)


def _lifeline_diag_reason(*, enabled: bool, has_uuid: bool, sub_format: str,
                          has_pool: bool, has_conns: bool, has_chosen: bool,
                          uris_count: int, sid=None, marker: str = "lifeline") -> str:
    """Чистая: почему paused/stopped JSON-устройство падает на stub вместо lifeline.
    '' → всё ок (проблема не в этих шагах, lifeline должен строиться). Порядок шагов
    ТОЧНО как в `_lifeline_sub`. Тест=бой (`tests/test_lifeline_links.py`)."""
    if not enabled:
        return "SUB_LIFELINE_ENABLED = false — lifeline выключен в настройках"
    if not has_uuid:
        return "LIFELINE_UUID не задан"
    if sub_format != "json":
        return (f"тариф не json (sub_format={sub_format!r}) — lifeline работает "
                "только для json-подписок")
    if not has_pool:
        return ("нет lifeline-пула — в админке создай пул kind='lifeline' и добавь "
                "в него сервер(ы) с lifeline-инбаундом")
    if not has_conns:
        return "lifeline-пул есть, но в нём нет активных подключений (сервер не активен?)"
    if not has_chosen:
        return "не выбралось подключение из lifeline-пула"
    if uris_count == 0:
        return (f"сервер lifeline-пула id={sid}: 0 рабочих ссылок — на нём нет "
                f"ВКЛЮЧЁННОГО инбаунда с маркером '{marker}' в remark, либо панель "
                "не отдала ссылку lifeline-клиента")
    return ""


async def _lifeline_diag(device) -> str:
    """Read-only диагностика для админ-превью: собирает факты по шагам `_lifeline_sub`
    и зовёт чистую `_lifeline_diag_reason`. Ничего не провижит. '' → lifeline должен
    строиться (значит проблема глубже — в самой ссылке/роутинге инбаунда)."""
    enabled = bool(config.SUB_LIFELINE_ENABLED)
    has_uuid = bool(config.LIFELINE_UUID)
    sub_format = (device.get("sub_format") or "plain")
    marker = getattr(config, "NODE_LIFELINE_INBOUND_MARKER", "lifeline") or "lifeline"
    if not (enabled and has_uuid and sub_format == "json"):
        return _lifeline_diag_reason(
            enabled=enabled, has_uuid=has_uuid, sub_format=sub_format,
            has_pool=False, has_conns=False, has_chosen=False,
            uris_count=0, marker=marker)
    from core import db as _lldb
    from stores import pool_overrides, pool_store
    from stores import server_store as _ss
    pool = await _lldb.get_pool()   # общий пул: работает и в sihaadmin (превью)
    async with pool.acquire() as conn:
        lp = await pool_store.get_lifeline_pool(conn)
    has_conns = bool(lp and lp["connections"])
    chosen = None
    if has_conns:
        load_map = await _ss.server_load_map_cached()
        chosen = pool_overrides.resolve_pool_connection(lp["connections"], load_map)
    sid = int(chosen["server_id"]) if chosen else None
    uris_count = 0
    if chosen:
        try:
            _srv, uris = await xray_api.get_lifeline_links(sid)
            uris_count = len(uris or [])
        except Exception as e:
            return f"get_lifeline_links(server_id={sid}) упал: {type(e).__name__}: {e}"
    return _lifeline_diag_reason(
        enabled=enabled, has_uuid=has_uuid, sub_format=sub_format,
        has_pool=bool(lp), has_conns=has_conns, has_chosen=bool(chosen),
        uris_count=uris_count, sid=sid, marker=marker)


@app.get("/sub/{device_id}")
async def get_subscription(request: Request, device_id: str):
    """Тонкая обёртка: /sub на боевом НИКОГДА не должен отдавать 500. Любая
    необработанная ошибка основного пути (транзиентный сбой БД/xray/Redis на
    cache-miss) → fail-soft на последнюю известную конфигурацию (кэш/БД/stub)."""
    try:
        access = await sub_cache.term_access(request.app.state.db,device_id)
    except Exception as exc:
        log.error("subscription access unavailable cause=%s",type(exc).__name__)
        return Response(status_code=503,headers={"Cache-Control":"no-store"})
    try:
        return await _get_subscription_impl(request, device_id, access=access)
    except Exception:
        log.exception("/sub %s — необработанная ошибка, fail-soft на кэш", device_id)
        try:
            metrics.sub_requests_total.labels(status="error_fallback").inc()
        except Exception:
            pass
        if access is not None:
            return Response(status_code=503,headers={"Cache-Control":"no-store"})
        return await _sub_failsoft_response(request, device_id)


async def _get_subscription_impl(request: Request, device_id: str, warm: bool = False, *, access=None):
    # warm=True — ФОНОВАЯ пересборка кэша (Phase 3e): НЕ клиентский запрос, а разогрев.
    # Строим конфиг и пишем кэш, но пропускаем ВСЕ клиентские побочки: телеметрию, HWID-
    # гейт/регистрацию, IP-трекинг/лимит, чарджбэк-энфорс, ленивую активацию/списание,
    # GC, короткую миграцию, уведомления. cached форсим в None (ниже) → идём прямо в билд.
    if warm:
        access = await sub_cache.term_access(request.app.state.db,device_id)
    if access is not None and not access["allowed"]:
        return Response(status_code=403,headers={"Cache-Control":"no-store"})
    revision = access["revision"] if access else None
    real_ip = _real_ip(request)
    # Этап исследования: пишем сырьё о запросе (UA/IP/URL/заголовки) в фоне.
    # ДО любого return (cache-hit, stub, locked) — чтобы в ленту попадал
    # КАЖДЫЙ GET /sub, включая cache-hit'ы (по ним и считаем частоту «обновить»).
    if not warm:
        _capture_sub_telemetry(request, device_id, real_ip)

    # «Умные» кнопки карточки подписки (SUB_LINK_SMART_ENABLED): has_tg/has_email
    # юзера. Мемоизация на запрос (один SELECT, переиспользуется JSON- и plain-
    # ветками + кладётся в кэш). Флаг выключен → (None, None) → прежняя логика.
    # user_id закрывается по позднему связыванию (присваивается ниже, зовём после).
    _auth_box: dict = {}
    async def _sub_auth_methods():
        if "v" not in _auth_box:
            _auth_box["v"] = (await _user_auth_methods(user_id)
                              if config.SUB_LINK_SMART_ENABLED else (None, None))
        return _auth_box["v"]

    # DEBUG-ключ (создан из админки для проверки выдачи): освобождаем от
    # HWID-enforce и IP-лимита — иначе не проверить конфиг на нескольких
    # реальных клиентах (каждый шлёт свой hwid → TOFU-mismatch) и curl с разных
    # сетей упирался бы в IP-лимит. Дешёвый Redis sismember (fail-soft False).
    sub_is_debug = await sub_cache.is_debug_device(device_id)

    # Пер-ключ экспериментальный конфиг debug-устройства (devices.debug_config,
    # правится в Админке → Debug-ключи): disable_geo_strip + container_override.
    # Читаем ТОЛЬКО для debug-ключей (обычных не трогаем; у них cache-hit ниже).
    # keep_geo прокидывается в билдеры (гео для desktop-vanilla), container_override
    # накатывается на готовые контейнеры перед отдачей. debug-ключи и так обходят
    # кэш /sub → правка конфига видна мгновенно.
    debug_cfg: dict | None = None
    if sub_is_debug:
        try:
            async with app.state.db.acquire() as _dc:
                _raw = await _dc.fetchval(
                    "SELECT debug_config FROM devices WHERE id = $1", device_id)
            debug_cfg = xray_json.sanitize_debug_config(_raw)
        except Exception as e:
            log.warning("debug_config read fail dev=%s: %s", device_id, e)
            debug_cfg = {}
    keep_geo = xray_json.debug_keep_geo(debug_cfg, config.SUB_DEBUG_DISABLE_GEO_STRIP)
    # Debug-ключ по умолчанию ведёт себя как ОБЫЧНЫЙ (использует кэш /sub + может иметь
    # HWID-лимит), иначе тест «врёт» про поведение прода. Опции в debug_config:
    #   • no_cache=True → обходит кэш (живой тест правок конфига);
    #   • device_limit 1..6 → N-HWID как у обычной подписки (0 = безлимит, прежнее).
    debug_no_cache = xray_json.debug_no_cache(debug_cfg)
    debug_dev_limit = xray_json.debug_device_limit(debug_cfg)

    # Чарджбэк-блок по hwid (до cache-hit): любой заход с hwid из
    # чарджбэк-блэклиста режем сразу — даже если это НОВЫЙ ЛК/устройство того
    # же физического клиента. Один индексированный запрос, только когда в
    # запросе есть x-hwid. См. stores/chargeback.
    if not warm and config.CHARGEBACK_ENFORCE_ENABLED:
        _cb_hwid = (request.headers.get("x-hwid") or "").strip()[:64]
        if _cb_hwid:
            from stores import chargeback, notifications
            if await chargeback.is_hwid_blacklisted(request.app.state.db, _cb_hwid):
                metrics.sub_requests_total.labels(status="chargeback_blocked").inc()
                # Антифрод-алерт админу: заход с hwid из ЧС (дедуп 1/сутки на hwid,
                # иначе /sub спамил бы). Fire-and-forget.
                if await chargeback.should_alert_hwid_hit(_cb_hwid):
                    await notifications.notify_admin_alert(
                        f"🛡 <b>Антифрод</b>\n\nЗаход в /sub с hwid из ЧС: "
                        f"<code>{_cb_hwid}</code>\ndevice=<code>{device_id}</code>, "
                        f"ip={real_ip or '—'}. Доступ заблокирован.",
                        thread_id=config.ALERTS_TOPIC_ANTIFRAUD,
                    )
                return await _hwid_block_response(request)

    # HWID-привязка (до cache-hit, иначе кэш обойдёт проверку). Замок по hwid:
    #   • устройство не привязано + есть x-hwid → TOFU-привязка;
    #   • привязано и hwid чужой → лог+метрика; при enforce → stub «обновите ключ».
    #   • нет x-hwid → не форсим (клиенты без hwid).
    # bound_hwid нужен и для exempt IP-лимита ниже (привязанные — без лимита).
    # fp (отпечаток устройства) используем и для уведомлений о подключении ниже.
    bound_hwid = None
    fp = None
    if not warm and (access is not None or config.SUB_HWID_ENABLED) and (not sub_is_debug or debug_dev_limit):
        fp = _hwid_fingerprint(request)
        # No-HWID блок (анти-«взломанный клиент / curl»): запрос без x-hwid и без
        # байпаса → ФЕЙКОВЫЙ конфиг (stub на 127.0.0.1) + announce «приложение не
        # поддерживается», БЕЗ lifeline и БЕЗ упоминания hwid (иначе подделают в curl).
        # Байпас: debug-ключи уже исключены выше (not sub_is_debug), секрет-заголовок —
        # `_sub_hwid_secret_ok` (владелец тестирует через curl). Решение — чистая
        # hwid_connections.no_hwid_block (тест=бой).
        if hwid_connections.no_hwid_block(
                block_enabled=config.SUB_BLOCK_NO_HWID,
                has_hwid=bool(fp["hwid"]),
                bypass=_sub_hwid_secret_ok(request)):
            metrics.sub_requests_total.labels(status="no_hwid_blocked").inc()
            log.info("/sub no-hwid блок dev=%s ip=%s app=%s", device_id,
                     real_ip or "—", fp["app_name"])
            announce = (await bc.get_message("sub_unsupported_announce")
                        or _SUB_UNSUPPORTED_ANNOUNCE)
            return await _build_sub_response(
                content=_sub_stub_b64([_SUB_UNSUPPORTED_REMARK]),
                expires_at_unix=None, stopped=True, request=request,
                announce_override=announce)
        deny, bound_hwid, slot_event = await _hwid_gate(
            request.app.state.db, device_id, fp, cap_override=access["tier"] if access else debug_dev_limit)
        if deny:
            metrics.sub_hwid_total.labels(result="mismatch").inc()
            log.warning(
                "HWID deny для %s: req=%s (app=%s os=%s model=%s) enforce=%s",
                device_id, fp["hwid"], fp["app_name"],
                fp["device_os"], fp["device_model"], config.SUB_HWID_ENFORCE,
            )
            await _hwid_record_mismatch(request.app.state.db, device_id)
            if access or config.SUB_HWID_ENFORCE:
                metrics.sub_hwid_total.labels(result="blocked").inc()
                metrics.sub_requests_total.labels(status="hwid_blocked").inc()
                return await _hwid_block_response(request)
        # Зарегистрирован НОВЫЙ HWID-слот (slot_event != None на deny=False) →
        # уведомление «в подписку добавлено новое устройство». Правило — чистая
        # hwid_connections.notify_on_slot: count>=2 всегда; count==1 только если
        # подписка УЖЕ была активна (повторное добавление после «Обновить ключ»/сброса
        # слотов — «активирована» повторно не придёт). На свежей активации count==1
        # не шлём (его закрывает «подписка активирована»). Лог всегда — для диагностики.
        if slot_event:
            _do_notify = (config.SUB_CONNECT_NOTIFY_ENABLED
                          and bool(slot_event["user_id"])
                          and hwid_connections.notify_on_slot(
                              count=slot_event["count"],
                              already_active=slot_event.get("already_active", False)))
            log.info("/sub HWID-слот dev=%s: %s из %s (app=%s model=%s) notify=%s",
                     device_id, slot_event["count"], slot_event["cap"],
                     fp["app_name"], fp["device_model"], _do_notify)
            if _do_notify:
                from stores import notifications
                _fire_connect_notify(notifications.notify_device_added(
                    int(slot_event["user_id"]),
                    slot_event["device_short"] or device_id[:8],
                    slot_event["plan_name"],
                    hwid_connections.device_desc(fp),
                    int(slot_event["count"]), int(slot_event["cap"]),
                    device_id,
                    ref_key=hwid_connections.slot_ref_key(
                        device_id, fp["hwid"], slot_event.get("bound_at")),
                ))

    is_exempt = (not real_ip) or (real_ip in config.SUB_EXEMPT_IPS)

    # Sprint 3.C: IP-tracking через Redis ZSET (sliding window),
    # write-behind в LIST для async-сброса в device_ip_log.
    # fail-soft: при ошибке Redis (track_ip вернул 0) — fallback на DB.
    if not warm:   # фоновая пересборка не трекает IP и не применяет IP-лимит
        if is_exempt:
            unique_ip_count = await sub_cache.count_ips(device_id)
        else:
            unique_ip_count = await sub_cache.track_ip(device_id, real_ip)
            if unique_ip_count > 0:
                await sub_cache.enqueue_ip_write(device_id, real_ip)
        if unique_ip_count == 0 and not is_exempt:
            # Redis fail — fallback на исторический DB-путь (включает VPN-server
            # check и exempt check внутри).
            async with app.state.db.acquire() as conn:
                unique_ip_count = await _track_device_ip_db(conn, device_id, real_ip)
        # HWID-привязанные подписки освобождаем от IP-лимита (только в enforce-
        # режиме): при активной проверке hwid слив крайне маловероятен, а IP-лимит
        # мешал бы легитимной смене сетей (CGNAT/мобильный/wifi).
        ip_limit_exempt = bool(config.SUB_HWID_ENFORCE and bound_hwid) or sub_is_debug
        if unique_ip_count > config.SUB_MAX_UNIQUE_IPS and not ip_limit_exempt:
            log.warning("Подписка %s заблокирована: %s уникальных IP (лимит %s)",
                        device_id, unique_ip_count, config.SUB_MAX_UNIQUE_IPS)
            metrics.sub_requests_total.labels(status="locked_too_many_ips").inc()
            return Response(
                content=(f"Subscription locked: too many IPs ({unique_ip_count}/"
                         f"{config.SUB_MAX_UNIQUE_IPS}). Update key via bot."),
                status_code=403,
            )

    # Cache hit? Возвращаем сразу — без DB и без xray. Debug-ключ по умолчанию ведёт
    # себя как ОБЫЧНЫЙ (из кэша), чтобы тест отражал прод; обходит кэш ТОЛЬКО при
    # debug_config.no_cache (живой тест правок — тогда правка видна мгновенно). Правка
    # debug_config флашит кэш устройства (api/admin/debug_keys) → изменение видно и с кэшем.
    # warm (фоновая пересборка) ВСЕГДА строит заново (cached=None) → пропускает
    # fresh/stale/serve-stale и идёт прямо в билд, чтобы перезаписать кэш свежим телом.
    cached = None if (warm or (sub_is_debug and debug_no_cache)) else await sub_cache.get_cached_response(device_id)
    if cached and not sub_cache.valid_term_entry(cached,access):
        cached = None
    # Phase 3 (SWR): запись бывает fresh / stale (soft-флаш «пометить несвежей, держать как
    # last-good») / miss. fresh → отдаём сразу (горячий путь, панель не трогаем). stale →
    # держим как _prev (serve-stale, если пересборка ниже не удастся) и пересобираем. JSON
    # отдаём/храним как last-good ТОЛЬКО того же вида клиента (incy/happ/generic) — иначе miss.
    _prev = None
    if cached:
        _state = sub_swr.swr_state(cached, time.time(), sub_cache._resp_cache_ttl())
        _kind_ok = True
        if cached.get("fmt", "plain") == "json":
            _ua_hit = request.headers.get("user-agent", "")
            _kind_ok = (cached.get("kind")
                        == _sub_cache_kind(xray_json.client_kind_from_ua(_ua_hit), _ua_hit))
        if _kind_ok and _state == "fresh":
            metrics.sub_cache_total.labels(result="hit").inc()
            metrics.sub_requests_total.labels(status="ok").inc()
            return await _serve_cached_entry(cached, request, device_id)
        if _kind_ok and _state == "stale":
            # Окно ночного обслуживания нод: панели сейчас перезапускаются, пересборка
            # вернула бы НЕПОЛНЫЙ конфиг (часть нод не ответит) и легла бы в кэш на час.
            # Отдаём last-good и панели не трогаем — клиент этого не замечает.
            if await sub_cache.maintenance_active():
                metrics.sub_cache_total.labels(result="stale_served").inc()
                metrics.sub_requests_total.labels(status="ok").inc()
                return await _serve_cached_entry(cached, request, device_id)
            _prev = cached   # last-good: пересоберём ниже, при неудаче отдадим это тело

    # Несвежую (soft-флашнутую) запись пересобираем не чаще раза в SUB_REBUILD_BACKOFF_SEC
    # НА УСТРОЙСТВО (Redis-лок): иначе упавшую/медленную ноду долбили бы на каждый рефреш.
    # Лок занят (недавно пробовали) → отдаём last-good сразу, БЕЗ панели (serve-stale).
    if _prev is not None:
        try:
            _rr = await redis_store.get_redis()
            _may_rebuild = await _rr.set(f"sub:rebuild:{device_id}", "1",
                                         ex=config.SUB_REBUILD_BACKOFF_SEC, nx=True)
        except Exception:
            _rr = None
            _may_rebuild = True   # Redis недоступен — не блокируем пересборку
        if not _may_rebuild:
            metrics.sub_cache_total.labels(result="stale_served").inc()
            metrics.sub_requests_total.labels(status="ok").inc()
            return await _serve_cached_entry(_prev, request, device_id)
        # Phase 3e: держатель лока НЕ пересобирает синхронно (клиент ждал бы медленный
        # веер к панелям — через CDN рвётся «неизвестным типом контента»). Отдаём last-good
        # МГНОВЕННО, а пересборку гоним В ФОНЕ (ограничено потолком). Если фон не влез
        # (потолок) — снимаем лок, чтобы следующий запрос попробовал, и всё равно отдаём stale.
        if config.SUB_BG_REBUILD_ENABLED:
            if not _fire_sub_warm(request, device_id) and _rr is not None:
                try:
                    await _rr.delete(f"sub:rebuild:{device_id}")
                except Exception:
                    pass
            metrics.sub_cache_total.labels(result="stale_served").inc()
            metrics.sub_requests_total.labels(status="ok").inc()
            return await _serve_cached_entry(_prev, request, device_id)
        # Флаг выключен → старое поведение: синхронная пересборка ниже (held lock).

    metrics.sub_cache_total.labels(result="miss").inc()
    async with app.state.db.acquire() as conn:
        # Ленивая активация/возобновление (флаг DEFERRED_ACTIVATION_ENABLED): на
        # cache-miss «пробуждаем» подписку по ПЕРВОМУ /sub. Решение — чистая
        # activation.sub_wake_action (тест=бой):
        #   • 'activate' — pending (activated_at IS NULL): списываем pro-rata суток /
        #     цену по сетке / 0 (free) и активируем (`activate_device`); не хватает →
        #     пауза (ниже отдастся lifeline).
        #   • 'resume'   — уже активирована, но биллинг поставил на паузу (is_paused)
        #     или остановил ЛК (subscription_stopped) И есть ✓автопродление:
        #     возобновляем ПРИ /sub, а не на пополнении (`resume_device_on_sub`) —
        #     иначе двойное списание (топап + /sub). Не хватает → остаётся на паузе.
        #   • 'none'     — активна/работает ИЛИ пауза без автопродления (возврат
        #     кнопкой) — no-op.
        # Один дешёвый JOIN-чек; активные подписки → 'none'. fail-soft: /sub никогда
        # не падает из-за пробуждения; device ниже читается уже в пост-состоянии.
        # warm (фоновая пересборка) НИКОГДА не активирует/не списывает (риск двойного
        # списания) — только строит конфиг уже-активной подписки.
        if not access and not warm and config.DEFERRED_ACTIVATION_ENABLED and not sub_is_debug:
            try:
                _w = await conn.fetchrow(
                    "SELECT d.activated_at, "
                    "       COALESCE(d.is_paused, FALSE) AS is_paused, "
                    "       COALESCE(d.auto_renew, TRUE) AS auto_renew, "
                    "       COALESCE(u.subscription_stopped, FALSE) AS stopped, "
                    "       (u.balance_main + u.balance_bonus)::float8 AS bal "
                    "  FROM devices d JOIN users u ON u.user_id = d.user_id "
                    " WHERE d.id = $1", device_id)
                if _w:
                    _wa = _activation.sub_wake_action(
                        activated_at=_w["activated_at"],
                        is_paused=bool(_w["is_paused"]),
                        stopped=bool(_w["stopped"]),
                        auto_renew=bool(_w["auto_renew"]))
                    if _wa == "activate":
                        _act = await device_service.activate_device(conn, device_id)
                        log.info("/sub активация %s: %s", device_id, _act)
                        # Уведомление «Подписка активирована» + устройство (fire-and-forget).
                        if (config.SUB_CONNECT_NOTIFY_ENABLED and _act.get("activated")
                                and _act.get("user_id")):
                            from stores import notifications
                            _fire_connect_notify(
                                notifications.notify_subscription_activated(
                                    int(_act["user_id"]),
                                    _act.get("device_short") or device_id[:8],
                                    _act.get("plan_name") or "",
                                    hwid_connections.device_desc(fp),
                                    device_id,
                                    amount=float(_act.get("amount") or 0),
                                    cap=int(_act.get("user_count") or 1)))
                    elif _wa == "resume" and float(_w["bal"] or 0) > 0:
                        # Возобновляем ТОЛЬКО если на балансе хоть что-то есть —
                        # иначе платный резюм всё равно не пройдёт (InsufficientBalance),
                        # а lock_user + запросы впустую на каждый /sub paused-подписки
                        # (экономия на 100к; balance=0 — самая частая пауза «всё ушло»).
                        _act = await device_service.resume_device_on_sub(conn, device_id)
                        log.info("/sub возобновление %s: %s", device_id, _act)
            except Exception as e:                       # noqa: BLE001
                log.warning("/sub пробуждение %s упало (fail-soft): %s", device_id, e)
        device = await conn.fetchrow("""
            SELECT d.id, d.short_id, d.device_short, d.name, d.user_id, d.key_string,
                   d.links_updated_at, d.plan_id, d.expires_at,
                   d.assigned_server_ids, d.synced_server_ids, d.cdn_front_id,
                   sub.sync_state AS term_sync, sub.revision AS access_revision,
                   CASE WHEN sub.id IS NOT NULL THEN ARRAY(
                     SELECT pool_id FROM subscription_period_pools WHERE period_id=sub.active_period_id)
                     END AS period_pools,
                   d.client_uuid,
                   COALESCE(d.is_paused, FALSE) AS is_paused,
                   COALESCE(p.sub_format, 'plain') AS sub_format,
                   p.announce AS plan_announce, p.billing_period,
                   COALESCE(p.is_bypass, FALSE) AS is_bypass,
                   COALESCE(p.built_in_reserve, FALSE) AS built_in_reserve,
                   COALESCE(p.cdn_standalone, FALSE) AS cdn_standalone,
                   COALESCE(p.cdn_testing, FALSE) AS cdn_testing,
                   u.balance_main, u.balance_bonus, u.user_short,
                   u.subscription_expires_at,
                   COALESCE(u.is_chargeback_banned, FALSE) AS is_chargeback_banned,
                   COALESCE(u.is_frozen, FALSE) AS is_frozen,
                   -- P2: раньше читалось ВТОРЫМ запросом с новым acquire() из
                   -- пула — лишний round-trip на каждом cache-miss самого
                   -- частого эндпоинта. users уже приджойнен, берём здесь же
                   -- (заодно один консистентный снимок вместо двух чтений).
                   COALESCE(u.subscription_stopped, FALSE) AS subscription_stopped
            FROM devices d JOIN users u ON u.user_id = d.user_id
            LEFT JOIN subscriptions sub ON sub.device_id=d.id
            LEFT JOIN plans p ON p.id = d.plan_id
            WHERE d.id = $1
        """, device_id)

    if not device:
        metrics.sub_requests_total.labels(status="not_found").inc()
        return Response(content="User not found", status_code=404)

    # Чарджбэк-бан юзера: блокируем /sub (кэш инвалидируется при бане, поэтому
    # сюда доходим). Раннего hwid-блока мало — клиент мог зайти без x-hwid.
    if config.CHARGEBACK_ENFORCE_ENABLED and device["is_chargeback_banned"]:
        metrics.sub_requests_total.labels(status="chargeback_blocked").inc()
        return await _hwid_block_response(request)

    # Sprint 4: подписка отключена только если billing-cron не смог списать
    # (флаг subscription_stopped). Ручное уменьшение баланса админом или
    # рост daily_cost от добавления устройств — НЕ отключают сразу;
    # отключение наступит на ближайшем cron в 00:00 если не хватит.
    # Значение пришло ПЕРВЫМ запросом (см. SELECT выше) — второй acquire из
    # пула ради одной колонки убран.
    # Заморозка по спору (Platega Disputed) отдаётся тем же путём, что stopped
    # (lifeline/stub), только со своим announce. VPN не работает до разрешения спора.
    frozen = device["is_frozen"]
    stopped = device["subscription_stopped"] or frozen
    if stopped:
        metrics.sub_requests_total.labels(
            status=("frozen" if frozen else "inactive")).inc()
        # M4 lifeline: остановленному JSON-юзеру отдаём TG-only контейнер, чтобы
        # он дошёл до бота и пополнил (за SUB_LIFELINE_ENABLED, fail-soft →
        # обычный stub). expires/stopped=True сохраняем — клиент видит «истекло».
        # Единый announce «пополните баланс» И для lifeline, И для stub-пути (ниже) —
        # чтобы остановленный юзер видел одно и то же, а не рекламный дефолт на stub.
        stopped_announce = (
            (await bc.get_message("subscription_frozen_announce")
             or _SUB_FROZEN_ANNOUNCE)
            if frozen else
            (await bc.get_message("subscription_paused_announce")
             or _SUB_PAUSED_ANNOUNCE)
        )
        _ll_remarks = (["🧊 Спор по платежу", "🧊 Доступ заморожен"] if frozen
                       else ["❌ Пополните баланс", "❌ Подписка остановлена"])
        try:
            _ll = await _lifeline_sub(device, request, notice_remarks=_ll_remarks)
        except Exception as e:
            log.warning("lifeline sub fail dev=%s: %s", device_id, e)
            _ll = None
        if _ll is not None:
            return await _build_sub_response(
                content=_ll[1], expires_at_unix=None, stopped=True, request=request,
                announce_override=stopped_announce)
        # Sprint 4: вместо silent 403 отдаём stub-подписку — три коротких
        # vless'а на 127.0.0.1, чтобы в списке V2Box/HAPP/Hiddify было
        # хорошо видно «не работает» состояние. Короткие remark'и (≤22
        # символа) — длинные обрезаются UI'ем приложений.
        stub_b64 = _sub_stub_b64(
            ["🧊 Спор по платежу", "🧊 Доступ заморожен"] if frozen else
            ["❌ Недостаточно средств", "❌ Пополните баланс", "❌ Подписка остановлена"]
        )
        return await _build_sub_response(
            content=stub_b64,
            expires_at_unix=None,
            stopped=True,
            request=request,
            announce_override=stopped_announce,
        )

    # Partial billing: подписка юзера активна, но ЭТО устройство приостановлено
    # (is_paused=TRUE) — на прошлом биллинге не хватило баланса на все
    # устройства, приостановили новейшие. Отдаём stub + announce «пополни
    # баланс», клиент в панели тоже disable (bulkDisable при pause). Старые
    # устройства этого же юзера работают штатно (их /sub идёт обычным путём).
    if device["is_paused"]:
        metrics.sub_requests_total.labels(status="paused").inc()
        announce = (await bc.get_message("subscription_paused_announce")
                    or _SUB_PAUSED_ANNOUNCE)
        # M4 lifeline: то же для устройства на паузе (JSON) — TG-канал до бота.
        # announce «пополните баланс» передаём и в lifeline (иначе откат на рекламный).
        try:
            _ll = await _lifeline_sub(device, request,
                                      notice_remarks=["⏸ Пополните баланс", "⏸ Устройство на паузе"])
        except Exception as e:
            log.warning("lifeline sub (paused) fail dev=%s: %s", device_id, e)
            _ll = None
        if _ll is not None:
            return await _build_sub_response(
                content=_ll[1], expires_at_unix=None, stopped=True, request=request,
                announce_override=announce)
        stub_b64 = _sub_stub_b64([
            "⏸ Устройство на паузе",
            "⏸ Пополните баланс",
        ])
        return await _build_sub_response(
            content=stub_b64,
            expires_at_unix=None,
            stopped=True,
            request=request,
            announce_override=announce,
        )

    user_id = device["user_id"]
    short_id = device["short_id"]
    # Контекст для журнала ошибок (кнопка «Подробнее»): если фетч ссылок с ноды
    # упадёт/таймаутит — видно, что это /sub-рефреш именно этого устройства и каким
    # приложением (UA), а не системный вызов. Прокидывается в xray_api как err_ctx.
    _sub_err_ctx = {"caller": "sub_refresh", "device": short_id,
                    "ua": (request.headers.get("user-agent", "") or "")[:80]}
    # Per-device email: {user_short}_{device_short}. На старых записях, где
    # ещё не прошёл migrate_to_per_device.py — лениво генерим shorts.
    async with app.state.db.acquire() as conn:
        user_short = device["user_short"] or await users_store.ensure_user_short(conn, user_id)
        device_short = device["device_short"] or await users_store.ensure_device_short(
            conn, device_id, user_id,
        )
    email = users_store.email_for_device(user_short, device_short)

    # Заголовок subscription-userinfo: срок и квота обход-тарифа для клиента.
    #   expire — у бонус/месячного устройства СВОЙ срок (d.expires_at), иначе
    #     общий срок подписки юзера. Так бонус на 1 день показывает дату бонуса,
    #     а не подписки (после докупки промо-дней дата сдвигается автоматически).
    #   total/used — квота (ГБ) обход-тарифа: клиент покажет «X из Y ГБ» вместо
    #     «∞». None → безлимит (0/0). used обновляется на каждом /sub-miss (TTL 60с).
    _dev_exp = device["expires_at"] or device["subscription_expires_at"]
    sub_expires_unix = int(_dev_exp.timestamp()) if _dev_exp else None
    # Объявление подписки, приоритет 1: собственный announce ТАРИФА перекрывает
    # общий subscription_announce (приоритет 2). Пусто → общее (fallback в
    # _build_sub_response). Приоритет 0 (стоп/пауза/hwid) — отдельные пути выше.
    sub_announce = (device["plan_announce"] or "").strip() or None
    sub_total_bytes = 0
    sub_used_bytes = 0
    if device["is_bypass"] or device["billing_period"] == "term":
        try:
            async with app.state.db.acquire() as conn:
                _qb = await device_service.bypass_quota_bytes(conn, user_id, device_id)
            if _qb:
                sub_used_bytes, sub_total_bytes = _qb
        except Exception as e:
            log.warning("sub quota bytes fail dev=%s: %s", device_id, e)

    # Серверы подписки = ЗАКРЕПЛЁННЫЕ за устройством (assigned_server_ids), НЕ
    # пересчёт least-loaded на каждый /sub (иначе новый сервер перекидывал всех,
    # кто нажал «Обновить подписку»). Ребаланс (выбор новых) — только add_device /
    # update_key / ручной admin-ребаланс. НО убранный из тарифа/выключенный сервер
    # отсекаем (иначе «висит»); sub_changed=True → форсим рефреш ссылок ниже, чтобы
    # кэш обновился в течение TTL, а не завис на час. None = легаси (все серверы).
    sub_filter, sub_changed = await _sub_servers_filter(device, device_id)
    if access and (not sub_filter or device["access_revision"]!=revision):
        return Response(status_code=503,headers={"Cache-Control":"no-store"})

    # ── Ленивая миграция vless-id длинный→HEX12 на нодах (анти-ТСПУ) ──
    # Если устройство с длинным device_id ещё не мигрировано (client_uuid=NULL) и фича
    # включена — запускаем миграцию В ФОНЕ (не блокируя ответ). На ЭТОМ /sub отдаём
    # прежний (длинный) vless-id; короткий отдастся на следующем рефреше, когда бэкфон
    # проставит client_uuid и сбросит кэш. URL (device_id) НЕ меняется — клиент не
    # переимпортирует. Полный шорт URL — позже, вручную «Обновить ключ». См. short_uuid.
    if not warm and short_uuid.needs_node_migration(
            device_id, device["client_uuid"],
            enabled=config.SHORT_UUID_MIGRATE_EXISTING, is_debug=sub_is_debug):
        # Пустой фильтр (set()) = нет серверов тарифа → нечего мигрировать. None = легаси
        # (все активные) — мигрируем по всем.
        if (sub_filter is None or sub_filter) and len(_SHORT_MIG_TASKS) < _SHORT_MIG_MAX:
            _mig_filter = set(sub_filter) if sub_filter else None
            try:
                _r = await redis_store.get_redis()
                _lock = await _r.set(f"short_mig:{device_id}", "1", ex=300, nx=True)
            except Exception:
                _lock = True       # Redis недоступен — не блокируем миграцию (идемпотентна)
            if _lock:
                _fire_short_migration(device_id, email, _mig_filter)
    # Эффективный vless-id для провижена/сборки конфига: client_uuid (после миграции) либо
    # device_id. URL/кэш/БД — по-прежнему device_id.
    vless_id = short_uuid.effective_vless_id(device_id, device["client_uuid"])

    # ── JSON-подписка (тариф sub_format='json') ──
    # Вместо base64-ссылок отдаём Xray-конфиг (массив, 1 контейнер на сервер)
    # с burstObservatory + leastLoad-балансировщиком. Плюс кэшируем с fmt/kind,
    # чтобы cache-hit отдавал правильный вариант. Fail-soft: любая ошибка или
    # пустой конфиг → проваливаемся в обычную (plain) подписку ниже.
    if (device["sub_format"] or "plain") == "json":
        try:
            j_filter = sub_filter
            # Phase 5 (обход, новая модель): origin-нода = член пула, балансировщик
            # её выбирает, а в /sub она рендерится как CDN-контейнер с именем =
            # display_name сервера (без хардкода «СВОБОДА»). CDN-домены фронта
            # раздаются по кругу (round-robin), закрепляются в devices.cdn_front_id
            # (профиль не прыгает между refresh'ами). Только при SUB_CDN_ENABLED и
            # bypass-тарифе; иначе origin_fronts=None → паритет с обычной JSON.
            # Per-exit модель обхода: origin-ноды размечены инбаундами
            # «from-cdn | #<exit_id>». Из них строим АВТО-дубли (только для
            # совпавших exit-серверов, fallback через КОНКРЕТНЫЙ вход → выходной
            # IP не меняется) и один контейнер СВОБОДА (имя = display_name origin).
            # origin-ноды из нормального рендера ИСКЛЮЧАЕМ. Всё за SUB_CDN_ENABLED.
            bypass_ctx = None
            if config.SUB_CDN_ENABLED and device["is_bypass"]:
                from urllib.parse import parse_qs as _pq
                from urllib.parse import unquote as _uq
                from urllib.parse import urlparse as _up

                from stores import server_store as _ss
                async with app.state.db.acquire() as conn:
                    _fronts = await cdn_fronts_store.list_fronts(conn, enabled_only=True)
                    _origin_ids = set(await _ss.origin_server_ids(conn))
                    _srv_rows = await conn.fetch(
                        "SELECT id, COALESCE(NULLIF(display_name, ''), name) AS dname, "
                        "auto_suffix FROM servers")
                _sname = {int(r["id"]): (r["dname"] or f"#{r['id']}") for r in _srv_rows}
                _ssuf = {int(r["id"]): (r["auto_suffix"] or "") for r in _srv_rows}
                _assigned = set(j_filter) if j_filter is not None else None
                _assigned_origins = ({o for o in _origin_ids if o in _assigned}
                                     if _assigned is not None else set(_origin_ids))
                _normal_ids = ({s for s in _assigned if s not in _origin_ids}
                               if _assigned is not None else None)
                if _assigned_origins and _fronts:
                    _defaults = {"path": config.SUB_CDN_XHTTP_PATH,
                                 "uplink_method": config.SUB_CDN_UPLINK_METHOD,
                                 "padding_key": config.SUB_CDN_PADDING_KEY}
                    _sticky = device["cdn_front_id"]
                    _counter = 0
                    if not _sticky:
                        try:
                            _counter = await redis_store.incr("cdn:front_rr")
                        except Exception:
                            _counter = 0
                    # Тестируемые фронты (cdn_fronts.testing) — в отдельные
                    # контейнеры «Тестирование», НЕ в боевую ротацию АВТО/СВОБОДА.
                    _prod_fronts, _test_fronts = bypass.split_fronts_by_testing(_fronts)
                    # Роли (SUB_CDN_ROLES_ENABLED): обход — только role_bypass фронты;
                    # OFF → все боевые (легаси). resolve_origin_fronts выбирает origin-
                    # ноду и фронт-фолбэк (легаси-ветка / СВОБОДА).
                    _roles_on = config.SUB_CDN_ROLES_ENABLED
                    _bypass_fronts = (bypass.bypass_role_fronts(_prod_fronts)
                                      if _roles_on else _prod_fronts)
                    _ofronts, _persist = bypass.resolve_origin_fronts(
                        _assigned_origins, _bypass_fronts, _sticky, _counter, _defaults)
                    if _ofronts:
                        _oid = sorted(_ofronts)[0]
                        _front = _ofronts[_oid]
                        # Тест-фронты ЭТОЙ origin с явным test_path → довесить клиента
                        # на эти инбаунды (чтобы тест через конкретный служебный вход
                        # аутентифицировался). Пути валидируются по path_map ниже.
                        # ⚠️ Фронты с ФИКС-UUID (test_uuid) НЕ довешиваем — контейнер идёт
                        # под test_uuid, его держит на инбаунде владелец (1 клиент = тест).
                        _test_paths = ({(f.get("test_path") or "").strip()
                                        for f in _test_fronts
                                        if f.get("origin_server_id") == _oid
                                        and (f.get("test_path") or "").strip()
                                        and not (f.get("test_uuid") or "").strip()}
                                       if device["cdn_testing"] else set())
                        # Провижим клиента на origin ТОЛЬКО к используемым exit-входам
                        # (авто-дубли + СВОБОДА) + выбранные тест-входы, а не ко всем —
                        # за ОДИН fetch инбаундов (get_origin_exit_links: карта
                        # exit→inbound + path_map + решение + провижн + ссылки).
                        def _decide_keep(_exit_ids, _nids=(_normal_ids or set())):
                            _pre = bypass.bypass_render_plan(
                                _nids, [{"exit_id": e} for e in _exit_ids])
                            _u = set(_pre["auto_exits"])
                            if _pre["svoboda"] is not None:
                                _u.add(int(_pre["svoboda"]["exit_id"]))
                            return _u
                        _osrv, _ouris, _opathmap = await xray_api.get_origin_exit_links(
                            _oid, vless_id, email, _decide_keep,
                            extra_keep_paths=_test_paths,
                            err_ctx={**_sub_err_ctx, "path": "bypass_origin"})
                        _ogroups = [(_osrv, _ouris)] if _osrv else []
                        _oinbounds = []
                        for _srv, _uris in _ogroups:
                            for _u in _uris:
                                _frag = _uq(_up(_u).fragment or "")
                                _mk = bypass.parse_conn_marker(_frag)
                                if _mk["kind"] == "exit":
                                    _qp = _pq(_up(_u).query)
                                    _oinbounds.append({
                                        "exit_id": _mk["exit_id"],
                                        "path": (_qp.get("path") or ["/"])[0]})
                        _rplan = bypass.bypass_render_plan(_normal_ids or set(), _oinbounds)
                        _rep_path = (_rplan["svoboda"]["path"]
                                     if _rplan["svoboda"] else None)
                        # CDN-шаблоны (пара-блоб): один раз читаем файл, резолвим имя
                        # шаблона фронта → client_stream (отдаётся клиенту вербатим).
                        from stores import cdn_templates as _ctpl_mod
                        _ctpl = _ctpl_mod.load()
                        # Флаги тарифа РАЗВЕДЕНЫ (независимы): АВТО-дубли ↔
                        # built_in_reserve, СВОБОДА ↔ cdn_standalone. Раньше per-exit
                        # модель их игнорировала (всегда оба) → баг «АВТО без СВОБОДЫ
                        # не создаётся». Теперь галки работают по отдельности.
                        _auto_ids = (sorted(_rplan["auto_exits"].keys())
                                     if device["built_in_reserve"] else [])
                        # Раздаём РАЗНЫЕ CDN по авто-дублям (role_bypass фронты ЭТОЙ
                        # origin): 2 дубля → 2 CDN, 1 дубль → следующий по кругу.
                        # primary = стартовый фронт (СВОБОДА/идентичность контейнера).
                        _by_exit: dict = {}
                        if _roles_on:
                            _primary, _by_exit, _persist2 = bypass.distribute_exit_fronts(
                                _oid, _bypass_fronts, _auto_ids, _sticky,
                                _counter, _defaults)
                            if _primary:
                                _front = _primary
                            if _persist2:
                                _persist = _persist2
                        # Закрепляем стартовый фронт обхода (round-robin → sticky),
                        # чтобы профиль не прыгал между refresh'ами.
                        if _persist and _persist != _sticky:
                            async with app.state.db.acquire() as conn:
                                await conn.execute(
                                    "UPDATE devices SET cdn_front_id = $1 WHERE id = $2",
                                    _persist, device_id)
                        # per-exit АВТО: путь + (роли) СВОЙ CDN-фронт на каждый дубль.
                        _auto = {}
                        if device["built_in_reserve"]:
                            for eid, ib in _rplan["auto_exits"].items():
                                _ex = {"path": ib["path"]}
                                _bx = _by_exit.get(eid)
                                if _bx:
                                    _ex["front_domain"] = _bx["front_domain"]
                                    _ex["front_params"] = _bx["params"]
                                    _ex["template_stream"] = _ctpl_mod.client_stream(
                                        _ctpl, _bx["template"])
                                _auto[eid] = _ex
                        _sv = ({"name": _sname.get(_oid, "СВОБОДА"),
                                "path": _rplan["svoboda"]["path"]}
                               if (device["cdn_standalone"] and _rplan["svoboda"]) else None)
                        # Тестируемые фронты ЭТОЙ origin-ноды → отдельные контейнеры
                        # «Тестирование» (не в АВТО/СВОБОДУ), через тот же exit-вход.
                        _testing = (bypass.testing_front_containers(
                                        _test_fronts, _oid, path=_rep_path,
                                        defaults=_defaults,
                                        name=bypass_settings.testing_name(),
                                        valid_paths=set(_opathmap))
                                    if device["cdn_testing"] else [])
                        for _t in _testing:
                            _t["template_stream"] = _ctpl_mod.client_stream(
                                _ctpl, _t.get("template"))
                        bypass_ctx = {
                            "uuid": vless_id,
                            "front_domain": _front["front_domain"],
                            "front_params": _front.get("params") or {},
                            "template_stream": _ctpl_mod.client_stream(
                                _ctpl, _front.get("template")),
                            "auto_exits": _auto,
                            "svoboda": _sv,
                            "testing": _testing,
                            "auto_suffix": bypass_settings.auto_suffix(),
                            "auto_suffix_by_server": {
                                e: _ssuf[e] for e in _auto if _ssuf.get(e)},
                        }
                        log.debug(
                            "bypass %s: origin=%d auto=%s svoboda=%s testing=%d",
                            short_id, _oid, sorted(_auto), bool(_sv), len(_testing))
                # Нормальные контейнеры — БЕЗ origin-нод (они дают только АВТО/СВОБОДА).
                if _normal_ids is not None:
                    j_filter = _normal_ids
            _ua = request.headers.get("user-agent", "")
            kind = xray_json.client_kind_from_ua(_ua)
            # ── Пулы v2: connection-пулы тарифа → доп-контейнеры сверху ──
            # По одному на пул (очередь sort_order): наименее нагруженный сервер пула
            # → одно подключение, без observatory и БЕЗ АВТО-дублей. ДОБАВЛЯЮТСЯ к
            # обычным + обход-записям (не заменяют), работают и на bypass-, и на
            # обычных тарифах. За SUB_POOL_V2_ENABLED, fail-soft: ошибка → без пулов.
            pool_profiles: list[dict] = []
            if config.SUB_POOL_V2_ENABLED and device["plan_id"]:
                try:
                    # served_ids = серверы обычных контейнеров (там клиент уже
                    # привязан ко всем инбаундам → пул не соло-провижит их заново).
                    _served = set(j_filter) if j_filter else set()
                    pool_profiles = await _pool_connection_profiles(
                        device, device_id, email, kind, served_ids=_served,
                        user_agent=_ua, keep_geo=keep_geo, vless_id=vless_id)
                except Exception as e:
                    log.warning("pool v2 connection profiles fail dev=%s: %s",
                                device_id, e)
            # Пер-пул стратегия балансировщика ОБЫЧНЫХ контейнеров: регулярные
            # (server) пулы тарифа с заданной стратегией/observatory → карта
            # {server_id: пул} → build_subscription прокинет в build_profile.
            # Эффект только на мультитранспортных серверах пула (где балансировщик
            # вообще есть). Fail-soft: ошибка → без пер-пул стратегии (глобаль).
            server_overrides: dict = {}
            if config.SUB_POOL_V2_ENABLED and device["plan_id"] and j_filter:
                try:
                    from stores import pool_overrides as _po
                    from stores import pool_store as _ps
                    async with app.state.db.acquire() as _c:
                        _rpools = await _ps.get_server_pools_with_overrides(
                            _c, int(device["plan_id"]))
                    server_overrides = _po.server_pool_override_map(
                        _rpools, served_ids=j_filter)
                except Exception as e:
                    log.warning("pool strategy override fail dev=%s: %s",
                                device_id, e)
            if j_filter or bypass_ctx or pool_profiles:
                groups = await xray_api.get_client_links_grouped(
                    vless_id, email, servers_filter=j_filter,
                    apply_client_stream=True,        # правка конфигурации инбаунда (за флагом)
                    err_ctx={**_sub_err_ctx, "fmt": "json"},
                ) if j_filter else []
                json_cfg = xray_json.build_subscription(
                    groups, kind, bypass_ctx=bypass_ctx,
                    pool_profiles=pool_profiles, server_overrides=server_overrides,
                    user_agent=_ua, keep_geo=keep_geo)
                # Debug-ключ: пер-ключ оверрайд скелета контейнера (inbounds/log/
                # policy) — ПОВЕРХ каждого контейнера, даже если глобальный
                # SUB_CONTAINER_OVERRIDE_ENABLED выключен (это эксперимент на ключе).
                _dbg_ov = xray_json.debug_container_override(debug_cfg)
                if _dbg_ov and json_cfg:
                    for _c in json_cfg:
                        xray_json.apply_container_override(_c, _dbg_ov)
                if json_cfg:
                    json_body = json.dumps(json_cfg, ensure_ascii=False)
                    _jtg, _jem = await _sub_auth_methods()
                    if not (sub_is_debug and debug_no_cache):   # кэшируем, если не no_cache-debug
                        await sub_cache.set_cached_response(
                            device_id, json_body, None, sub_expires_unix,
                            fmt="json", kind=_sub_cache_kind(kind, _ua),
                            total_bytes=sub_total_bytes, used_bytes=sub_used_bytes,
                            announce=sub_announce,
                            is_bypass=bool(device["is_bypass"]), user_id=user_id,
                            has_tg=_jtg, has_email=_jem, access_revision=revision,
                        )
                    metrics.sub_requests_total.labels(status="ok").inc()
                    return await _build_sub_response(
                        content=json_body, expires_at_unix=sub_expires_unix,
                        stopped=False, request=request, apply_fp=True,
                        total_bytes=sub_total_bytes, used_bytes=sub_used_bytes,
                        announce_override=sub_announce,
                        has_tg=_jtg, has_email=_jem,
                        content_type="application/json; charset=utf-8",
                    )
            log.warning("JSON-подписка %s: пустой конфиг — fallback на plain", short_id)
        except Exception as e:
            log.warning("JSON-подписка %s fail: %s — fallback на plain", short_id, e)
        # Phase 3: JSON-сборка пустая/упала, но есть last-good того же вида — отдаём его
        # (serve-stale), а НЕ деградируем на plain-формат. Только для JSON-устройства.
        if _prev is not None:
            log.info("JSON-подписка %s: пересборка не удалась — отдаю last-good (serve-stale)", short_id)
            metrics.sub_cache_total.labels(result="stale_served").inc()
            metrics.sub_requests_total.labels(status="ok").inc()
            return await _serve_cached_entry(_prev, request, device_id)

    links_text = device["key_string"]

    last_update = device["links_updated_at"]
    now = utc_now()
    need_refresh = (
        not links_text or
        not last_update or
        sub_changed or  # состав серверов изменился (убрали из тарифа) → пересобрать сейчас
        (now - last_update).total_seconds() > SUB_REFRESH_SECONDS
    )

    if need_refresh:
        # REG-055: подписка обязана уважать Smart Routing тарифа. Без
        # servers_filter get_client_links_from_all_servers шёл по ВСЕМ
        # активным серверам и через _v32_sync_attachments сажал клиента
        # к inbound'ам чужих серверов — та же дыра что закрывали в 8.1
        # для add_device, только с другой стороны. Тариф без биндингов
        # (пустой резолв) = пропуск рефреша, отдаём кэш.
        servers_filter = sub_filter
        if servers_filter is not None and not servers_filter:
            log.warning(
                "Пропускаю рефреш %s: у тарифа plan_id=%s пустой резолв "
                "(нет привязанных серверов/пулов)",
                short_id, device["plan_id"],
            )
        else:
            # Обход-устройство (plain): origin-входы (from-cdn | #id) отдаём НЕ сырым
            # инбаундом (security=none — у клиента не поднимется), а per-exit ссылками
            # (свой домен origin + CDN-фронт, xhttp+TLS). Обычные серверы — как обычно,
            # но БЕЗ origin (иначе сырые from-cdn утекут). Fail-soft → обычный рендер.
            bypass_links: list[str] = []
            norm_filter = servers_filter
            if config.SUB_CDN_ENABLED and device["is_bypass"] and servers_filter is not None:
                try:
                    bypass_links, norm_filter = await _bypass_plain_links(
                        device, device_id, email, set(servers_filter), vless_id=vless_id)
                except Exception as e:
                    log.warning("bypass plain %s: %s — обычный рендер", short_id, e)
                    bypass_links, norm_filter = [], servers_filter
            do_fetch = (norm_filter is None) or bool(norm_filter)
            # Рефреш ссылок с нод — сетевой вызов к панелям; при сбое НЕ роняем /sub,
            # а оставляем последние ссылки из БД (key_string) ниже ("использую кэш").
            try:
                raw_links = await xray_api.get_client_links_from_all_servers(
                    vless_id, email, servers_filter=norm_filter,
                    err_ctx={**_sub_err_ctx, "fmt": "plain"},
                ) if do_fetch else []
            except Exception as e:
                log.warning("refresh ссылок %s fail: %s — использую кэш", short_id, e)
                raw_links = []
            all_links = list(raw_links) + bypass_links
            if all_links:
                links_text = "\n".join(all_links)
                async with app.state.db.acquire() as conn:
                    await conn.execute(
                        "UPDATE devices SET key_string = $1, links_updated_at = NOW() WHERE id = $2",
                        links_text, device_id,
                    )
                log.info("Ссылки обновлены для %s", short_id)
            else:
                log.warning("Не удалось обновить ссылки для %s, использую кэш", short_id)

    if not links_text:
        # Phase 3: пересборка пустая, но есть last-good (soft-флашнутая запись) — отдаём
        # его (serve-stale) вместо 404. У plain ещё и key_string выше как durable last-good.
        if _prev is not None:
            metrics.sub_cache_total.labels(result="stale_served").inc()
            metrics.sub_requests_total.labels(status="ok").inc()
            return await _serve_cached_entry(_prev, request, device_id)
        return Response(content="No links available", status_code=404)

    # ── 8.3.3 Pull-based Garbage Collection ──
    # В момент, когда VPN-приложение физически подтянуло свежую подписку —
    # оно применит новый список узлов и переключится на них. Значит СЕЙЧАС
    # можно снять клиента со старых серверов, где он больше не заявлен.
    # Rebalance ранее аккуратно НЕ звал remove_client_by_email для этих
    # серверов (см. device_service.rebalance_device: `to_defer_remove`).
    #
    # to_remove = synced - assigned:
    #   • synced   — где клиент фактически живёт (по прошлому pull'у)
    #   • assigned — где балансировщик его хочет видеть сейчас
    #   • разница — «старые» серверы, с которых пора уйти
    # На cache-hit ветке (return выше) GC не запускаем — synced уже был
    # обновлён на прошлом miss'е, повторный GC будет no-op.
    # sub_filter (set) = актуальный состав после возможного отсечения убранных
    # серверов; device[...] — «сырое» (до отсечения) значение из fetchrow. Берём
    # sub_filter, чтобы GC снял клиента и с только что отсечённого сервера.
    assigned_now = (sorted(sub_filter) if sub_filter is not None
                    else list(device["assigned_server_ids"] or []))
    synced_now = list(device["synced_server_ids"] or [])
    to_gc = sorted(set(synced_now) - set(assigned_now))
    if not warm and to_gc and device.get("term_sync")!="partial":   # фоновая пересборка не делает GC (снятие клиента с нод)
        async with app.state.db.acquire() as conn:
            await conn.execute(
                "UPDATE devices SET synced_server_ids = $1::int[] WHERE id = $2",
                assigned_now, device_id,
            )
        # fire-and-forget: клиент уже получит response независимо от GC.
        # Отдельный wrapper держит ссылку на task, иначе GC event loop'а
        # может её собрать до завершения.
        _fire_and_forget_gc(device_id, email, set(to_gc))
        log.info(
            "Pull-based GC для %s: synced %s → %s (снимаем с %s)",
            short_id, synced_now, assigned_now, to_gc,
        )

    encoded_links = base64.b64encode(links_text.encode("utf-8")).decode("utf-8")

    # Профиль маршрутизации строим ВСЕГДА (не завися от UA этого запроса) и
    # кладём в кэш — решение «слать ли routing-заголовок» принимается на отдаче
    # по UA клиента (_build_sub_response → client_supports_routing_header).
    # Так и INCY, и HAPP получают его независимо от того, чей запрос наполнил
    # кэш первым (раньше happ_routing строился только при UA=happ → INCY без
    # маршрутизации + отравление общего кэша: первый не-happ запрос кэшировал
    # None и HAPP тоже терял routing). Схема ссылки клиентом игнорируется.
    happ_routing = None
    try:
        with open(ROUTING_PATH, encoding="utf-8") as f:
            routing_json = json.load(f)
        # LastUpdated = mtime гео-баз на мастере: по нему клиент решает,
        # перекачивать ли geoip/geosite. Метка меняется РОВНО когда базы
        # реально обновились (скрипт не трогает файл с тем же хешем), поэтому
        # лишних закачек 12-16 МБ не будет. Профиль владельца со своим
        # LastUpdated не перетираем (см. routing_with_last_updated).
        if getattr(config, "SUB_GEO_LASTUPDATED_ENABLED", True):
            routing_json = xray_json.routing_with_last_updated(
                routing_json, _geo_last_updated())
        routing_b64 = base64.b64encode(json.dumps(routing_json).encode("utf-8")).decode("utf-8")
        happ_routing = f"happ://routing/onadd/{routing_b64}"
    except FileNotFoundError:
        # routing.json опционален (на свежей ноде его нет) — тихо без routing.
        pass
    except Exception as e:
        log.warning("Ошибка чтения routing.json: %s", e)

    # Способы входа юзера (has_tg/has_email) → «умные» кнопки карточки подписки
    # (SUB_LINK_SMART_ENABLED). Мемоизирующий хелпер (один SELECT на запрос) +
    # кладём в кэш-запись → на cache-hit в БД не ходим.
    _auth_tg, _auth_email = await _sub_auth_methods()

    # Срок/квота — из общего блока выше (бонус/месячный expiry + квота обхода).
    # Кэшируем рендер. Если включён happ_routing — сохраняем чтобы кэш-хит
    # тоже работал для happ-юзеров (отдаём routing только если UA подходит).
    # Кэшируем и debug (ведёт себя как обычный), кроме no_cache-debug (живой тест).
    if not (sub_is_debug and debug_no_cache):
        await sub_cache.set_cached_response(
            device_id, encoded_links, happ_routing, sub_expires_unix,
            total_bytes=sub_total_bytes, used_bytes=sub_used_bytes,
            announce=sub_announce,
            is_bypass=bool(device["is_bypass"]), user_id=user_id,
            has_tg=_auth_tg, has_email=_auth_email, access_revision=revision,
        )

    metrics.sub_requests_total.labels(status="ok").inc()
    return await _build_sub_response(
        content=encoded_links,
        expires_at_unix=sub_expires_unix,
        stopped=False,
        request=request,
        apply_fp=True,
        total_bytes=sub_total_bytes, used_bytes=sub_used_bytes,
        announce_override=sub_announce,
        happ_routing=happ_routing,
        has_tg=_auth_tg, has_email=_auth_email,
    )


# ─── /geo/{name} — раздача geoip.dat/geosite.dat со своего домена ─────────────
# Рвём «замкнутый круг»: клиент на чистой ОС не может скачать гео-файлы с
# github (блок), а без них ломается routing внутри VPN. Отдаём их со СВОЕГО
# домена (клиент его достаёт и так — за подпиской). Self-host + fallback:
# файлы кладёт scripts/update_geo_files.sh по таймеру; если файла ещё нет —
# sihaweb сам подтянет с зеркала (сервер до fastly/jsdelivr достаёт) и
# закеширует. Публичный роут (как /sub), без авторизации.
_GEO_ALLOWED = {"geoip.dat", "geosite.dat"}
_GEO_DIR = Path(config.GEO_FILES_DIR)
_GEO_FETCH_LOCK = asyncio.Lock()


def _geo_last_updated() -> int:
    """Unix-время последнего ОБНОВЛЕНИЯ гео-баз = max(mtime) файлов на диске.

    Едет клиенту как `LastUpdated` профиля маршрутизации. Скрипт обновления
    НЕ перезаписывает файл с тем же содержимым, поэтому mtime (и значит метка)
    меняется только при реальной смене баз. Файлов нет → 0 (поле не ставим)."""
    newest = 0
    for n in _GEO_ALLOWED:
        try:
            newest = max(newest, int((_GEO_DIR / n).stat().st_mtime))
        except OSError:
            continue
    return newest


async def _ensure_geo_file(name: str, path: Path) -> bool:
    """Скачивает geo-файл с GEO_MIRROR_BASE в GEO_FILES_DIR (атомарно, с
    проверкой TLS — это публичный CDN, не self-signed xray). Fail-soft:
    любая ошибка → False, роут отдаст редирект на зеркало."""
    url = f"{config.GEO_MIRROR_BASE.rstrip('/')}/{name}"
    try:
        async with _GEO_FETCH_LOCK:
            if path.exists():  # другой запрос успел скачать, пока мы ждали лок
                return True
            import httpx
            _GEO_DIR.mkdir(parents=True, exist_ok=True)
            # proxy=None → напрямую; иначе через наш заграничный узел (сервер в
            # РФ может не доставать github/зеркало сам).
            from core.http_client import RoutedClient
            async with RoutedClient("geo",
                timeout=30.0, follow_redirects=True,
            ) as cl:
                resp = await cl.get(url)
                resp.raise_for_status()
                data = resp.content
            if not data or len(data) < 1024:  # sanity: гео-базы — килобайты+
                log.warning("geo %s с зеркала подозрительно мал (%d b)", name, len(data or b""))
                return False
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_bytes(data)
            tmp.replace(path)
            # Хеш пишем сразу: это ETag ответа и файл <name>.sha256 для INCY.
            try:
                sha_p = path.with_name(path.name + ".sha256")
                sha_t = sha_p.with_suffix(sha_p.suffix + ".tmp")
                sha_t.write_text(hashlib.sha256(data).hexdigest() + "\n", encoding="utf-8")
                sha_t.replace(sha_p)
            except Exception as e:               # noqa: BLE001 — посчитаем позже
                log.debug("geo %s: .sha256 не записан: %s", name, e)
            log.info("geo %s скачан с зеркала (%d b)", name, len(data))
            return True
    except Exception as e:
        log.warning("geo %s: не удалось подтянуть с зеркала (%s): %s", name, url, e)
        return False


async def _geo_sha256(path: Path) -> str:
    """SHA-256 гео-файла в hex. Берём из соседнего `<file>.sha256` (его пишет
    scripts/update_geo_files.sh), а если его ещё нет — считаем ОДИН раз и
    сохраняем рядом. Хеш 16-мегабайтного файла — это ~50 мс чтения с диска,
    на каждый запрос такое считать нельзя (клиентов десятки тысяч).
    Fail-soft: любая ошибка → "" (вызывающий просто не отдаст ETag/304)."""
    sha_path = path.with_name(path.name + ".sha256")
    try:
        if sha_path.exists():
            v = sha_path.read_text(encoding="utf-8").split()[0].strip().lower()
            if len(v) == 64 and all(c in "0123456789abcdef" for c in v):
                return v
    except Exception as e:                       # noqa: BLE001 — пересчитаем
        log.debug("geo: %s нечитаем (%s), пересчитываю", sha_path.name, e)
    try:
        async with _GEO_FETCH_LOCK:              # не считаем параллельно N раз
            if sha_path.exists():                # другой запрос успел
                v = sha_path.read_text(encoding="utf-8").split()[0].strip().lower()
                if len(v) == 64:
                    return v
            h = await asyncio.to_thread(_sha256_of_file, path)
            tmp = sha_path.with_suffix(sha_path.suffix + ".tmp")
            tmp.write_text(h + "\n", encoding="utf-8")
            tmp.replace(sha_path)
            log.info("geo: посчитал %s = %s", sha_path.name, h)
            return h
    except Exception as e:                       # noqa: BLE001 — без ETag
        log.warning("geo: не посчитал sha256 для %s: %s", path.name, e)
        return ""


def _sha256_of_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# HEAD тоже: FastAPI (в отличие от голой Starlette) его сам не добавляет, и
# `curl -I` на гео-файл отвечал 405 — диагностика «кто раздаёт /geo, nginx
# или приложение» не работала (дек-2026). FileResponse на HEAD тело НЕ шлёт.
@app.api_route("/geo/{name}", methods=["GET", "HEAD"])
async def geo_file(name: str, request: Request):
    """Раздача geoip.dat/geosite.dat + их `<file>.sha256`.

    Экономия трафика с ДВУХ сторон:
      • `<file>.sha256` — INCY качает его первым (несколько байт) и при
        совпадении хеша полный файл НЕ тянет (docs/apps/incy/routing.md);
      • `ETag` + `If-None-Match` → **304 без тела**: клиент/CDN, уже имеющий
        этот файл, не качает 12-16 МБ, а мастер не читает их с диска.
    ETag = тот же sha256 (меняется ровно при смене содержимого; mtime после
    ежедневного прогона скрипта НЕ меняется, если базы те же)."""
    base = name[:-7] if name.endswith(".sha256") else name
    if base not in _GEO_ALLOWED:
        return Response(content="Not found", status_code=404)
    path = _GEO_DIR / base
    if not path.exists() and not await _ensure_geo_file(base, path):
        # Последний шанс: редирект на зеркало (вдруг клиент до него достаёт).
        # У .sha256 зеркала нет — отдаём 404, клиент откатится на LastUpdated.
        if name.endswith(".sha256"):
            return Response(content="Not found", status_code=404)
        return RedirectResponse(
            url=f"{config.GEO_MIRROR_BASE.rstrip('/')}/{name}", status_code=307,
        )

    digest = await _geo_sha256(path)
    if name.endswith(".sha256"):
        if not digest:
            return Response(content="Not found", status_code=404)
        # Короткий max-age: это сигнал «обновились ли базы», он должен доходить
        # быстро — сам файл крошечный (65 байт).
        return Response(
            content=digest + "\n", media_type="text/plain",
            headers={"Cache-Control": "public, max-age=300"},
        )

    etag = f'"{digest}"' if digest else ""
    if etag and request.headers.get("if-none-match", "").find(digest) >= 0:
        return Response(status_code=304, headers={
            "ETag": etag, "Cache-Control": "public, max-age=86400",
        })
    headers = {"Cache-Control": "public, max-age=86400"}
    if etag:
        headers["ETag"] = etag
    return FileResponse(str(path), media_type="application/octet-stream",
                        headers=headers)


# ─── API кабинета ───
# Sliding TTL для magic_token: каждый успешный resolve продлевает срок
# действия токена на MAGIC_TOKEN_TTL_DAYS. NULL expires_at трактуется как
# «legacy без срока, считаем валидным» — первое использование выставит real-TTL.
# Истёкшие токены отдают None → API/страница возвращает 404 «Ссылка устарела».
async def _resolve_user_id(conn, token: str) -> int | None:
    """Legacy resolver: ищет юзера по magic_token (старый flow с токеном в URL).
    Sprint 3.B.fix4: новый flow юзает cookie session, см. _user_id_from_request."""
    if not token:
        return None
    row = await conn.fetchrow(
        f"""UPDATE users
              SET magic_token_expires_at = NOW() + INTERVAL '{MAGIC_TOKEN_TTL_DAYS} days'
            WHERE magic_token = $1
              AND (magic_token_expires_at IS NULL OR magic_token_expires_at > NOW())
        RETURNING user_id""",
        token,
    )
    return row["user_id"] if row else None


async def _user_id_from_request(request: Request, fallback_token: str = "") -> int | None:
    """Sprint 3.B.fix8: единая точка определения user_id для /api/* endpoints.
    Приоритет: cookie session (v2) → fallback на magic_token из body (старые JS).
    Возвращает None если ни то ни другое не сработало."""
    uid = await auth.read_session(request)
    if uid:
        return uid
    if fallback_token:
        async with app.state.db.acquire() as conn:
            return await _resolve_user_id(conn, fallback_token)
    return None


# ─── Email-регистрация / логин (эпик F) ───
import re as _re
from datetime import timedelta as _td

_EMAIL_RE = _re.compile(r"^[\w\.\-\+]+@[\w\.\-]+\.\w+$")


def _email_ok(email: str) -> bool:
    return bool(email) and bool(_EMAIL_RE.match(email))


_RESURRECTION_WINDOW_SEC = 7 * 24 * 3600


def _in_resurrection_window(resurrected_at) -> bool:
    """REG-023: True если юзер был оживлён <7 дней назад и ему ещё можно
    сменить email/TG. После окна — изменения запрещены до следующего
    soft-delete."""
    if not resurrected_at:
        return False
    try:
        delta = utc_now() - resurrected_at
        return delta.total_seconds() < _RESURRECTION_WINDOW_SEC
    except Exception:
        return False


async def _set_session_cookie(response, user_id: int) -> None:
    """Sprint 3.B.fix3: create_session_cookie async — читает current epoch."""
    token = await auth.create_session_cookie(user_id)
    response.set_cookie(
        config.SESSION_COOKIE_NAME, token,
        httponly=True, samesite=_session_samesite(), path="/",
        max_age=config.SESSION_TTL_DAYS * 86400,
        secure=config.CABINET_BASE_URL.startswith("https"),
    )
    # Смена auth-состояния → сбрасываем анонимную куку поддержки (фикс утечки
    # окт-2026): иначе анонимный тред, созданный на этом браузере, прилип бы к
    # залогинившемуся (а после логаута «вернулся» бы следующему). Залогиненный
    # пользуется тредом по user_id, кука поддержки ему не нужна.
    _clear_support_cookie(response)


def _clear_session_cookie(response) -> None:
    """Удаляет сессионную куку с ТЕМИ ЖЕ SameSite/Secure, что при установке.
    Критично для Mini App (`/api/auth/tgwebapp`): он живёт в third-party
    контексте (iframe внутри Telegram Web), кука там `SameSite=None; Secure`.
    Плоский `delete_cookie(path=/)` без этих атрибутов браузер в third-party
    отвергает → старая кука выживает. Без очистки на неудачной initData-проверке
    чужая/старая сессия из общей куки браузера утекала через landing→/cabinet."""
    response.delete_cookie(
        config.SESSION_COOKIE_NAME, path="/",
        samesite=_session_samesite(),
        secure=config.CABINET_BASE_URL.startswith("https"),
    )


def _clear_support_cookie(response) -> None:
    """Удалить куку веб-сессии поддержки (`siha_sup`) при смене auth-состояния
    (логин/логаут). Фикс утечки окт-2026: анонимный тред поддержки на общем
    браузере не должен переноситься на залогинившегося или возвращаться после
    логаута. Атрибуты — как при установке (_support_set_cookie)."""
    response.delete_cookie(
        _SUPPORT_SESS_COOKIE, path="/",
        samesite=_session_samesite(),
        secure=config.CABINET_BASE_URL.startswith("https"),
    )


async def _rate_check_email_code(conn, user_row) -> tuple[bool, str]:
    """Проверка лимита запросов кода: EMAIL_CODE_RATE_LIMIT в час."""
    if not user_row:
        return True, ""
    requested_at = user_row.get("email_code_requested_at")
    count = user_row.get("email_code_requests_count") or 0
    if requested_at and (utc_now() - requested_at) < _td(hours=1):
        if count >= config.EMAIL_CODE_RATE_LIMIT:
            return False, ("Слишком много запросов кода за час. "
                            "Попробуйте позже.")
    return True, ""


@app.get("/api/auth/captcha")
async def api_auth_captcha():
    return {"status": "ok", **captcha.generate()}


@app.post("/api/auth/register")
async def api_auth_register(data: EmailRegister, request: Request):
    email = (data.email or "").strip().lower()
    password = data.password or ""
    # Sprint 2.A rate-limit: 3 регистрации / час / IP с adaptive reputation.
    # Защита от спама писем и DOS на почтовый API (Resend free tier = 100/день).
    ip = _real_ip(request)
    result = await ratelimit.check("register_ip", ip)
    if not result.allowed:
        await ratelimit.penalty("register_ip", ip, severity="block")
        metrics.rate_limited_total.labels(endpoint="register_ip").inc()
        return {"status": "error",
                "msg": f"Слишком много регистраций с этого IP. Попробуйте через {result.retry_after} сек."}
    if not _email_ok(email):
        return {"status": "error", "msg": "Невалидный email"}
    # REG-049 эшелонированный антифрод: проверяем домен по двум blacklist'ам
    # (наша таблица + pip-пакет disposable-email-domains). До captcha и до
    # генерации кода, чтобы не тратить email-квоты и slot rate-limit'a.
    from core import domain_blacklist  # локально — модуль тянет email_normalize
    from core import email_normalize

    domain = email_normalize.extract_domain(email)
    async with app.state.db.acquire() as conn:
        blocked, reason = await domain_blacklist.is_blocked_domain(conn, domain)
    if blocked:
        log.info("REG-049 block domain=%s reason=%s ip=%s", domain, reason, ip)
        metrics.rate_limited_total.labels(endpoint="register_domain").inc()
        return {"status": "error",
                "msg": "Пожалуйста, используйте основную почту. "
                       "Временные ящики запрещены."}
    if len(password) < 8:
        return {"status": "error", "msg": "Пароль должен быть не короче 8 символов"}
    if password != (data.password_confirm or ""):
        return {"status": "error", "msg": "Пароли не совпадают"}
    ok, msg = await captcha.verify_any(
        turnstile_token=data.turnstile_token,
        math_token=data.captcha_token,
        math_answer=data.captcha_answer,
        remote_ip=_real_ip(request),
    )
    if not ok:
        return {"status": "error", "msg": msg}
    if not mail.is_configured():
        return {"status": "error", "msg": "Email-регистрация ещё не подключена"}

    code = auth.generate_verification_code()
    expires_at = utc_now() + _td(minutes=15)
    password_hash = await auth.hash_password_async(password)
    # REG-049 нормализованный canonical_email для блока «один человек = один
    # аккаунт». gmail-dots/plus/aliases по email_rules.json.
    canonical_email = email_normalize.get_canonical_email(email)

    # REG-043 рефералка v2: резолвим ?ref=<user_short> → inviter_user_id.
    # Кэп REFERRAL_DAILY_CAP применяется так же как в TG-flow (bot.py).
    # Невалидный/несуществующий/self/cap'нутый ref → молча игнорируем.
    invited_by: int | None = None
    ref_short = (data.ref or "").strip().upper()
    if ref_short:
        async with app.state.db.acquire() as conn:
            inviter_uid = await conn.fetchval(
                "SELECT user_id FROM users WHERE user_short = $1 "
                "  AND is_deleted = FALSE",
                ref_short,
            )
            if inviter_uid:
                # Cap — КРОМЕ партнёров (referral_cap_applies): партнёрам молчаливый
                # дроп по cap терял рефералов/заработок.
                _is_partner = bool(await conn.fetchval(
                    "SELECT COALESCE(is_partner, FALSE) FROM users WHERE user_id = $1",
                    int(inviter_uid)))
                cap_hit = False
                if users_store.referral_cap_applies(_is_partner):
                    cap_hit = await conn.fetchval(
                        """SELECT COUNT(*) >= $1 FROM users
                           WHERE invited_by = $2
                             AND created_at > NOW() - INTERVAL '24 hours'""",
                        config.REFERRAL_DAILY_CAP, int(inviter_uid),
                    )
                if cap_hit:
                    log.warning("Referral cap hit (email-flow): inviter=%s",
                                inviter_uid)
                else:
                    invited_by = int(inviter_uid)

    try:
        async with app.state.db.acquire() as conn:
            existing = await users_store.get_user_by_email(conn, email)
            ok, msg = await _rate_check_email_code(conn, existing or {})
            if not ok:
                return {"status": "error", "msg": msg}
            # Реферал не должен указывать сам на себя (после reactivation
            # та же запись могла быть инвайтером кого-то ещё, не должна
            # стать своим собственным рефералом).
            if invited_by is not None and existing and \
               int(existing["user_id"]) == int(invited_by):
                invited_by = None
            if existing:
                if existing.get("is_deleted"):
                    # REG-012: soft-deleted юзер пытается зарегистрироваться заново.
                    # Оживляем запись (UPDATE is_deleted=FALSE) + новый пароль/код.
                    # REG-023/024: ставим resurrected_at=NOW() + resurrected_via='email'
                    # — это открывает 7-дневное окно для смены TG в ЛК (email уже
                    # доказан, его менять нельзя в этом окне).
                    user_id = existing["user_id"]
                    await conn.execute(
                        """UPDATE users SET
                              is_deleted = FALSE,
                              is_inactive = FALSE,
                              broadcast_failures = 0,
                              inactive_since = NULL,
                              resurrected_at = NOW(),
                              resurrected_via = 'email',
                              password_hash = $1,
                              email_verification_code = $2,
                              email_verification_expires_at = $3,
                              email_verify_attempts = 0,
                              email_code_requested_at = NOW(),
                              email_code_requests_count = 1
                           WHERE user_id = $4""",
                        password_hash, code, expires_at, user_id,
                    )
                    # REG-043 QA: лог «Аккаунт восстановлен» в transactions
                    # (action). Аналогично bot.py / REG-041.
                    await conn.execute(
                        """INSERT INTO transactions (user_id, type, title, description)
                           VALUES ($1, 'action', 'Аккаунт восстановлен',
                                   'Возврат через email-регистрацию')""",
                        user_id,
                    )
                    # Реф-атрибуция при reactivation (окт-2026): раньше REG-046 её
                    # пропускал (юзер вернулся по ref-ссылке → реф терялся). Теперь
                    # пишем invited_by, если он ещё NULL (без перезатирания; self/cap
                    # учтены при резолве выше). Уведомление — на шаге verify.
                    if invited_by is not None:
                        await conn.execute(
                            "UPDATE users SET invited_by = $1 "
                            "WHERE user_id = $2 AND invited_by IS NULL",
                            invited_by, user_id)
                elif existing.get("email_verified_at"):
                    return {"status": "error",
                            "msg": "Этот email уже зарегистрирован. Войдите по паролю."}
                else:
                    # Уже регистрировался, но не подтвердил — обновляем код/пароль
                    # и сбрасываем счётчик неудачных попыток (новый код — новый шанс).
                    user_id = existing["user_id"]
                    await conn.execute(
                        """UPDATE users SET
                              password_hash = $1,
                              email_verification_code = $2,
                              email_verification_expires_at = $3,
                              email_verify_attempts = 0,
                              email_code_requested_at = NOW(),
                              email_code_requests_count = CASE
                                  WHEN email_code_requested_at IS NULL
                                    OR (NOW() - email_code_requested_at) > INTERVAL '1 hour'
                                  THEN 1
                                  ELSE email_code_requests_count + 1
                              END
                           WHERE user_id = $4""",
                        password_hash, code, expires_at, user_id,
                    )
                    # Реф-атрибуция для неподтверждённой записи (окт-2026): раньше
                    # REG-046 пропускал (начал регистрацию без ref, пришёл по ссылке
                    # позже → терялся). Пишем invited_by, если ещё NULL. Notify — verify.
                    if invited_by is not None:
                        await conn.execute(
                            "UPDATE users SET invited_by = $1 "
                            "WHERE user_id = $2 AND invited_by IS NULL",
                            invited_by, user_id)
            else:
                # REG-049 эшелонированный антифрод: проверяем НЕ существует
                # ли активный юзер с тем же canonical_email (gmail-dots/plus,
                # ya.ru→yandex.ru, …). Защищает даже без UNIQUE constraint
                # в БД (constraint добавляется вручную после backfill).
                dup = await conn.fetchval(
                    """SELECT 1 FROM users
                       WHERE canonical_email = $1
                         AND is_deleted = FALSE
                       LIMIT 1""",
                    canonical_email,
                )
                if dup:
                    return {"status": "error",
                            "msg": "Пользователь с такой почтой уже существует"}
                # REG-029: user_id из SEQUENCE (nextval), user_short
                # детерминированно из user_id — без проверки коллизий.
                user_id = await users_store.allocate_user_id(conn)
                user_short = users_store.derive_user_short(user_id)
                try:
                    await conn.execute(
                        """INSERT INTO users
                              (user_id, email, password_hash, user_short,
                               email_verification_code, email_verification_expires_at,
                               email_code_requested_at, email_code_requests_count,
                               invited_by, canonical_email)
                           VALUES ($1, $2, $3, $4, $5, $6, NOW(), 1, $7, $8)""",
                        user_id, email, password_hash, user_short,
                        code, expires_at, invited_by, canonical_email,
                    )
                except Exception as e:
                    # REG-049: если UNIQUE-constraint уже добавлен и
                    # сработал — отдаём то же дружелюбное сообщение что
                    # и pre-check (могло прийти конкурентно с другим
                    # register для того же canonical_email).
                    if "users_canonical_email" in str(e).lower():
                        return {"status": "error",
                                "msg": "Пользователь с такой почтой уже существует"}
                    raise

        await mail.send_verification_code(email, code)
        return {"status": "ok",
                "msg": "Код подтверждения отправлен. Проверьте почту "
                       "(письмо может попасть в «Спам»)."}
    except mail.MailError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        log.exception("auth/register failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/auth/verify")
async def api_auth_verify(data: EmailVerify, request: Request, response: Response):
    email = (data.email or "").strip().lower()
    code = (data.code or "").strip()
    # Sprint 2.A rate-limit: 20 запросов / 15 мин / IP. Дополнительный отсекатель
    # брутфорса поверх 5-попыток-на-код в БД (Sprint 0.3). Защищает от попыток
    # через разные email'ы с одного IP.
    ip = _real_ip(request)
    result = await ratelimit.check("verify_ip", ip)
    if not result.allowed:
        await ratelimit.penalty("verify_ip", ip, severity="block")
        metrics.rate_limited_total.labels(endpoint="verify_ip").inc()
        return {"status": "error",
                "msg": f"Слишком много попыток. Попробуйте через {result.retry_after} сек."}
    try:
        async with app.state.db.acquire() as conn:
            user = await users_store.get_user_by_email(conn, email)
            if not user or not user.get("email_verification_code"):
                metrics.verify_attempts_total.labels(result="not_found").inc()
                return {"status": "error", "msg": "Запросите код заново — данные не найдены."}
            expires = user.get("email_verification_expires_at")
            if expires and utc_now() > expires:
                metrics.verify_attempts_total.labels(result="expired").inc()
                return {"status": "error", "msg": "Срок действия кода истёк. Запросите новый."}

            # Защита от брутфорса 6-значного кода (10⁶ комбинаций):
            # после VERIFY_MAX_ATTEMPTS неверных попыток код инвалидируется,
            # юзер обязан запросить новый. Счётчик сбрасывается при выдаче
            # свежего кода (api_auth_register) и при успешной верификации.
            attempts = int(user.get("email_verify_attempts") or 0)

            if code != user["email_verification_code"]:
                new_attempts = attempts + 1
                if new_attempts >= VERIFY_MAX_ATTEMPTS:
                    metrics.verify_attempts_total.labels(result="invalidated_bruteforce").inc()
                    await conn.execute(
                        """UPDATE users SET
                              email_verify_attempts = $1,
                              email_verification_code = NULL,
                              email_verification_expires_at = NULL
                           WHERE user_id = $2""",
                        new_attempts, user["user_id"],
                    )
                    log.warning(
                        "verify брутфорс: user_id=%s email=%s — код инвалидирован после %s попыток",
                        user["user_id"], email, new_attempts,
                    )
                    return {"status": "error",
                            "msg": "Превышено число неверных попыток. Запросите новый код."}
                metrics.verify_attempts_total.labels(result="wrong").inc()
                await conn.execute(
                    "UPDATE users SET email_verify_attempts = $1 WHERE user_id = $2",
                    new_attempts, user["user_id"],
                )
                remaining = VERIFY_MAX_ATTEMPTS - new_attempts
                return {"status": "error",
                        "msg": f"Неверный код. Осталось попыток: {remaining}"}

            # Код верный — фиксируем верификацию + сбрасываем счётчик попыток.
            # При выдаче нового magic_token (если ранее не было) — TTL 90 дней.
            metrics.verify_attempts_total.labels(result="ok").inc()
            metrics.users_registered_total.labels(source="email").inc()
            await conn.execute(
                f"""UPDATE users SET email_verified_at = NOW(),
                                     email_verification_code = NULL,
                                     email_verification_expires_at = NULL,
                                     email_verify_attempts = 0,
                                     magic_token = COALESCE(magic_token, $2),
                                     magic_token_expires_at = NOW() + INTERVAL '{MAGIC_TOKEN_TTL_DAYS} days'
                    WHERE user_id = $1""",
                user["user_id"], uuid.uuid4().hex,
            )
            # REG-024: запоминаем email в identity_history (для будущих
            # antifraud-проверок при выдаче бонусов).
            await users_store.remember_identity(
                conn, user["user_id"], "email", user.get("email") or "",
            )
            # Бонус за регистрацию через email — однократно, в balance_bonus.
            # Sprint 1.C: lock + повторная проверка под lock'ом — защита от race.
            # REG-042 antifraud для email-бонуса — ТОЛЬКО email-канал:
            #   1. email_bonus_given (флаг получения email-бонуса).
            #   2. identity_history по email юзера (вечный blocklist для email).
            # bonus_given и tg-identity не учитываем — апгрейд
            # email-юзера до email+TG/получение TG-бонуса не влияет на
            # email-бонус и наоборот.
            # sub_trial: баланс-бонусы заменены пробной подпиской → не начисляем.
            if config.BONUS_EMAIL_REGISTRATION > 0 and config.balance_bonus_enabled():
                async with conn.transaction():
                    await db.lock_user(conn, user["user_id"])
                    already_locked = bool(await conn.fetchval(
                        "SELECT email_bonus_given FROM users WHERE user_id = $1",
                        user["user_id"],
                    ))
                    if not already_locked:
                        already_locked = await users_store.identity_received_bonus(
                            conn, "email", user.get("email") or "",
                        )
                    if not already_locked:
                        await users_store.add_balance(
                            conn, user["user_id"], config.BONUS_EMAIL_REGISTRATION,
                            "Бонус за регистрацию",
                            f"Регистрация через email {user.get('email') or ''}",
                            is_bonus=True,
                        )
                        await conn.execute(
                            "UPDATE users SET email_bonus_given = TRUE WHERE user_id = $1",
                            user["user_id"],
                        )
                        # REG-042: помечаем ТОЛЬКО email-identity (не tg) —
                        # чтобы TG-бонус оставался доступным независимо.
                        await users_store.mark_identity_bonused(
                            conn, user["user_id"], "email",
                            user.get("email") or "",
                        )
                        metrics.bonuses_granted_total.labels(type="email_registration").inc()
            # REG-043 рефералка v2: уведомление инвайтеру (Сценарий 1) после
            # ПЕРВОЙ успешной верификации. Дедуплицируется через notification_log
            # (kind=ref_registered, ref_key=<referral_user_id>) — повторная
            # верификация (новый код, etc.) не отправит повторный пуш.
            invited_by = await conn.fetchval(
                "SELECT invited_by FROM users WHERE user_id = $1",
                user["user_id"],
            )
        await ratelimit.reward("verify_ip", ip)  # успешная верификация — сбрасываем щит + reputation
        if invited_by:
            try:
                from stores import notifications

                await notifications.notify_ref_registered(
                    int(invited_by), int(user["user_id"]),
                )
            except Exception as e:
                log.warning("notify_ref_registered fail (inviter=%s, ref=%s): %s",
                            invited_by, user["user_id"], e)
        await _set_session_cookie(response, user["user_id"])
        return {"status": "ok", "redirect": "/cabinet"}
    except Exception as e:
        log.exception("auth/verify failed")
        return {"status": "error", "msg": str(e)}


async def _issue_tg_link_token(user_id: int) -> tuple[str, str, str] | None:
    """Создаёт one-time tg_link_token (TTL 30 минут). Возвращает
    (tg_url, tg_app_url, attach_cmd) или None если у юзера уже есть tg_id.
    Используется обоими flow: GET-redirect (старая закладка) и POST-модалка
    (multi-account-safe — юзер сам копирует команду /attach в нужный TG)."""
    import secrets as _secrets
    token = _secrets.token_urlsafe(24)
    expires = utc_now() + _td(minutes=30)
    async with app.state.db.acquire() as conn:
        user = await conn.fetchrow(
            "SELECT tg_id FROM users WHERE user_id = $1", user_id,
        )
        if not user or user["tg_id"]:
            return None
        await conn.execute(
            """UPDATE users SET tg_link_token = $1,
                                tg_link_token_expires_at = $2
               WHERE user_id = $3""",
            token, expires, user_id,
        )
    tg_url = f"https://t.me/{config.BOT_USERNAME}?start=link_{token}"
    tg_app_url = f"tg://resolve?domain={config.BOT_USERNAME}&start=link_{token}"
    attach_cmd = f"/attach {token}"
    return tg_url, tg_app_url, attach_cmd


@app.get("/auth/tg-link")
async def auth_tg_link_redirect(request: Request):
    """Legacy: 302-редирект на t.me/<bot>?start=link_<TOKEN>. Сохраняется
    для совместимости со старыми закладками; новый UI ходит в POST
    /api/auth/tg_link и открывает модалку с тремя вариантами."""
    user_id = await auth.read_session(request)
    if not user_id:
        return HTMLResponse("<p>Сессия не найдена. Войдите в кабинет.</p>",
                            status_code=403)
    issued = await _issue_tg_link_token(user_id)
    if issued is None:
        return HTMLResponse("<p>К аккаунту уже привязан Telegram или пользователь не найден.</p>",
                            status_code=400)
    tg_url, _, _ = issued
    return RedirectResponse(url=tg_url, status_code=302)


@app.post("/api/auth/tg_link")
async def api_auth_tg_link(request: Request):
    """Возвращает JSON для модалки привязки TG: три варианта (приложение,
    браузер, команда /attach). Multi-account fix — если у юзера несколько
    TG-аккаунтов на одном устройстве, командой /attach <TOKEN> он может
    привязать ЛК к любому из них вручную."""
    user_id = await auth.read_session(request)
    if not user_id:
        return {"status": "error", "msg": "Сессия не найдена. Войдите в кабинет."}
    issued = await _issue_tg_link_token(user_id)
    if issued is None:
        return {"status": "error",
                "msg": "К аккаунту уже привязан Telegram или пользователь не найден."}
    tg_url, tg_app_url, attach_cmd = issued
    return {
        "status": "ok",
        "tg_url": tg_url,
        "tg_app_url": tg_app_url,
        "attach_cmd": attach_cmd,
        "expires_in_min": 30,
    }


@app.post("/api/auth/login")
async def api_auth_login(data: EmailLogin, request: Request, response: Response):
    # Поле email на самом деле принимает email ИЛИ login (для админ-созданных
    # ЭК без email). Если строка содержит '@' — это email (case-insensitive,
    # ищем по users.email); иначе — это login (case-sensitive, users.login).
    identifier_raw = (data.email or "").strip()
    is_login = bool(identifier_raw) and "@" not in identifier_raw
    email = identifier_raw if not is_login else ""
    email_lower = email.lower()
    rl_key = identifier_raw.lower() if is_login else email_lower
    # Sprint 2.A rate-limit: 10/час/IP + 5/час/email с adaptive reputation.
    # Защита от brute-force пароля (bcrypt медленный, но при автоматизации опасно).
    ip = _real_ip(request)
    rl_ip = await ratelimit.check("login_ip", ip)
    if not rl_ip.allowed:
        await ratelimit.penalty("login_ip", ip, severity="block")
        metrics.rate_limited_total.labels(endpoint="login_ip").inc()
        metrics.login_attempts_total.labels(source="email", result="rate_limited").inc()
        return {"status": "error",
                "msg": f"Слишком много попыток с этого IP. Попробуйте через {rl_ip.retry_after} сек."}
    if rl_key:
        rl_email = await ratelimit.check("login_email", rl_key)
        if not rl_email.allowed:
            await ratelimit.penalty("login_email", rl_key, severity="block")
            metrics.rate_limited_total.labels(endpoint="login_email").inc()
            metrics.login_attempts_total.labels(source="email", result="rate_limited").inc()
            return {"status": "error",
                    "msg": f"Слишком много попыток. "
                           f"Попробуйте через {rl_email.retry_after} сек."}
    ok, msg = await captcha.verify_any(
        turnstile_token=data.turnstile_token,
        math_token=data.captcha_token,
        math_answer=data.captcha_answer,
        remote_ip=_real_ip(request),
    )
    if not ok:
        return {"status": "error", "msg": msg}
    try:
        async with app.state.db.acquire() as conn:
            if is_login:
                user = await users_store.get_user_by_login(conn, identifier_raw)
            else:
                user = await users_store.get_user_by_email(conn, email_lower)
        if not user or not user.get("password_hash"):
            await ratelimit.penalty("login_email", rl_key, severity="auth_fail")
            await ratelimit.penalty("login_ip", ip, severity="auth_fail")
            metrics.login_attempts_total.labels(source="email", result="wrong_password").inc()
            return {"status": "error", "msg": "Неверный логин или пароль"}
        # REG-012: soft-deleted юзер не может войти, пока не пройдёт повторную
        # регистрацию (там UPDATE is_deleted=FALSE). Намеренно отдаём то же
        # сообщение что и при неверном пароле — не раскрываем что аккаунт был.
        if user.get("is_deleted"):
            await ratelimit.penalty("login_email", rl_key, severity="auth_fail")
            await ratelimit.penalty("login_ip", ip, severity="auth_fail")
            metrics.login_attempts_total.labels(source="email", result="deleted").inc()
            return {"status": "error", "msg": "Неверный логин или пароль"}
        # Login-ЭК (созданные админом) не требуют email_verified_at — у них
        # верификации нет. Email-ЭК — требуют (защита от полу-регистраций).
        if not is_login and not user.get("email_verified_at"):
            metrics.login_attempts_total.labels(source="email", result="not_verified").inc()
            return {"status": "error",
                    "msg": "Email не подтверждён. Запросите код повторно."}
        if not await auth.verify_password_async(
                data.password or "", user["password_hash"]):
            await ratelimit.penalty("login_email", rl_key, severity="auth_fail")
            await ratelimit.penalty("login_ip", ip, severity="auth_fail")
            metrics.login_attempts_total.labels(source="email", result="wrong_password").inc()
            return {"status": "error", "msg": "Неверный логин или пароль"}
        # Успешный логин — оба bucket'а очищены, +reputation
        metrics.login_attempts_total.labels(source="email", result="ok").inc()
        await ratelimit.reward("login_ip", ip)
        await ratelimit.reward("login_email", rl_key)
        await _set_session_cookie(response, user["user_id"])
        return {"status": "ok", "redirect": "/cabinet"}
    except Exception as e:
        log.exception("auth/login failed")
        return {"status": "error", "msg": str(e)}


_google_jwk_client = None
_GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
_GOOGLE_ISSUERS = {"https://accounts.google.com", "accounts.google.com"}


def _get_google_jwk_client():
    """Ленивый PyJWKClient для сертификатов Google (кэширует ключи; refetch
    редко). Отдельный модуль google-auth не нужен — верифицируем сами."""
    global _google_jwk_client
    if _google_jwk_client is None:
        from jwt import PyJWKClient
        _google_jwk_client = PyJWKClient(_GOOGLE_JWKS_URL)
    return _google_jwk_client


@app.get("/api/auth/browser_entry")
async def api_auth_browser_entry(request: Request, then: str = ""):
    """Разовая АВТОРИЗОВАННАЯ ссылка на ЛК для открытия в СИСТЕМНОМ браузере из
    Telegram Mini App. Внутри webview мини-аппа Google блокирует OAuth
    (disallowed_useragent → белый экран), поэтому «Привязать Google» в мини-аппе
    уводит в браузер: `then=linkgoogle` → в браузере ЛК сам откроет привязку
    Google (One-Tap). Авторизация — ТЕКУЩАЯ сессия (кука): отдаём вход только
    залогиненному и только в его же кабинет (как кнопка «Личный кабинет» из бота,
    тот же entry_token-механизм). Ничего нового не раскрывает — у юзера уже есть
    рабочая сессия-кука."""
    user_id = await auth.read_session(request)
    if not user_id:
        return JSONResponse({"status": "error", "msg": "Не авторизовано"},
                            status_code=401)
    token = await entry_tokens.mint_or_reuse(
        redis_store, int(user_id), config.ENTRY_TOKEN_TTL_DAYS)
    url = entry_tokens.build_entry_url(config.CABINET_BASE_URL, token, then)
    return JSONResponse({"status": "ok", "url": url})


@app.post("/api/auth/link_google")
async def api_auth_link_google(data: GoogleAuth, request: Request):
    """Привязать Google-вход к ТЕКУЩЕМУ (авторизованному) аккаунту — безопасный
    путь (владелец доказан сессией, не ссылкой): для TG-only/non-gmail аккаунтов
    добавить Google как резервный способ входа. Защита: google_id не должен
    принадлежать ДРУГОМУ аккаунту (иначе двусмысленность входа). CSRF — штатный
    (csrf_middleware, авторизованный /api/). НЕ авто-привязка при анонимном входе."""
    user_id = await auth.read_session(request)
    if not user_id:
        return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
    if not config.GOOGLE_CLIENT_ID:
        return {"status": "error", "msg": "Вход через Google не настроен."}
    cred = (data.credential or "").strip()
    if not cred:
        return {"status": "error", "msg": "Нет токена Google."}
    try:
        import jwt as _jwt
        signing_key = _get_google_jwk_client().get_signing_key_from_jwt(cred)
        claims = _jwt.decode(
            cred, signing_key.key, algorithms=["RS256"],
            audience=config.GOOGLE_CLIENT_ID,
            options={"require": ["exp", "iat", "aud", "iss", "sub"]},
        )
    except Exception as e:
        log.warning("link_google verify failed uid=%s: %s", user_id, e)
        return {"status": "error", "msg": "Не удалось проверить Google-аккаунт."}
    if claims.get("iss") not in _GOOGLE_ISSUERS:
        return {"status": "error", "msg": "Недоверенный источник токена."}
    if not claims.get("email_verified"):
        return {"status": "error", "msg": "У Google-аккаунта не подтверждён email."}
    google_id = str(claims.get("sub") or "")
    if not google_id:
        return {"status": "error", "msg": "Нет идентификатора Google."}
    # Почта Google — DISPLAY-ONLY (`google_email`, не login-email): показать в ЛК
    # «какой Google привязан» + Google считается запасным входом. email_verified
    # уже проверен выше.
    g_email = (claims.get("email") or "").strip().lower()
    async with app.state.db.acquire() as conn:
        taken = await conn.fetchval(
            "SELECT user_id FROM users WHERE google_id = $1 "
            "AND COALESCE(is_deleted, FALSE) = FALSE",
            google_id,
        )
        if taken and int(taken) != int(user_id):
            return {"status": "error",
                    "msg": "Этот Google уже привязан к другому аккаунту."}
        try:
            await conn.execute(
                "UPDATE users SET google_id = $1, "
                "google_email = COALESCE(NULLIF($2, ''), google_email) "
                "WHERE user_id = $3",
                google_id, g_email, int(user_id),
            )
        except asyncpg.UndefinedColumnError:
            # google_email ещё не смигрирован (sihamigrate не прогнан) — не роняем
            # привязку, пишем только google_id (почта подтянется после миграции
            # на следующей привязке).
            await conn.execute(
                "UPDATE users SET google_id = $1 WHERE user_id = $2",
                google_id, int(user_id),
            )
        # Привязка Google меняет «способы входа» → умные кнопки карточки подписки
        # (has_web_login теперь True). Мягко помечаем sub-кэш устройств юзера stale,
        # чтобы на следующем /sub кнопка перестроилась (site вместо bot) без ожидания
        # TTL. serve-stale — не ломает выдачу; best-effort.
        try:
            _devs = await conn.fetch(
                "SELECT id FROM devices WHERE user_id = $1", int(user_id))
            for _d in _devs:
                await sub_cache.mark_stale_response(_d["id"])
        except Exception:                        # noqa: BLE001 — косметика кнопок
            pass
    log.info("link_google: uid=%s привязал google_id (email=%s)",
             user_id, "yes" if g_email else "no")
    return {"status": "ok"}


@app.post("/api/auth/google")
async def api_auth_google(data: GoogleAuth, request: Request, response: Response):
    """Вход/регистрация через Google Identity Services. Клиент присылает
    id_token (JWT), сервер проверяет подпись по публичным сертификатам Google,
    aud=GOOGLE_CLIENT_ID, iss=accounts.google.com, email_verified. Дальше
    find-or-create юзера и ставит сессию."""
    if not config.GOOGLE_CLIENT_ID:
        return {"status": "error", "msg": "Вход через Google не настроен."}
    cred = (data.credential or "").strip()
    if not cred:
        return {"status": "error", "msg": "Нет токена Google."}
    ip = _real_ip(request)
    rl = await ratelimit.check("login_ip", ip)
    if not rl.allowed:
        return {"status": "error",
                "msg": f"Слишком много попыток. Попробуйте через {rl.retry_after} сек."}
    try:
        import jwt as _jwt
        signing_key = _get_google_jwk_client().get_signing_key_from_jwt(cred)
        claims = _jwt.decode(
            cred, signing_key.key, algorithms=["RS256"],
            audience=config.GOOGLE_CLIENT_ID,
            options={"require": ["exp", "iat", "aud", "iss", "sub"]},
        )
    except Exception as e:
        log.warning("google id_token verify failed: %s", e)
        await ratelimit.penalty("login_ip", ip, severity="auth_fail")
        return {"status": "error", "msg": "Не удалось проверить Google-аккаунт."}
    if claims.get("iss") not in _GOOGLE_ISSUERS:
        return {"status": "error", "msg": "Недоверенный источник токена."}
    email = (claims.get("email") or "").strip().lower()
    if not email or not claims.get("email_verified"):
        return {"status": "error",
                "msg": "У Google-аккаунта не подтверждён email."}
    google_id = str(claims.get("sub") or "")
    full_name = claims.get("name") or ""
    try:
        async with app.state.db.acquire() as conn:
            uid, is_new = await users_store.create_or_get_google_user(
                conn, google_id, email, full_name)
            # Реф-атрибуция (раньше Google-регистрация реферера НЕ писала вовсе —
            # потеря для обычных и партнёров). Пишем invited_by, если он ещё NULL
            # (attribute_referral: cap кроме партнёров, self-guard, без перезатирания).
            _ref_short = (data.ref or "").strip().upper()
            _new_ref_uid = None
            _ref_inviter = None
            if _ref_short:
                _ref_inviter = await conn.fetchval(
                    "SELECT user_id FROM users WHERE user_short = $1 "
                    "AND is_deleted = FALSE", _ref_short)
                if _ref_inviter:
                    _new_ref_uid = await users_store.attribute_referral(
                        conn, uid, _ref_inviter)
            # Бонус за регистрацию — только новым, с тем же антифродом, что у
            # email-флоу (email_bonus_given + identity_history по email). Google
            # уже подтвердил email, поэтому используем email-канал бонуса.
            if (is_new and config.BONUS_EMAIL_REGISTRATION > 0 and email
                    and config.balance_bonus_enabled()):
                async with conn.transaction():
                    await db.lock_user(conn, uid)
                    already = bool(await conn.fetchval(
                        "SELECT email_bonus_given FROM users WHERE user_id = $1", uid))
                    if not already:
                        already = await users_store.identity_received_bonus(
                            conn, "email", email)
                    if not already:
                        await users_store.add_balance(
                            conn, uid, config.BONUS_EMAIL_REGISTRATION,
                            "Бонус за регистрацию",
                            f"Регистрация через Google {email}", is_bonus=True)
                        await conn.execute(
                            "UPDATE users SET email_bonus_given = TRUE WHERE user_id = $1",
                            uid)
                        await users_store.mark_identity_bonused(
                            conn, uid, "email", email)
                        metrics.bonuses_granted_total.labels(
                            type="google_registration").inc()
    except Exception as e:
        log.exception("google find-or-create failed")
        return {"status": "error", "msg": str(e)}
    await _set_session_cookie(response, uid)
    # Реф-уведомление инвайтеру (вне DB-контекста — сетевой запрос).
    if _new_ref_uid is not None and _ref_inviter is not None:
        try:
            from stores import notifications
            await notifications.notify_ref_registered(
                int(_ref_inviter), int(_new_ref_uid))
        except Exception as e:
            log.warning("notify_ref_registered (google) fail: %s", e)
    metrics.users_registered_total.labels(
        source="google").inc() if is_new else metrics.login_attempts_total.labels(
        source="google", result="ok").inc()
    await ratelimit.reward("login_ip", ip)
    return {"status": "ok", "redirect": "/cabinet"}


@app.post("/api/auth/change_password")
async def api_auth_change_password(data: PasswordChange, request: Request):
    """REG-013 smart password change. Если у юзера password_hash IS NULL
    (после soft-delete + reactivation, или чистый TG-аккаунт) — current_password
    не требуется (юзер устанавливает первый пароль). Иначе требуется и
    проверяется. Защита от rate-limit и логирование — параллельно login.
    """
    user_id = await auth.read_session(request)
    if not user_id:
        return {"status": "error", "msg": "Сессия не найдена. Войдите в кабинет."}

    new_pwd = (data.new_password or "").strip()
    new_pwd_confirm = (data.new_password_confirm or "").strip()
    current_pwd = (data.current_password or "").strip()

    if len(new_pwd) < 8:
        return {"status": "error", "msg": "Новый пароль должен быть не короче 8 символов."}
    if new_pwd != new_pwd_confirm:
        return {"status": "error", "msg": "Новый пароль и подтверждение не совпадают."}

    ip = _real_ip(request)
    # Тот же rate-limit bucket что у login — защита от brute-force current_password.
    rl_ip = await ratelimit.check("login_ip", ip)
    if not rl_ip.allowed:
        await ratelimit.penalty("login_ip", ip, severity="block")
        metrics.rate_limited_total.labels(endpoint="login_ip").inc()
        return {"status": "error",
                "msg": f"Слишком много попыток с этого IP. "
                       f"Попробуйте через {rl_ip.retry_after} сек."}

    try:
        # Читаем текущий хеш КОРОТКИМ запросом и сразу отдаём коннект в пул.
        # bcrypt ниже занимает ~250 мс на операцию (здесь их до двух), и
        # держать на это время соединение PgBouncer нельзя: после выноса
        # bcrypt в threadpool event loop свободен, поэтому параллельные смены
        # пароля перестали сериализоваться — и десяток таких запросов выбрал бы
        # весь DB_POOL_MAX, заблокировав /sub и остальной трафик воркера.
        # (Тот же антипаттерн, что зафиксирован в аудите как P3.)
        async with app.state.db.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT password_hash FROM users
                   WHERE user_id = $1 AND COALESCE(is_deleted, FALSE) = FALSE""",
                int(user_id),
            )
        if not row:
            return {"status": "error", "msg": "Аккаунт не найден."}
        existing_hash = row["password_hash"]
        if existing_hash:
            # Пароль уже установлен — требуем подтверждение текущего.
            if not current_pwd:
                return {"status": "error", "msg": "Введите текущий пароль."}
            if not await auth.verify_password_async(current_pwd, existing_hash):
                await ratelimit.penalty("login_ip", ip, severity="auth_fail")
                return {"status": "error", "msg": "Текущий пароль неверный."}
        # password_hash IS NULL → первая установка, current_pwd игнорируется.
        new_hash = await auth.hash_password_async(new_pwd)
        # Второй короткий коннект — только на запись. Атомарности между чтением
        # и записью не было и раньше (общий acquire без транзакции), а смена
        # своего же пароля конкурентно сама с собой не является проблемой.
        async with app.state.db.acquire() as conn:
            await conn.execute(
                "UPDATE users SET password_hash = $1 WHERE user_id = $2",
                new_hash, int(user_id),
            )
        await ratelimit.reward("login_ip", ip)
        msg_text = ("Пароль установлен." if not existing_hash
                    else "Пароль изменён.")
        return {"status": "ok", "msg": msg_text}
    except Exception as e:
        log.exception("auth/change_password failed")
        return {"status": "error", "msg": str(e)}


_LINK_EMAIL_TTL = 15 * 60  # секунд
_LINK_EMAIL_MAX_ATTEMPTS = 5


def _link_email_key(user_id: int) -> str:
    return f"link-email-pending:{int(user_id)}"


@app.post("/api/auth/link_email_request")
async def api_auth_link_email_request(data: LinkEmailRequest, request: Request):
    """REG-019 шаг 1: TG-only юзер из ЛК запрашивает привязку email.
    Pending state хранится в Redis на 15 минут (email/password_hash/code).
    UNIQUE-конфликт на email проверяется до отправки кода — если email занят
    активным аккаунтом, отказ. Если только у soft-deleted — антифрод сработает
    в confirm: bonus-флаги перейдут на текущего юзера."""
    user_id = await auth.read_session(request)
    if not user_id:
        return {"status": "error", "msg": "Сессия не найдена. Войдите в кабинет."}
    email = (data.email or "").strip().lower()
    password = (data.password or "").strip()
    if not _email_ok(email):
        return {"status": "error", "msg": "Невалидный email"}
    if len(password) < 8:
        return {"status": "error", "msg": "Пароль должен быть не короче 8 символов"}
    if password != (data.password_confirm or ""):
        return {"status": "error", "msg": "Пароли не совпадают"}
    if not mail.is_configured():
        return {"status": "error", "msg": "Email-привязка пока недоступна (SMTP не настроен)."}

    ip = _real_ip(request)
    rl = await ratelimit.check("register_ip", ip)
    if not rl.allowed:
        await ratelimit.penalty("register_ip", ip, severity="block")
        metrics.rate_limited_total.labels(endpoint="register_ip").inc()
        return {"status": "error",
                "msg": f"Слишком много запросов с этого IP. Попробуйте через {rl.retry_after} сек."}

    try:
        async with app.state.db.acquire() as conn:
            self_row = await conn.fetchrow(
                """SELECT email, resurrected_at FROM users WHERE user_id = $1
                   AND COALESCE(is_deleted, FALSE) = FALSE""",
                int(user_id),
            )
            if not self_row:
                return {"status": "error", "msg": "Аккаунт не найден."}
            if self_row["email"]:
                # REG-023: смена email допустима только в 7-дневном окне
                # после reactivation. Иначе пользователь должен пользоваться
                # тем email что есть, или попросить админа.
                if not _in_resurrection_window(self_row["resurrected_at"]):
                    return {"status": "error",
                            "msg": "К вашему аккаунту уже привязан email."}
            existing = await users_store.get_user_by_email(conn, email)
            if existing and not existing.get("is_deleted") \
                    and existing["user_id"] != int(user_id):
                return {"status": "error",
                        "msg": "Этот email уже привязан к другому аккаунту."}

        code = auth.generate_verification_code()
        password_hash = await auth.hash_password_async(password)
        pending = json.dumps({
            "email": email,
            "code": code,
            "password_hash": password_hash,
            "attempts": 0,
        })
        await redis_store.setex(_link_email_key(int(user_id)), pending, _LINK_EMAIL_TTL)
        await mail.send_verification_code(email, code)
        return {"status": "ok",
                "msg": f"Код отправлен на {email}. Введите его ниже."}
    except mail.MailError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        log.exception("auth/link_email_request failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/auth/link_email_confirm")
async def api_auth_link_email_confirm(data: LinkEmailConfirm, request: Request):
    """REG-019 шаг 2: ввод кода → выставляем email + перенос bonus-флагов
    от soft-deleted-призрака с тем же email (антифрод)."""
    user_id = await auth.read_session(request)
    if not user_id:
        return {"status": "error", "msg": "Сессия не найдена."}
    email_in = (data.email or "").strip().lower()
    code_in = (data.code or "").strip()
    ip = _real_ip(request)
    rl = await ratelimit.check("verify_ip", ip)
    if not rl.allowed:
        await ratelimit.penalty("verify_ip", ip, severity="block")
        metrics.rate_limited_total.labels(endpoint="verify_ip").inc()
        return {"status": "error",
                "msg": f"Слишком много попыток. Попробуйте через {rl.retry_after} сек."}

    key = _link_email_key(int(user_id))
    raw = await redis_store.get(key)
    if not raw:
        return {"status": "error", "msg": "Сначала запросите код."}
    try:
        pending = json.loads(raw)
    except Exception:
        await redis_store.delete(key)
        return {"status": "error", "msg": "Сначала запросите код."}

    if pending.get("email") != email_in:
        return {"status": "error", "msg": "Сначала запросите код для этого email."}
    if int(pending.get("attempts", 0)) >= _LINK_EMAIL_MAX_ATTEMPTS:
        await redis_store.delete(key)
        return {"status": "error", "msg": "Превышен лимит попыток. Запросите код заново."}
    if code_in != pending.get("code"):
        pending["attempts"] = int(pending.get("attempts", 0)) + 1
        await redis_store.setex(key, json.dumps(pending), _LINK_EMAIL_TTL)
        return {"status": "error", "msg": "Неверный код."}

    try:
        async with app.state.db.acquire() as conn:
            async with conn.transaction():
                me = await conn.fetchrow(
                    """SELECT email, bonus_given, email_bonus_given,
                              phone_bonus_given, resurrected_at
                       FROM users WHERE user_id = $1
                         AND COALESCE(is_deleted, FALSE) = FALSE
                       FOR UPDATE""",
                    int(user_id),
                )
                if not me:
                    return {"status": "error", "msg": "Аккаунт не найден."}
                if me["email"] and not _in_resurrection_window(me["resurrected_at"]):
                    return {"status": "error",
                            "msg": "К вашему аккаунту уже привязан email."}
                if me["email"]:
                    # REG-028: ДО обнуления email — архивируем outgoing
                    # email в identity_history с received_bonus =
                    # bonus_given OR email_bonus_given. Идемпотентно.
                    # Гарантия что «выброшенный» email навсегда в blocklist
                    # — даже если backfill миграции его пропустил.
                    old_email = me["email"]
                    old_received = bool(me["bonus_given"]) or bool(me["email_bonus_given"])
                    await users_store.remember_identity(
                        conn, int(user_id), "email", old_email,
                        received_bonus=old_received,
                    )
                    # REG-023 change-email path: освобождаем старый email
                    # на этой же записи, чтобы UPDATE ниже не упал на UNIQUE.
                    await conn.execute(
                        "UPDATE users SET email = NULL WHERE user_id = $1",
                        int(user_id),
                    )
                    # REG-041: фиксируем смену email в transactions для ЛК.
                    await conn.execute(
                        """INSERT INTO transactions (user_id, type, title, description)
                           VALUES ($1, 'action', $2, $3)""",
                        int(user_id),
                        "Email сменён",
                        f"Email обновлён: {old_email} → {email_in}.",
                    )
                # Антифрод: ищем soft-deleted призрака с этим email.
                ghost = await conn.fetchrow(
                    """SELECT user_id, bonus_given, email_bonus_given,
                              phone_bonus_given
                       FROM users
                       WHERE LOWER(email) = LOWER($1)
                         AND COALESCE(is_deleted, FALSE) = TRUE
                         AND user_id <> $2
                       FOR UPDATE""",
                    email_in, int(user_id),
                )
                merged_bonus = bool(me["bonus_given"])
                merged_email_bonus = bool(me["email_bonus_given"])
                merged_phone_bonus = bool(me["phone_bonus_given"])
                if ghost:
                    merged_bonus = merged_bonus or bool(ghost["bonus_given"])
                    merged_email_bonus = (merged_email_bonus
                                          or bool(ghost["email_bonus_given"]))
                    merged_phone_bonus = (merged_phone_bonus
                                          or bool(ghost["phone_bonus_given"]))
                    # Удаляем призрака — CASCADE подчистит остатки.
                    await conn.execute(
                        "DELETE FROM users WHERE user_id = $1",
                        int(ghost["user_id"]),
                    )
                # REG-024 antifraud: если этот email когда-либо получал
                # welcome-бонус (даже на удалённом user_id) — пометить нашего.
                if not merged_bonus or not merged_email_bonus:
                    if await users_store.identity_received_bonus(
                            conn, "email", email_in):
                        merged_bonus = True
                        merged_email_bonus = True
                # REG-023/024: если это change-email (у юзера уже был email),
                # обнуляем resurrected_at — one-shot, кнопка смены исчезает
                # сразу после успешной операции.
                await conn.execute(
                    """UPDATE users SET
                          email = $1,
                          email_verified_at = NOW(),
                          password_hash = $2,
                          bonus_given = $3,
                          email_bonus_given = $4,
                          phone_bonus_given = $5,
                          resurrected_at = NULL,
                          resurrected_via = NULL
                       WHERE user_id = $6""",
                    email_in, pending["password_hash"],
                    merged_bonus, merged_email_bonus, merged_phone_bonus,
                    int(user_id),
                )
                # REG-024: запоминаем новый email в identity_history.
                await users_store.remember_identity(
                    conn, int(user_id), "email", email_in,
                    received_bonus=merged_email_bonus,
                )
                # REG-041: log в transactions (видно в ЛК → «История»).
                await conn.execute(
                    """INSERT INTO transactions (user_id, type, title, description)
                       VALUES ($1, 'action', $2, $3)""",
                    int(user_id),
                    "Email привязан",
                    f"К аккаунту привязан email {email_in}.",
                )
        await redis_store.delete(key)
        return {"status": "ok", "msg": "Email привязан."}
    except Exception as e:
        log.exception("auth/link_email_confirm failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/auth/unlink_tg")
async def api_auth_unlink_tg(request: Request):
    """REG-023: отвязать TG от текущего аккаунта. Доступно ТОЛЬКО в
    7-дневном окне после reactivation (юзер потерял доступ к старому TG
    и хочет привязать новый — стандартным /attach потоком после отвязки).

    После unlink: tg_id = NULL у session_uid. Юзер открывает /api/auth/tg_link
    (модалка «Привязать Telegram») → получает токен → /attach в новом TG."""
    user_id = await auth.read_session(request)
    if not user_id:
        return {"status": "error", "msg": "Сессия не найдена."}
    try:
        async with app.state.db.acquire() as conn:
            async with conn.transaction():
                me = await conn.fetchrow(
                    """SELECT tg_id, bonus_given, resurrected_at
                         FROM users WHERE user_id = $1
                         AND COALESCE(is_deleted, FALSE) = FALSE
                         FOR UPDATE""",
                    int(user_id),
                )
                if not me:
                    return {"status": "error", "msg": "Аккаунт не найден."}
                if not me["tg_id"]:
                    return {"status": "error",
                            "msg": "К вашему аккаунту не привязан Telegram."}
                if not _in_resurrection_window(me["resurrected_at"]):
                    return {"status": "error",
                            "msg": "Смена Telegram недоступна — окно безопасности закрыто."}
                # REG-028: ДО обнуления tg_id — архивируем outgoing tg_id
                # в identity_history с received_bonus = users.bonus_given.
                # Идемпотентно: если запись уже была (через ensure_user или
                # backfill), UPSERT обновит received_bonus = OR. Если не
                # было (старый юзер до внедрения identity_history, или
                # backfill пропустил) — INSERT новую. Это гарантия что
                # «выброшенный» tg_id навсегда в blocklist, новый юзер
                # с этим tg_id бонус не получит.
                await users_store.remember_identity(
                    conn, int(user_id), "tg", int(me["tg_id"]),
                    received_bonus=bool(me["bonus_given"]),
                )
                # REG-023/024: one-shot — после unlink_tg обнуляем resurrected_at,
                # чтобы кнопка «Сменить Telegram» больше не висела. Следующий
                # /attach сработает по обычному flow (через attach_tg_via_token).
                old_tg = me["tg_id"]
                await conn.execute(
                    """UPDATE users SET tg_id = NULL,
                                        tg_link_token = NULL,
                                        tg_link_token_expires_at = NULL,
                                        resurrected_at = NULL,
                                        resurrected_via = NULL
                       WHERE user_id = $1""",
                    int(user_id),
                )
                # REG-041: фиксируем событие в transactions — видно и в ЛК
                # вкладке «История», и в админ-панели Событий.
                await conn.execute(
                    """INSERT INTO transactions (user_id, type, title, description)
                       VALUES ($1, 'action', $2, $3)""",
                    int(user_id),
                    "Telegram отвязан",
                    f"Отвязан Telegram tg_id={old_tg}. Можно привязать новый.",
                )
        return {"status": "ok",
                "msg": "Telegram отвязан. Теперь можно привязать другой через «Привязать Telegram»."}
    except Exception as e:
        log.exception("auth/unlink_tg failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/auth/logout")
async def api_auth_logout(response: Response):
    response.delete_cookie(config.SESSION_COOKIE_NAME, path="/")
    response.delete_cookie("siha_imp", path="/")   # маркер имперсонизации — тоже снимаем
    _clear_support_cookie(response)   # фикс утечки: не оставляем анон-куку поддержки
    return {"status": "ok"}


@app.post("/api/auth/logout_all")
async def api_auth_logout_all(request: Request, response: Response):
    """Sprint 3.B.fix3: «Выйти со всех устройств».
    INCR sess:epoch:{uid} → ВСЕ существующие cookie с меньшим epoch
    становятся невалидными.
    Sprint 3.B.fix5: текущая сессия НЕ выкидывается — перевыдаём cookie с
    новым epoch (и тем же et, если был TG-биндинг). Остальные браузеры/
    устройства с прежним epoch → revoked при следующем запросе.
    """
    sess_data = await auth.peek_session_data(request)
    if not sess_data:
        return JSONResponse({"status": "error", "msg": "Не авторизован"}, status_code=401)
    user_id = int(sess_data["uid"])
    current_et = sess_data.get("et")
    try:
        new_epoch = await redis_store.incr(f"sess:epoch:{user_id}")
        log.info("logout_all: uid=%s, new_epoch=%d, preserve_et=%s",
                 user_id, new_epoch, "yes" if current_et else "no")
    except Exception as e:
        log.error("logout_all redis fail: %s", e)
        return JSONResponse({"status": "error", "msg": "Сбой сервера, попробуйте позже"},
                            status_code=500)
    # Sprint 3.B.fix4: инвалидируем legacy magic_token. Старые ссылки
    # `/cabinet/{magic_token}` перестают работать → юзера выкидывает везде.
    try:
        async with app.state.db.acquire() as conn:
            await conn.execute(
                "UPDATE users SET magic_token_expires_at = NOW() - INTERVAL '1 second' "
                "WHERE user_id = $1",
                user_id,
            )
    except Exception as e:
        log.warning("logout_all: magic_token invalidate failed: %s", e)
    # Sprint 3.B.fix5: перевыдаём cookie с новым epoch — текущий браузер
    # остаётся залогинен. et сохраняется чтобы будущий bot click мог тоже
    # revoke'нуть эту сессию.
    response.set_cookie(
        config.SESSION_COOKIE_NAME,
        await auth.create_session_cookie(user_id, entry_token=current_et),
        httponly=True,
        samesite=_session_samesite(),
        secure=config.CABINET_BASE_URL.startswith("https"),
        path="/",
        max_age=config.SESSION_TTL_DAYS * 86400,
    )
    return {"status": "ok",
            "msg": "Готово. На остальных устройствах потребуется войти заново."}


@app.post("/api/device/add")
async def add_device(data: DeviceCreate, request: Request):
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        if await _is_user_frozen(user_id):
            return {"status": "error", "msg": _FROZEN_ACTION_MSG}
        async with app.state.db.acquire() as conn:
            result = await device_service.add_device(
                conn, user_id, data.name, data.os, data.plan_id,
                user_count=data.user_count,
            )
        return {"status": "ok", "key": result["sub_url"]}
    except device_service.InsufficientBalanceError as e:
        # Структурированный ответ → фронт откроет модалку пополнения с уже
        # подставленной нужной суммой (редактируемой).
        return {"status": "insufficient_balance", "msg": str(e),
                "needed": payments.topup_needed(e.required, e.balance),
                "required": float(e.required), "balance": float(e.balance)}
    except device_service.DeviceError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        log.exception("add_device failed")
        return {"status": "error", "msg": str(e)}


@app.get("/api/device/add_quote")
async def api_device_add_quote(request: Request, token: str = "",
                               plan_id: int = 0, user_count: int = 1):
    """Превью списания ПЕРЕД созданием устройства (для модалки подтверждения):
    тариф + ставка + сколько спишется сейчас. Read-only — ничего не создаёт и не
    списывает. Pro-rata считается по времени СЕРВЕРА (совпадёт с реальным
    списанием в add_device). Чистый расчёт — device_service.add_quote (тест=бой)."""
    try:
        user_id = await _user_id_from_request(request, token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        async with app.state.db.acquire() as conn:
            plan = await users_store.selectable_plan(conn, plan_id, user_id)
        if not plan or not plan.get("is_active"):
            return {"status": "error", "msg": "Тариф недоступен."}
        grid = bypass.effective_tier_prices(
            plan.get("price_tiers"), bypass_settings.tier_prices())
        q = device_service.add_quote(
            plan, user_count, utc_now(),
            prorate_enabled=config.PRORATE_ENABLED,
            prorate_step=config.PRORATE_ROUND_STEP, grid=grid)
        q["status"] = "ok"
        # Ленивая активация: списание отложено до первого подключения (первый /sub).
        # ЛК/бот по этому флагу показывают «активируется при подключении» вместо
        # «спишется сейчас». Фактическая сумма считается в момент активации.
        q["deferred"] = bool(config.DEFERRED_ACTIVATION_ENABLED)
        return q
    except Exception as e:
        log.exception("add_quote failed")
        return {"status": "error", "msg": str(e)}


# ─────────── HWID-подключения подписки (ЛК «Подключённые приложения») ───────────
@app.get("/api/device/connections")
async def api_device_connections(request: Request, token: str = "", device_id: str = ""):
    """Список подключённых приложений/устройств (HWID) этой подписки + слоты.
    Подневная — один слот (devices.hwid); месячная — до user_count (device_hwids)."""
    try:
        user_id = await _user_id_from_request(request, token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        async with app.state.db.acquire() as conn:
            dev = await conn.fetchrow(
                """SELECT d.id, COALESCE(p.billing_period, 'day') AS billing_period,
                          COALESCE(d.user_count, 1) AS user_count, p.device_slots,
                          d.hwid, d.app_name, d.device_os, d.device_model,
                          d.app_version, d.os_version, d.hwid_bound_at, d.hwid_last_seen
                     FROM devices d LEFT JOIN plans p ON p.id = d.plan_id
                    WHERE d.id = $1 AND d.user_id = $2""", device_id, user_id)
            if not dev:
                return {"status": "error", "msg": "Устройство не найдено."}
            conns = await hwid_connections.list_connections(conn, dict(dev))
            blocks = await hwid_connections.list_blocks(conn, device_id)
        for it in conns["items"]:
            for k in ("added_at", "last_seen"):
                v = it.get(k)
                it[k] = v.isoformat() if v else None
        # Блокировки — отдаём метаданные-снапшот (hwid нужен как ключ действия
        # «разблокировать», но ЛК его НЕ показывает).
        block_items = []
        for b in blocks:
            block_items.append({
                "hwid": b.get("hwid"),
                "app_name": b.get("app_name"), "device_os": b.get("device_os"),
                "device_model": b.get("device_model"),
                "app_version": b.get("app_version"), "os_version": b.get("os_version"),
                "kind": b.get("kind"),
                "blocked_until": b["blocked_until"].isoformat() if b.get("blocked_until") else None,
                "created_at": b["created_at"].isoformat() if b.get("created_at") else None,
            })
        conns["blocks"] = block_items
        conns["status"] = "ok"
        conns["hwid_enforced"] = bool(config.SUB_HWID_ENABLED and config.SUB_HWID_ENFORCE)
        conns["cooldown_h"] = int(config.SUB_HWID_DELETE_COOLDOWN_H)
        return conns
    except Exception as e:
        log.exception("device connections failed")
        return {"status": "error", "msg": str(e)}


class DeviceConnAction(BaseModel):
    token: str = ""
    device_id: str = ""
    hwid: str = ""


async def _device_conn_action(data: "DeviceConnAction", request: Request, *,
                              permanent: bool):
    """Общий обработчик «Удалить» (кулдаун) / «Заблокировать» (permanent)
    подключения. Проверяет владение устройством, затем освобождает слот + блок."""
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        hwid = (data.hwid or "").strip()
        if not hwid:
            return {"status": "error", "msg": "HWID не задан."}
        async with app.state.db.acquire() as conn:
            own = await conn.fetchval(
                "SELECT 1 FROM devices WHERE id = $1 AND user_id = $2",
                data.device_id, user_id)
            if not own:
                return {"status": "error", "msg": "Устройство не найдено."}
            # Период подписки тут не нужен: слот чистится в ОБОИХ хранилищах
            # (device_hwids + legacy devices.hwid) — см. _remove_slot.
            if permanent:
                await hwid_connections.block_connection(conn, data.device_id, hwid)
            else:
                await hwid_connections.delete_connection(
                    conn, data.device_id, hwid,
                    cooldown_hours=config.SUB_HWID_DELETE_COOLDOWN_H)
        return {"status": "ok"}
    except Exception as e:
        log.exception("device conn action failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/device/connection/delete")
async def api_device_conn_delete(data: DeviceConnAction, request: Request):
    """«Удалить» подключение: освободить слот + кулдаун SUB_HWID_DELETE_COOLDOWN_H ч."""
    return await _device_conn_action(data, request, permanent=False)


@app.post("/api/device/connection/block")
async def api_device_conn_block(data: DeviceConnAction, request: Request):
    """«Заблокировать» подключение: освободить слот + permanent (навсегда)."""
    return await _device_conn_action(data, request, permanent=True)


@app.post("/api/device/connection/unblock")
async def api_device_conn_unblock(data: DeviceConnAction, request: Request):
    """«Разблокировать» / «Разрешить сейчас»: снять блок (permanent или кулдаун)
    с (device_id, hwid). Проверяет владение устройством."""
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        hwid = (data.hwid or "").strip()
        if not hwid:
            return {"status": "error", "msg": "HWID не задан."}
        async with app.state.db.acquire() as conn:
            owns = await conn.fetchval(
                "SELECT 1 FROM devices WHERE id = $1 AND user_id = $2",
                data.device_id, user_id)
            if not owns:
                return {"status": "error", "msg": "Устройство не найдено."}
            await hwid_connections.unblock_connection(conn, data.device_id, hwid)
        return {"status": "ok"}
    except Exception as e:
        log.exception("device conn unblock failed")
        return {"status": "error", "msg": str(e)}


class TrialGrant(BaseModel):
    token: str = ""
    os: str = "android"


@app.post("/api/trial/grant")
async def api_trial_grant(data: TrialGrant, request: Request):
    """Бесплатный триал из billing_settings, однократно на аккаунт. Выдача на срок
    выбранного админом тарифа (без денег на баланс), минуя имя/тариф. One-shot —
    trial_store.grant_trial атомарно ставит trial_granted. Возвращает device_id +
    sub_url → фронт открывает экран выбора приложения (как при add_device)."""
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        async with app.state.db.acquire() as conn:
            res = await trial_store.grant_trial(conn, user_id, os=data.os)
        return {"status": "ok", "device_id": res["device_id"],
                "key": res.get("sub_url") or f"{config.CABINET_BASE_URL}/sub/{res['device_id']}",
                "days": res["days"]}
    except trial_store.TrialError as e:
        return {"status": "error", "reason": e.code, "msg": e.msg}
    except device_service.DeviceError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        log.exception("trial grant failed")
        return {"status": "error", "msg": str(e)}


# ─────────────── Партнёрская вкладка (сейф + вывод + перевод в ЛК) ───────────────
class PartnerWithdraw(BaseModel):
    token: str = ""
    amount: float = 0.0          # gross (сколько списать с сейфа)
    network: str = ""
    address: str = ""
    memo: str = ""


class PartnerTransfer(BaseModel):
    token: str = ""
    amount: float = 0.0          # gross USDT → RUB в balance_main


@app.get("/api/partner/summary")
async def api_partner_summary(request: Request, token: str = ""):
    """Сводка партнёрской вкладки: сейф, история (маскированная), сети/комиссии,
    курс USDT→RUB для превью перевода. Только для is_partner."""
    try:
        user_id = await _user_id_from_request(request, token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        async with app.state.db.acquire() as conn:
            is_partner = await conn.fetchval(
                "SELECT COALESCE(is_partner, FALSE) FROM users WHERE user_id = $1", user_id)
            if not is_partner:
                return {"status": "error", "reason": "not_partner",
                        "msg": "Партнёрская программа недоступна."}
            summary = await partner_store.partner_summary(conn, user_id)
            codes = await promo_store.list_partner_codes(conn, user_id)
        rate = await rapira.get_usdt_rub_rate()
        networks = [{"code": n, "commission": partner_store.network_commission(n, partner_store._commissions()),
                     "memo": partner_store.network_needs_memo(n)}
                    for n in partner_store.WITHDRAW_NETWORKS]
        return {"status": "ok", "summary": summary,
                "networks": networks, "rate": float(rate) if rate else None,
                "codes": codes, "max_codes": int(config.PARTNER_MAX_CODES),
                "promo_days": int(config.PARTNER_PROMO_SUB_DAYS)}
    except Exception as e:
        log.exception("partner summary failed")
        return {"status": "error", "msg": str(e)}


@app.get("/api/partner/history")
async def api_partner_history(request: Request, token: str = "", tab: str = "accr",
                             offset: int = 0, limit: int = 20, status: str = "all",
                             date_from: str = "", date_to: str = ""):
    """Страница истории партнёра (ленивая подгрузка порциями, чтобы не грузить всё
    разом при плохом интернете/большом объёме). tab: accr|conv|wd. Возвращает
    {items, has_more}."""
    try:
        user_id = await _user_id_from_request(request, token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        limit = max(1, min(int(limit), 50))
        offset = max(0, int(offset))
        zone, meta = await browser_zone(request)
        try:
            df = date_boundary(date_from, zone) if date_from else None
            dt = date_boundary(date_to, zone, end=True) if date_to else None
            if df and dt and df >= dt:
                raise ValueError("range")
        except (ValueError, OverflowError):
            return {"status": "error", "msg": "Проверьте даты периода", **meta}
        async with app.state.db.acquire() as conn:
            is_partner = await conn.fetchval(
                "SELECT COALESCE(is_partner, FALSE) FROM users WHERE user_id = $1", user_id)
            if not is_partner:
                return {"status": "error", "reason": "not_partner"}
            if tab == "conv":
                res = await partner_store.partner_conversions(
                    conn, user_id, offset=offset, limit=limit, date_from=df, date_to=dt)
            elif tab == "wd":
                res = await partner_store.partner_withdrawals_history(
                    conn, user_id, offset=offset, limit=limit, date_from=df, date_to=dt)
            else:
                res = await partner_store.partner_history(
                    conn, user_id, offset=offset, limit=limit, status=status,
                    date_from=df, date_to=dt)
        return {"status": "ok", **meta, **res}
    except Exception as e:
        log.exception("partner history failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/partner/withdraw")
async def api_partner_withdraw(data: PartnerWithdraw, request: Request):
    """Создать заявку на вывод USDT (ручная выплата админом до N суток)."""
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        async with app.state.db.acquire() as conn:
            res = await partner_store.create_withdrawal(
                conn, user_id, data.amount, data.network, data.address, data.memo)
        return {"status": "ok", "msg":
                f"Заявка создана. К получению {res['net']} USDT ({res['network']}). "
                f"Выплата вручную — до {res['eta_days']} суток.", **res}
    except partner_store.PartnerError as e:
        return {"status": "error", "reason": e.code, "msg": e.msg}
    except Exception as e:
        log.exception("partner withdraw failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/partner/transfer")
async def api_partner_transfer(data: PartnerTransfer, request: Request):
    """Перевести часть сейфа в баланс ЛК (USDT→RUB по курсу, без комиссии)."""
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        async with app.state.db.acquire() as conn:
            res = await partner_store.transfer_to_balance(conn, user_id, data.amount)
        return {"status": "ok",
                "msg": f"Зачислено {res['rub']}₽ на баланс ({res['usdt']} USDT × {res['rate']}).",
                **res}
    except partner_store.PartnerError as e:
        return {"status": "error", "reason": e.code, "msg": e.msg}
    except Exception as e:
        log.exception("partner transfer failed")
        return {"status": "error", "msg": str(e)}


class PartnerCode(BaseModel):
    token: str = ""
    code: str = ""


@app.post("/api/partner/create_code")
async def api_partner_create_code(data: PartnerCode, request: Request):
    """Партнёр создаёт свой vanity-промокод (kind='partner', гейт is_partner + лимит
    PARTNER_MAX_CODES). Код при активации даёт рефералу бонус-подписку + делает его
    рефералом партнёра."""
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        async with app.state.db.acquire() as conn:
            new_code = await promo_store.partner_create_own_code(
                conn, user_id, data.code, int(config.PARTNER_MAX_CODES))
        return {"status": "ok", "code": new_code}
    except ValueError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        log.exception("partner create_code failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/partner/delete_code")
async def api_partner_delete_code(data: PartnerCode, request: Request):
    """Удалить свой партнёрский промокод (по владению)."""
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        async with app.state.db.acquire() as conn:
            ok = await promo_store.partner_delete_own_code(conn, user_id, data.code)
        if not ok:
            return {"status": "error", "msg": "Код не найден"}
        return {"status": "ok"}
    except Exception as e:
        log.exception("partner delete_code failed")
        return {"status": "error", "msg": str(e)}


@app.get("/api/applink")
async def api_applink(request: Request, device_id: str, app_id: str, token: str = ""):
    """JSON для фронта кабинета: per-app QR/ссылка/store под устройство.
    Проверка владения — по сессии кабинета (как /api/device/*). build_app_link
    никогда не бросает — при недоступности крипто отдаётся обычная ссылка."""
    user_id = await _user_id_from_request(request, token)
    if not user_id:
        return JSONResponse(
            {"status": "error", "msg": "Сессия истекла. Обновите страницу."},
            status_code=401,
        )
    async with app.state.db.acquire() as conn:
        device = await conn.fetchrow(
            "SELECT id, os FROM devices WHERE id = $1 AND user_id = $2",
            device_id, user_id,
        )
    if not device:
        return JSONResponse(
            {"status": "error", "msg": "Устройство не найдено."}, status_code=404,
        )
    sub_url = await device_service._sub_url(device_id)
    link = await app_links.build_app_link_cached(device_id, app_id, sub_url, device["os"])
    # QR — серверный PNG высокого разрешения (~2K) как на /connect, а НЕ клиентский
    # qrcodejs 240px: телефон-камера «экран→экран» мелкий QR читает плохо (блики/муар).
    # Планка коррекции по приложению: HAPP crypt5 (длинная ссылка) → M; v2raytun → Q;
    # остальные (INCY) → H (то же правило, что на /connect).
    _qr_lvl = {"happ": "M", "v2raytun": "Q"}.get(app_id, "H")
    return {
        "status": "ok",
        "qr_payload": link.qr_payload,
        "qr_data_uri": _qr_data_uri(link.qr_payload, max_level=_qr_lvl),
        # Бридж (https) — браузер откроет кастомную схему приложения через 302.
        "add_url": f"{config.CABINET_BASE_URL}/app/{app_id}/{device_id}",
        "deeplink": link.deeplink,
        "encrypted": link.encrypted,
        "method": link.method,
        "store_url": app_registry.store_url(app_id, device["os"]),
        "stores": app_registry.store_urls(app_id),
        "groups": app_registry.store_groups(app_id),
    }


@app.post("/api/device/change_users")
async def change_device_users(data: DeviceUserCount, request: Request):
    """Смена числа пользователей месячного обход-устройства (доплата разницы)."""
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        async with app.state.db.acquire() as conn:
            res = await device_service.change_user_count(
                conn, user_id, data.device_id, data.user_count,
            )
        charged = res.get("charged") or 0.0
        msg = (f"Готово: {bypass.devices_label(res['user_count'])}"
               + (f", списано {charged:.2f}₽" if charged else ""))
        return {"status": "ok", "msg": msg}
    except device_service.InsufficientBalanceError as e:
        return {"status": "error", "msg": str(e)}
    except device_service.DeviceError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        log.exception("change_device_users failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/device/buy_gb")
async def buy_device_gb(data: DeviceBuyGb, request: Request):
    """Докупка трафика к месячной обход-подписке. `gb` (опц.) — сколько ГБ; без
    него дефолтный пак. Цена = gb × `overage_price_per_gb` (business_settings)."""
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        async with app.state.db.acquire() as conn:
            res = await device_service.buy_gb(conn, user_id, data.device_id, data.gb)
        return {"status": "ok",
                "msg": f"Готово: +{res['gb']} ГБ (списано {res['price']:.0f}₽). "
                       f"Итоговая квота: {res['total_gb']} ГБ"}
    except device_service.InsufficientBalanceError as e:
        return {"status": "error", "msg": str(e)}
    except device_service.DeviceError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        log.exception("buy_device_gb failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/device/quota")
async def device_quota(data: DeviceManage, request: Request):
    """Прогресс по квоте трафика месячного (обход) устройства для ЛК-бара."""
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла."}
        async with app.state.db.acquire() as conn:
            res = await device_service.bypass_quota_usage(conn, user_id, data.device_id)
        if not res:
            return {"status": "skip"}   # не обход-тариф — бар не показываем
        return {"status": "ok", **res}
    except Exception as e:
        log.warning("device_quota failed: %s", e)
        return {"status": "error", "msg": "Не удалось получить данные"}


class QuotaMapReq(BaseModel):
    token: str = ""


@app.post("/api/devices/quota")
async def devices_quota(data: QuotaMapReq, request: Request):
    """Карта квоты по ВСЕМ обход-устройствам юзера — для строк на карточках
    списка ЛК (один запрос вместо fetch на каждую карточку)."""
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла."}
        async with app.state.db.acquire() as conn:
            m = await device_service.bypass_quota_usage_map(conn, user_id)
        return {"status": "ok", "quota": m}
    except Exception as e:
        log.warning("devices_quota failed: %s", e)
        return {"status": "error", "quota": {}}


@app.post("/api/device/change_plan")
async def change_device_plan(data: DevicePlanChange, request: Request):
    """Смена тарифа устройства (только на старший). Без ограничений по частоте:
    после смены серверы нового тарифа перепровижниваются и /sub подхватывает
    сразу (см. device_service._resync_device_plan_servers)."""
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        async with app.state.db.acquire() as conn:
            new_plan = await device_service.change_device_plan(
                conn, user_id, data.device_id, data.new_plan_id,
            )
        return {"status": "ok", "msg": f"Тариф изменён на {new_plan['name']}"}
    except device_service.DeviceError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        log.exception("change_device_plan failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/device/autorenew")
async def set_device_autorenew(data: DeviceAutoRenew, request: Request):
    """Тумблер автопродления (F3). enabled=False — устройство выключится в
    ближайший биллинг (00:00); enabled=True на выключенном устройстве —
    активируется сразу + pro-rata за остаток дня."""
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        async with app.state.db.acquire() as conn:
            res = await device_service.set_auto_renew(
                conn, user_id, data.device_id, bool(data.enabled),
            )
        if data.enabled and res.get("reactivated"):
            ch = float(res.get("charged") or 0.0)
            msg = ("Автопродление включено, подписка активна"
                   + (f" (списано {ch:.2f}₽ за остаток дня)" if ch > 0 else ""))
        elif data.enabled:
            msg = "Автопродление включено"
        else:
            msg = "Автопродление выключено — подписка отключится в следующее списание"
        return {"status": "ok", "msg": msg, "auto_renew": bool(data.enabled)}
    except device_service.DeviceError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        log.exception("set_device_autorenew failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/device/resume")
async def resume_device_endpoint(data: DeviceManage, request: Request):
    """Кнопка «Возобновить» в ЛК: возобновляет приостановленное устройство —
    un-pause + списание + xray enable. ПОДНЕВНОЕ → pro-rata за остаток дня;
    МЕСЯЧНОЕ (обход/СВОБОДА) → месяц по сетке + expires_at + сброс квоты. Тот же
    путь, что тумблер автопродления на выключенном устройстве. Баланс < цены →
    ошибка (InsufficientBalanceError — подкласс DeviceError)."""
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        async with app.state.db.acquire() as conn:
            res = await device_service.resume_device(conn, user_id, data.device_id)
        ch = float(res.get("charged") or 0.0)
        _span = res.get("span") or "за остаток дня"
        msg = ("Устройство возобновлено"
               + (f" (списано {ch:.2f}₽ {_span})" if ch > 0 else ""))
        return {"status": "ok", "msg": msg}
    except device_service.DeviceError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        log.exception("resume_device failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/device/delete")
async def delete_device(data: DeviceManage, request: Request):
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "ok"}
        async with app.state.db.acquire() as conn:
            try:
                res = await device_service.request_delete(conn, user_id, data.device_id)
            except device_service.DeviceError:
                return {"status": "ok"}  # уже удалено
        # deferred=True — активную оплаченную подписку не удалили сразу: доживёт
        # оплаченный период и удалится в биллинге (защита оплаченного периода).
        if res.get("deferred"):
            period_ru = "месяца" if res.get("billing_period") == "month" else "суток"
            return {"status": "ok", "deferred": True,
                    "msg": ("Подписка будет удалена после истечения оплаченного "
                            f"периода (до конца {period_ru}). Чтобы отменить — "
                            "включите автопродление.")}
        return {"status": "ok", "deferred": False}
    except Exception as e:
        log.exception("delete_device failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/device/update_key")
async def update_device_key(data: DeviceManage, request: Request):
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        async with app.state.db.acquire() as conn:
            result = await device_service.update_device_key(conn, user_id, data.device_id)
        return {"status": "ok", "new_key": result["sub_url"]}
    except device_service.DeviceError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        log.exception("update_device_key failed")
        return {"status": "error", "msg": str(e)}


# ─── П.6: In-app уведомления в ЛК ───
@app.get("/api/notifications/public_ads")
async def api_notifications_public_ads(request: Request):
    """П.6-5: публичный endpoint. Возвращает активные kind='ad' для показа
    баннером всем посетителям сайта (включая гостей). Никакой авторизации —
    отдаём то же самое любому клиенту. Dismiss хранится в localStorage
    браузера (гостей мы не трекаем).
    """
    try:
        async with app.state.db.acquire() as conn:
            items = await notifications_store.list_public_ads(conn, limit=5)
        return {"status": "ok", "items": items}
    except Exception as e:
        log.exception("public_ads failed")
        return {"status": "error", "msg": str(e), "items": []}


@app.get("/api/notifications/inbox")
async def api_notifications_inbox(request: Request):
    """Список уведомлений для юзера + счётчик непрочитанных.
    Токен для магической ссылки не нужен: сессия — cookie (см. _user_id_from_request).
    """
    try:
        user_id = await _user_id_from_request(request, None)
        if not user_id:
            return {"status": "error", "msg": "unauth"}
        async with app.state.db.acquire() as conn:
            items = await notifications_store.get_inbox(conn, user_id, limit=20)
            unread = sum(1 for i in items if not i["is_read"])
        return {"status": "ok", "items": items, "unread": unread}
    except Exception as e:
        log.exception("notifications inbox failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/notifications/{notif_id}/read")
async def api_notifications_read(notif_id: int, request: Request):
    """Открыл dropdown / кликнул по item — пишем viewed_at."""
    try:
        user_id = await _user_id_from_request(request, None)
        if not user_id:
            return {"status": "error", "msg": "unauth"}
        async with app.state.db.acquire() as conn:
            await notifications_store.mark_viewed(conn, user_id, notif_id)
        return {"status": "ok"}
    except Exception as e:
        log.exception("mark_viewed failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/notifications/{notif_id}/dismiss")
async def api_notifications_dismiss(notif_id: int, request: Request):
    """Юзер нажал «Закрыть» — dismissed_at, item больше не всплывает."""
    try:
        user_id = await _user_id_from_request(request, None)
        if not user_id:
            return {"status": "error", "msg": "unauth"}
        async with app.state.db.acquire() as conn:
            await notifications_store.mark_dismissed(conn, user_id, notif_id)
        return {"status": "ok"}
    except Exception as e:
        log.exception("mark_dismissed failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/notifications/dismiss_all")
async def api_notifications_dismiss_all(request: Request):
    """Кнопка «Прочитать всё» в dropdown."""
    try:
        user_id = await _user_id_from_request(request, None)
        if not user_id:
            return {"status": "error", "msg": "unauth"}
        async with app.state.db.acquire() as conn:
            count = await notifications_store.dismiss_all(conn, user_id)
        return {"status": "ok", "count": count}
    except Exception as e:
        log.exception("dismiss_all failed")
        return {"status": "error", "msg": str(e)}


async def _is_user_frozen(user_id: int) -> bool:
    """Аккаунт заморожен из-за спора (Platega Disputed)? Блокируем денежные/
    сервисные действия в ЛК и на сайте (VPN и так off через /sub). Fail-soft →
    False (не ломаем ЛК при сбое БД)."""
    try:
        async with app.state.db.acquire() as conn:
            return bool(await conn.fetchval(
                "SELECT COALESCE(is_frozen, FALSE) FROM users WHERE user_id = $1",
                int(user_id)))
    except Exception:
        return False


_FROZEN_ACTION_MSG = (
    "Аккаунт временно заморожен: по вашему платежу открыт спор. Действия "
    "недоступны до его разрешения. Если это недоразумение — напишите в поддержку."
)


# ─── Платежи (эпик E) ───
@app.post("/api/payment/create")
async def api_payment_create(data: PaymentCreate, request: Request):
    """Создаёт платёж в Platega, возвращает {payment_url}."""
    amount = round(float(data.amount), 2)
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        if await _is_user_frozen(user_id):
            return {"status": "error", "msg": _FROZEN_ACTION_MSG}
        async with app.state.db.acquire() as conn:
            balance_main = float(await conn.fetchval(
                "SELECT balance_main FROM users WHERE user_id = $1", user_id,
            ) or 0)
        ok, msg = payments.validate_topup(amount, balance_main)
        if not ok:
            return {"status": "error", "msg": msg}
        # Метод оплаты выбирает КЛИЕНТ у нас (если включено для этого юзера) —
        # провайдер тогда открывает сразу нужный способ. Чужой/выключенный id
        # игнорируем (создаём без метода), а не падаем.
        _methods = (payments.enabled_methods()
                    if payments.method_picker_on(user_id, config.PAYMENT_METHOD_PICKER_USERS)
                    else [])
        _method = payments.method_by_id(_methods, data.method or "") if _methods else None
        result = await payments.create_payment(user_id=user_id, amount=amount,
                                               method=_method)
        async with app.state.db.acquire() as conn:
            await conn.execute(
                """INSERT INTO payments (user_id, provider, provider_payment_id,
                                          amount, currency, status, payment_url, meta)
                   VALUES ($1, $2, $3, $4, 'RUB', 'pending', $5, $6)""",
                user_id, (_method or {}).get("provider", "platega"),
                result["transactionId"], amount,
                result.get("url"),
                json.dumps({"create_response": result,
                            "method": (_method or {}).get("id"),
                            # наш orderId (LAVA): вебхук может прийти только с ним
                            **({"order_id": result["orderId"]} if result.get("orderId") else {})}),
            )
        # Event-triggered реконсайлер: покрывает потерю webhook'а Platega
        # (best-effort доставка). Fire-and-forget, fail-soft.
        from core import arq_client
        await arq_client.enqueue_payment_reconcile()
        return {"status": "ok", "payment_url": result["url"]}
    except payments.PaymentError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        log.exception("payment/create failed")
        return {"status": "error", "msg": str(e)}


@app.post("/api/payment/webhook/platega")
@app.post("/api/platega/webhook")
async def api_payment_webhook(request: Request):
    """Callback от Platega: меняет статус платежа и (при CONFIRMED) начисляет
    деньги юзеру + 3% рефералу.

    Безопасность: Platega шлёт X-MerchantId и X-Secret в заголовках — мы
    сравниваем с нашими через constant-time. Любые callback от посторонних
    отбрасываются 401-м.
    Идемпотентность: повторный CONFIRMED не двойным образом начисляет
    (проверяем что статус был pending до апдейта).
    """
    if not payments.verify_callback_headers(dict(request.headers)):
        log.warning("Platega webhook: invalid credentials (ip=%s)", _real_ip(request))
        await payments.journal_webhook(
            "platega", "ОТКЛОНЁН: не совпали X-MerchantId/X-Secret", level="warning",
            headers=dict(request.headers),
            raw_body=(await request.body()).decode("utf-8", "replace"),
            extra={"ip": _real_ip(request)})
        return Response(status_code=401)
    try:
        body = await request.json()
    except Exception:
        await payments.journal_webhook(
            "platega", "ОТКЛОНЁН: тело не JSON", level="warning",
            headers=dict(request.headers),
            raw_body=(await request.body()).decode("utf-8", "replace"),
            extra={"ip": _real_ip(request)})
        return Response(status_code=400)

    transaction_id = body.get("id")
    provider_status = (body.get("status") or "").upper()
    amount = float(body.get("amount") or 0)
    payload = body.get("payload") or ""
    our_status = payments.map_provider_status(provider_status)

    log.info("Platega webhook: tx=%s status=%s amount=%s", transaction_id, provider_status, amount)
    await payments.journal_webhook(
        "platega", f"принят: статус {provider_status!r} → {our_status}",
        headers=dict(request.headers), raw_body=json.dumps(body, ensure_ascii=False),
        extra={"ip": _real_ip(request), "tx": transaction_id, "amount": amount})
    return await _process_payment_callback(
        provider="platega", transaction_id=transaction_id, our_status=our_status,
        amount=amount, payload=payload, body=body, provider_status=provider_status)


async def _process_payment_callback(*, provider: str, transaction_id: str | None,
                                    our_status: str, amount: float, payload: str,
                                    body: dict, provider_status: str = "",
                                    alt_id: str = "") -> Response:
    """Общая обработка колбэка провайдера (Platega / LAVA) ПОСЛЕ проверки его
    подлинности: найти платёж (или восстановить потерянный), применить статус,
    чарджбэк/спор, заморозку аккаунта и уведомления.

    Тело одинаково для всех провайдеров — различаются только аутентификация
    колбэка и имена полей, поэтому их разбирает вызывающий роут, а не эта
    функция (вторая копия этой логики неизбежно разъехалась бы с первой).
    `alt_id` — НАШ id счёта (LAVA `orderId`), если провайдер шлёт его вместо
    своего; для Platega пусто → поиск как раньше.
    """
    prov_label = "LAVA" if provider == "lava" else "Platega"
    async with app.state.db.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT id, user_id, amount, status, provider_payment_id, disputed_at
                 FROM payments
                WHERE provider_payment_id = $1
                   OR ($2 <> '' AND meta->>'order_id' = $2)
                ORDER BY id DESC LIMIT 1 FOR UPDATE""",
            transaction_id, alt_id,
        )
        if not row:
            # Platega знает транзакцию, а мы — НЕТ. Так бывает, когда ответ
            # create_payment до нас не дошёл (ReadTimeout/обрыв ПОСЛЕ отправки —
            # повторять запрещено, иначе создали бы ВТОРОЙ платёж, см.
            # should_retry_via_proxy): у Platega транзакция есть, INSERT в payments
            # не выполнялся. Раньше мы молча отвечали 200 → такой платёж не виден в
            # админке, а если бы клиент его ОПЛАТИЛ — деньги не начислились бы.
            # Теперь восстанавливаем запись из самого вебхука (он уже прошёл
            # verify_callback_headers, т.е. это действительно Platega) и дальше
            # обрабатываем как обычный платёж — начисление идёт штатным путём.
            # Плательщик берётся из payload `user:<id>`, который кладём мы сами.
            heal_uid = payments.user_id_from_payload(payload)
            if config.PAYMENT_WEBHOOK_SELFHEAL_ENABLED and heal_uid and transaction_id \
                    and amount > 0:
                try:
                    await conn.execute(
                        """INSERT INTO payments (user_id, provider, provider_payment_id,
                                                  amount, currency, status, meta)
                           VALUES ($1, $2, $3, $4, 'RUB', 'pending', $5)
                           ON CONFLICT (provider_payment_id) DO NOTHING""",
                        heal_uid, provider, transaction_id, amount,
                        json.dumps({"selfheal": True, "callback": body,
                                    **({"order_id": alt_id} if alt_id else {})}),
                    )
                    row = await conn.fetchrow(
                        """SELECT id, user_id, amount, status, provider_payment_id,
                                  disputed_at
                           FROM payments WHERE provider_payment_id = $1 FOR UPDATE""",
                        transaction_id,
                    )
                except Exception as e:                       # noqa: BLE001
                    # Нет такого юзера (FK) / сбой БД → ведём себя как раньше.
                    log.warning("%s webhook selfheal не удался tx=%s user=%s: %r",
                                prov_label, transaction_id, heal_uid, e)
            if not row:
                log.warning("%s webhook: unknown tx %s payload=%s",
                            prov_label, transaction_id, payload)
                return Response(status_code=200)  # отвечаем 200, чтобы не было ретраев
            log.warning("%s webhook: ВОССТАНОВИЛ потерянную запись платежа "
                        "tx=%s user=%s amount=%s status=%s",
                        prov_label, transaction_id, heal_uid, amount, provider_status)
        # Был ли платёж в споре ДО этого колбэка (для разморозки на возврате в Confirmed).
        was_disputed = row["disputed_at"] is not None
        # Чарджбэк приходит на УЖЕ confirmed платёж — apply_payment_status его
        # бы no-op'нул (guard status!=pending). Разводим в отдельный обработчик:
        # откат баланса + санкции при фроде (см. stores/chargeback).
        if our_status == payments.STATUS_CHARGEBACKED and config.CHARGEBACK_ENABLED:
            from stores import chargeback, notifications
            cb = await chargeback.apply_chargeback(
                conn, row, config.CHARGEBACK_FRAUD_THRESHOLD_RUB, {"callback": body},
            )
            # Спор (если был) завершился не в нашу пользу → это уже чарджбэк, снимаем
            # метку «в споре/заморожено». Идемпотентно (0 строк, если спора не было).
            await conn.execute(
                "UPDATE payments SET disputed_at = NULL "
                "WHERE id = $1 AND disputed_at IS NOT NULL",
                row["id"],
            )
            log.info("%s webhook chargeback: tx=%s %s", prov_label, transaction_id, cb)
            # Админ-алерт (бан — вручную в админке). Вне зависимости от noop
            # шлём только на реальный чарджбэк (не повтор).
            if cb.get("status") == "chargebacked":
                uid = cb["user_id"]
                uname = await conn.fetchval(
                    "SELECT COALESCE(NULLIF(username,''), NULLIF(login,''), "
                    "NULLIF(email,''), user_short) FROM users WHERE user_id = $1", uid,
                )
                susp = ("⚠️ похоже ПОТРАЧЕНЫ" if cb["fraud_suspected"]
                        else "деньги на месте")
                await notifications.notify_admin_alert(
                    f"🔴 <b>Чарджбэк</b>\n\n"
                    f"Юзер: <code>{uid}</code> ({uname or '—'})\n"
                    f"Сумма отозвана: <b>{cb['amount']:.2f}₽</b>\n"
                    f"Баланс после списания: <b>{cb['balance_after']:.2f}₽</b> — {susp}\n\n"
                    f"Заявка на бан создана в админке (Чарджбэки) — подтверди "
                    f"или отклони, юзера искать не нужно.",
                    thread_id=config.ALERTS_TOPIC_CHARGEBACK,
                )
                # Клиенту — парное к «Платёж получен» уведомление о возврате. Раньше
                # клиент видел только пополнение, а возврат (банк / ручной refund в ЛК
                # Platega — оба приходят как CHARGEBACKED) проходил МОЛЧА → «пополнил, а
                # деньги пропали без объяснения». Сумма возвращена на карту и списана с
                # баланса ЛК — оба поля равны cb['amount']. ref_key по tx → повтор
                # webhook'а не задвоит. fail-soft: сбой пуша не ломает ответ вебхука.
                try:
                    await notifications.notify_refund(
                        uid,
                        refund_amount=float(cb["amount"]),
                        deduct_amount=float(cb["amount"]),
                        new_balance=float(cb["balance_after"]),
                        ref_key=f"chargeback-{transaction_id}",
                    )
                except Exception as e:
                    log.warning("notify_refund (chargeback) fail uid=%s tx=%s: %s",
                                uid, transaction_id, e)
        else:
            result = await payments.apply_payment_status(
                conn, row, our_status, {"callback": body},
            )
            if result == "noop":
                log.info("%s webhook: tx %s уже в статусе %s, игнорирую",
                         prov_label, transaction_id, row["status"])
        # ── Заморозка аккаунта по спору (Platega Disputed) ──
        # Чистое решение — payments.dispute_effect. DISPUTED → freeze; CONFIRMED
        # по бывшему-в-споре платежу без др. открытых споров → unfreeze; иначе —
        # ничего (chargeback оставляет заморозку админу).
        from stores import dispute
        _other_open = (
            await dispute.count_open_disputes(conn, row["user_id"],
                                              exclude_payment_id=row["id"])
            if our_status == payments.STATUS_CONFIRMED else 0
        )
        _effect = payments.dispute_effect(our_status, was_disputed, _other_open)
        _freeze_changed = False
        _dev_ids: list[str] = []
        _uname = None
        if _effect == "freeze":
            _freeze_changed = await dispute.freeze_account(conn, row["user_id"])
        elif _effect == "unfreeze":
            _freeze_changed = await dispute.unfreeze_account(conn, row["user_id"])
        if _freeze_changed:
            _dev_ids = await dispute.user_device_ids(conn, row["user_id"])
            if _effect == "freeze":
                _uname = await conn.fetchval(
                    "SELECT COALESCE(NULLIF(username,''), NULLIF(login,''), "
                    "NULLIF(email,''), user_short) FROM users WHERE user_id = $1",
                    row["user_id"],
                )
    # ── Вне транзакции: флаш /sub-кэша (VPN отвалится/вернётся сразу) +
    # уведомления (fail-soft, сбой не ломает ответ вебхука). ──
    if _freeze_changed:
        for _dev in _dev_ids:
            try:
                await sub_cache.invalidate_response(_dev)
            except Exception as e:
                log.warning("dispute cache flush fail dev=%s: %s", _dev, e)
        from stores import notifications as _n
        if _effect == "freeze":
            try:
                await _n.notify_dispute_frozen(row["user_id"], transaction_id)
            except Exception as e:
                log.warning("notify_dispute_frozen fail uid=%s: %s", row["user_id"], e)
            try:
                await _n.notify_admin_alert(
                    f"🧊 <b>Спор по платежу (Disputed)</b>\n\n"
                    f"Юзер: <code>{row['user_id']}</code> ({_uname or '—'})\n"
                    f"Сумма в споре: <b>{float(row['amount']):.2f}₽</b>\n\n"
                    f"Аккаунт заморожен (VPN off, биллинг на паузе). Разрешится в "
                    f"нашу пользу — разморозится сам; если прилетит чарджбэк — будет "
                    f"заявка на бан.",
                    thread_id=config.ALERTS_TOPIC_CHARGEBACK,
                )
            except Exception as e:
                log.warning("notify_admin_alert (disputed) fail: %s", e)
        elif _effect == "unfreeze":
            try:
                await _n.notify_dispute_unfrozen(row["user_id"], transaction_id)
            except Exception as e:
                log.warning("notify_dispute_unfrozen fail uid=%s: %s", row["user_id"], e)
    return Response(status_code=200)


@app.post("/api/payment/webhook/lava")
async def api_payment_webhook_lava(request: Request):
    """Callback LAVA о смене статуса счёта (`hookUrl`).

    Безопасность: подпись считается по СЫРОМУ телу «дополнительным» ключом
    проекта (`LAVA_WEBHOOK_SECRET`) и приходит заголовком. ⚠️ Имя заголовка и
    формат тела в документации, которая у нас есть, НЕ описаны — поэтому
    подпись ищем среди известных заголовков, а тело разбираем толерантно
    (`payments.parse_lava_webhook`). Не сошлось — НИЧЕГО не начисляем и пишем в
    «Журнал ошибок» имена заголовков и ключи тела: по первому же реальному
    колбэку будет видно точный формат.
    """
    raw = (await request.body()).decode("utf-8", "replace")
    headers = dict(request.headers)
    if not payments.verify_lava_signature(
            headers, raw, (config.LAVA_WEBHOOK_SECRET, config.LAVA_SECRET_KEY)):
        log.warning("LAVA webhook: подпись не совпала (ip=%s, заголовки=%s)",
                    _real_ip(request), sorted(headers))
        await payments.journal_webhook(
            "lava", "ОТКЛОНЁН: подпись не совпала (или не задан LAVA_WEBHOOK_SECRET)",
            level="warning", headers=headers, raw_body=raw,
            extra={"ip": _real_ip(request)})
        return Response(status_code=401)
    try:
        body = json.loads(raw) if raw.strip() else {}
    except ValueError:
        await payments.journal_webhook("lava", "ОТКЛОНЁН: тело не JSON", level="warning",
                                       headers=headers, raw_body=raw,
                                       extra={"ip": _real_ip(request)})
        return Response(status_code=400)

    data = payments.parse_lava_webhook(body)
    if not data:
        log.warning("LAVA webhook: не разобрал тело (ключи=%s)",
                    sorted(body) if isinstance(body, dict) else type(body).__name__)
        await payments.journal_webhook("lava", "ОТКЛОНЁН: не разобрал тело колбэка",
                                       level="warning", headers=headers, raw_body=raw,
                                       extra={"ip": _real_ip(request)})
        return Response(status_code=200)      # 200, чтобы LAVA не ретраила вечно

    our_status = payments.map_lava_status(data["status"])
    log.info("LAVA webhook: invoice=%s order=%s status=%s amount=%s",
             data["invoice_id"], data["order_id"], data["status"], data["amount"])
    await payments.journal_webhook(
        "lava", f"принят: статус {data['status']!r} → {our_status}",
        headers=headers, raw_body=raw,
        extra={"ip": _real_ip(request), "invoice_id": data["invoice_id"],
               "order_id": data["order_id"], "amount": data["amount"]})
    return await _process_payment_callback(
        provider="lava",
        transaction_id=data["invoice_id"] or data["order_id"],
        our_status=our_status, amount=data["amount"],
        payload=f"user:{data['user_id']}" if data["user_id"] else "",
        body=body, provider_status=data["status"], alt_id=data["order_id"])


@app.post("/api/payment/refund_request")
async def api_refund_request(data: RefundRequest, request: Request):
    """Юзер запрашивает возврат. Создаётся запись в transactions со статусом
    'refund_request'; админ принимает решение через админку."""
    # Механизм самостоятельного возврата по умолчанию отключён — возвраты идут
    # через техподдержку. Включается в админке (business_settings.REFUND_ENABLED).
    # Проверяем на бекенде, не только скрываем кнопку — иначе обходится прямым POST.
    if not config.REFUND_ENABLED:
        return {"status": "error",
                "msg": "Самостоятельный возврат сейчас недоступен. "
                       "Оформите возврат через техподдержку."}
    amount = round(float(data.amount), 2)
    if amount < config.MIN_REFUND_AMOUNT:
        return {"status": "error",
                "msg": f"Минимальная сумма возврата: {config.MIN_REFUND_AMOUNT:.0f}₽"}
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        async with app.state.db.acquire() as conn:
            balance_main = float(await conn.fetchval(
                "SELECT balance_main FROM users WHERE user_id = $1", user_id,
            ) or 0)
            if balance_main < amount:
                return {"status": "error",
                        "msg": f"Возврат возможен только с основного баланса "
                               f"(сейчас {balance_main:.2f}₽)"}
            await conn.execute(
                """INSERT INTO transactions (user_id, type, title, description, amount, amount_num)
                   VALUES ($1, 'refund_request', 'Запрос на возврат', $2, $3, $4)""",
                user_id, (data.reason or "").strip()[:500] or "Без комментария",
                f"{amount:.2f}₽",
                Decimal(str(round(amount, 2))),
            )
        return {"status": "ok",
                "msg": "Запрос на возврат принят. Администрация рассмотрит его в течение 24 часов."}
    except Exception as e:
        log.exception("refund_request failed")
        return {"status": "error", "msg": str(e)}


# ─── П.13: Промокоды ───
def _promo_eligible_payload(eligible: list) -> list:
    """Презентация активных бонусных подписок для фронта (выбор КАКУЮ продлить при 2+):
    id, короткий идентификатор, имя, дата окончания (строка). Чистая, fail-soft по дате."""
    out = []
    for d in (eligible or []):
        exp = d.get("expires_at")
        until = iso_utc(exp)
        out.append({
            "id": d.get("id"),
            "short": d.get("device_short"),
            "name": d.get("name") or d.get("device_short") or "подписка",
            "until": until,
        })
    return out


@app.post("/api/promo/activate")
async def api_promo_activate(data: PromoActivate, request: Request):
    """Активация промокода. Возвращает:
      {"status":"ok", "msg":"…", "bonus_credited":N}
      {"status":"error", "msg":"…", "reason":"cooldown|invalid|exhausted|…",
       "wait_seconds":?}

    Два уровня anti-abuse:
      1. Rate-limit per-IP (5/мин, promo_ip) — brute-force сканирование
         5-символьного namespace отсекается сразу.
      2. Cooldown per-user (6h, promo_store.activate) — даже если код угадан,
         одна учётка может активировать не чаще раза в 6 часов.
    """
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        ip = _real_ip(request)
        rl = await ratelimit.check("promo_ip", ip)
        if not rl.allowed:
            await ratelimit.penalty("promo_ip", ip, severity="block")
            metrics.rate_limited_total.labels(endpoint="promo_ip").inc()
            return {
                "status": "error",
                "reason": "rate_limit",
                "msg": f"Слишком много попыток. Попробуй через {rl.retry_after} сек.",
                "wait_seconds": rl.retry_after,
            }
        async with app.state.db.acquire() as conn:
            # Партнёрка: партнёрский код — другой флоу (реферал + бонус-подписка, без
            # денег). Если есть активное устройство — спрашиваем «продлить/новое»
            # (фронт → /api/promo/partner_confirm). Нет — сразу новое.
            if await promo_store.code_kind(conn, data.code) == "partner":
                try:
                    info = await promo_store.validate_partner_code(conn, user_id, data.code)
                except promo_store.PromoError as e:
                    return {"status": "error", "reason": e.code, "msg": e.msg, **e.extra}
                # Защита от дурака (окт-2026). Чистая eligible_bonus_for_extend = активные
                # (expires NULL/будущее) НЕ на паузе бонусные (пауза = конвертированная
                # платная → промо её бесплатно не воскрешает). Отдаём СПИСОК — решает фронт:
                #   0 (devices=[]) → сразу новое (выбор ОС);
                #   ≥1 → вопрос «Создать новую / Продлить существующую»; продлить → 1:
                #        подтверждение, 2+: выбор какую + подтверждение.
                # Создание/продление — только через partner_confirm (с валидацией eligibility).
                devs = await conn.fetch(
                    "SELECT id, device_short, name, expires_at, is_paused, created_at "
                    "FROM devices WHERE user_id = $1 AND COALESCE(is_bonus, FALSE) = TRUE "
                    "ORDER BY created_at ASC",
                    user_id,
                )
                eligible = promo_store.eligible_bonus_for_extend(devs)
                return {"status": "choose_partner", "days": info["days"], "code": info["code"],
                        "devices": _promo_eligible_payload(eligible),
                        "msg": f"Промокод даёт {info['days']} дн. подписки."}
            # Подарочный код (Feature E): фикс. дата окончания, без реферала. Есть бонус-
            # устройство → выбор «продлить/новое» (тот же choose_partner-флоу); нет → новое.
            if await promo_store.code_kind(conn, data.code) == "gift":
                from datetime import UTC as _utc
                from datetime import datetime as _dt
                ncode = promo_store.normalize(data.code)
                grow = await conn.fetchrow(
                    "SELECT expires_at, grant_plan_id, grant_days, grant_devices, "
                    "  (max_uses IS NOT NULL AND current_uses >= max_uses) AS exhausted, "
                    "  (expires_at IS NOT NULL AND expires_at <= NOW()) AS expired "
                    "FROM promo_codes WHERE code = $1 AND kind = 'gift'", ncode)
                if not grow:
                    return {"status": "error", "reason": "invalid", "msg": "Промокод не найден."}
                if grow["expired"]:
                    return {"status": "error", "reason": "expired",
                            "msg": "Срок действия подарка истёк."}
                if grow["exhausted"]:
                    return {"status": "error", "reason": "exhausted",
                            "msg": "Все активации промокода уже использованы."}
                _until = grow["expires_at"]
                _ua = _until if getattr(_until, "tzinfo", None) else _until.replace(tzinfo=_utc)
                gdays = grow["grant_days"] or max(1, (_ua - utc_now()).days)
                # Защита от дурака (как партнёрский): отдаём СПИСОК активных бонусных, решает
                # фронт. 0 → новое; ≥1 → вопрос «Новая/Продлить»; продлить → 1: подтверждение,
                # 2+: выбор + подтверждение. Чистая eligible_bonus_for_extend.
                eligible = await conn.fetch("""
                    SELECT d.id,d.device_short,d.name,s.paid_until AS expires_at,d.is_paused,d.created_at
                    FROM subscriptions s JOIN devices d ON d.id=s.device_id
                    WHERE s.user_id=$1 AND s.plan_id=$2 AND ($3::boolean OR s.paid_until<$4)
                    AND ($5::int IS NULL OR d.user_count=$5)
                    ORDER BY d.created_at
                """,user_id,grow["grant_plan_id"],bool(grow["grant_days"]),_ua,grow["grant_devices"])
                return {"status": "choose_partner", "days": gdays, "code": ncode,
                        "devices": _promo_eligible_payload(eligible),
                        "expires_at": iso_utc(_ua), "msg": "Подарочный промокод"}
            try:
                result = await promo_store.activate(conn, user_id, data.code)
            except promo_store.PromoError as e:
                return {
                    "status": "error",
                    "reason": e.code,
                    "msg": e.msg,
                    **e.extra,
                }
        return {
            "status": "ok",
            "msg": f"Промокод активирован: +{int(result['bonus_credited'])}₽ на бонусный баланс",
            "bonus_credited": result["bonus_credited"],
            "code": result["code"],
        }
    except Exception:
        log.exception("promo activate failed")
        return {"status": "error", "msg": "Внутренняя ошибка. Попробуй позже."}


@app.post("/api/promo/partner_confirm")
async def api_promo_partner_confirm(data: PartnerPromoConfirm, request: Request):
    """Партнёрка: подтверждение выдачи бонус-подписки по партнёрскому промокоду —
    'extend' (продлить device_id на N дней) или 'new' (новое устройство). Атомарно
    (реферал + подписка). Тот же rate-limit/cooldown что и обычная активация."""
    try:
        user_id = await _user_id_from_request(request, data.token)
        if not user_id:
            return {"status": "error", "msg": "Сессия истекла. Обновите страницу."}
        ip = _real_ip(request)
        rl = await ratelimit.check("promo_ip", ip)
        if not rl.allowed:
            await ratelimit.penalty("promo_ip", ip, severity="block")
            return {"status": "error", "reason": "rate_limit",
                    "msg": f"Слишком много попыток. Попробуй через {rl.retry_after} сек.",
                    "wait_seconds": rl.retry_after}
        extend_id = data.device_id if data.action == "extend" else None
        async with app.state.db.acquire() as conn:
            # Защита от дурака / security: продлить можно ТОЛЬКО свою активную НЕ на паузе
            # бонусную подписку (на паузе = платная/конвертированная — промо её бесплатно не
            # воскрешает). Закрывает прямой вызов API с чужим / неподходящим device_id
            # (раньше extend_id уходил в activate_* без проверки принадлежности и годности).
            kind = await promo_store.code_kind(conn, data.code)
            if extend_id is not None and kind != "gift":
                _ok = await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM devices WHERE id = $1 AND user_id = $2 "
                    "AND COALESCE(is_bonus, FALSE) = TRUE "
                    "AND COALESCE(is_paused, FALSE) = FALSE "
                    "AND (expires_at IS NULL OR expires_at > NOW()))", extend_id, user_id)
                if not _ok:
                    return {"status": "error", "reason": "ineligible",
                            "msg": "Эту подписку нельзя продлить промокодом (на паузе/истекла)."}
            try:
                if kind == "gift":
                    res = await promo_store.activate_gift_code(
                        conn, user_id, data.code, os=data.os, extend_device_id=extend_id)
                else:
                    res = await promo_store.activate_partner_code(
                        conn, user_id, data.code, os=data.os, extend_device_id=extend_id)
            except promo_store.PromoError as e:
                return {"status": "error", "reason": e.code, "msg": e.msg, **e.extra}
        if res.get("extended"):
            msg = f"Подписка продлена на {res['days']} дн."
        else:
            msg = f"Бонусная подписка на {res['days']} дн. добавлена."
        return {"status": "ok", "partner": True, "days": res["days"],
                "device_id": res["device_id"], "extended": bool(res.get("extended")),
                "msg": msg}
    except Exception:
        log.exception("promo partner_confirm failed")
        return {"status": "error", "msg": "Внутренняя ошибка. Попробуй позже."}


@app.get("/payment/success", response_class=HTMLResponse)
async def payment_success():
    return HTMLResponse(_doc_page(
        title="Платёж принят",
        body=(
            "<p class='mb-4'>✅ Платёж в обработке. Баланс пополнится в течение "
            "нескольких минут после подтверждения банком.</p>"
            "<p><a href='/' class='text-blue-400 hover:underline'>На главную</a></p>"
        ),
    ))


@app.get("/payment/failed", response_class=HTMLResponse)
async def payment_failed():
    return HTMLResponse(_doc_page(
        title="Платёж не прошёл",
        body=(
            "<p class='mb-4'>❌ Платёж не был завершён. Попробуйте ещё раз "
            "или свяжитесь с поддержкой.</p>"
            "<p><a href='/' class='text-blue-400 hover:underline'>На главную</a></p>"
        ),
    ))


@app.post("/api/device/rename")
async def rename_device(data: DeviceManage, request: Request):
    try:
        user_id = await _user_id_from_request(request, data.token)
        if user_id:
            async with app.state.db.acquire() as conn:
                await device_service.rename_device(conn, user_id, data.device_id, data.new_name)
        return {"status": "ok"}
    except Exception as e:
        log.exception("rename_device failed")
        return {"status": "error", "msg": str(e)}


@app.get("/api/transaction/{txn_id}/items")
async def api_transaction_items(request: Request, txn_id: int):
    """Разбивка суммы списания по устройствам (для carto «Списание за день»
    в ЛК). Возвращает `{items: [...]}` где каждый item — {device_short,
    device_name, plan_name, price_per_day}. Возвращает 404 если транзакция
    не принадлежит юзеру (кросс-юзер разведка не нужна).

    Auth — тот же cookie session, что в /api/history. Транзакция должна
    существовать и user_id совпадать с сессией, иначе 404 без разведки
    существования."""
    user_id = await auth.read_session(request)
    if not user_id:
        return JSONResponse({"status": "error", "msg": "unauthorized"}, status_code=401)
    async with app.state.db.acquire() as conn:
        owner = await conn.fetchval(
            "SELECT user_id FROM transactions WHERE id = $1", int(txn_id),
        )
        if owner != user_id:
            return JSONResponse({"status": "error", "msg": "not found"}, status_code=404)
        rows = await conn.fetch(
            """SELECT device_short, device_name, plan_name,
                      price_per_day::float8 AS price_per_day
                 FROM transaction_items
                WHERE transaction_id = $1
                ORDER BY id ASC""",
            int(txn_id),
        )
    return {"status": "ok", "items": [dict(r) for r in rows]}


@app.get("/api/history")
async def api_history(request: Request, filter: str = "all",
                     offset: int = 0, limit: int = 100):
    """Догрузка истории транзакций пачками для infinite scroll в ЛК.

    Клиент вызывает при открытии таба и когда скролл близко к концу списка.
    filter: `all` | `transactions` | `topups` | `actions`. Пагинация по
    (limit, offset). Возвращает `{items: [...], has_more: bool}`. Auth —
    cookie session (тот же что в `_user_id_from_request`).

    ORDER BY created_at DESC + LIMIT/OFFSET простая, стабильности при
    вставке новой транзакции между запросами не гарантирует — но /sub-
    подписка меняется в основном раз в день (списание в 00:00), а не за
    время скролла; тестами такой edge case не оправдан."""
    user_id = await auth.read_session(request)
    if not user_id:
        return JSONResponse({"status": "error", "msg": "unauthorized"}, status_code=401)

    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    where_extra = {
        "all":          "",
        "transactions": "AND type IN ('income','expense')",
        "topups":       "AND type = 'income'",
        "actions":      "AND type = 'action'",
    }.get(filter, "")

    sql = f"""
        WITH t AS (
            SELECT id, type,
                   REGEXP_REPLACE(title, ' [A-Z0-9]{{4}}$', '') AS title,
                   description,
                   amount,
                   created_at
            FROM transactions
            WHERE user_id = $1 {where_extra}
        )
        SELECT id, type, title, description AS "desc", amount,
               created_at
            FROM t ORDER BY created_at DESC, id DESC
        LIMIT $2 OFFSET $3
    """
    async with app.state.db.acquire() as conn:
        rows = await conn.fetch(sql, user_id, limit + 1, offset)
        items = [dict(r) for r in rows[:limit]]
        await _attach_tx_items(conn, items)
    has_more = len(rows) > limit
    return {"status": "ok", "items": items, "has_more": has_more}


@app.get("/api/node/conn-templates")
async def node_conn_templates(request: Request):
    """Мастер отдаёт ноде ВКЛючённые шаблоны подключений (эпик шаблонов). Авторизация —
    DEPLOY-ТОКЕН ноды (как node-notify: жива директория раздачи <APPAZ_DEPLOY_DIR>/<token>
    → ок, удалена → 403). Гейт NODE_TEMPLATES_SERVE_ENABLED (деф. False → 404). Отдаёт
    [{id, name, inbound_json}] — apply-templates.sh на ноде создаёт из них инбаунды через
    3x-ui API. Секрета в ответе нет (спеки инбаундов), но токен-гейт всё равно обязателен."""
    if not config.NODE_TEMPLATES_SERVE_ENABLED:
        return JSONResponse({"status": "error", "msg": "disabled"}, status_code=404)
    import os
    token = (request.query_params.get("token") or "").strip()
    if not token or not token.isalnum():
        return JSONResponse({"status": "error", "msg": "bad_token"}, status_code=400)
    token_dir = os.path.join(config.APPAZ_DEPLOY_DIR, os.path.basename(token))
    if not os.path.isdir(token_dir):
        log.warning("node-templates reject tok=%s… reason=revoked (no dir)", token[:8])
        return JSONResponse({"status": "error", "msg": "revoked"}, status_code=403)
    async with app.state.db.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, name, inbound_json FROM connection_templates "
            "WHERE enabled AND NOT is_fallback ORDER BY sort_order, id")
    items = [{"id": int(r["id"]), "name": r["name"] or "", "inbound_json": r["inbound_json"] or ""}
             for r in rows]
    return {"status": "ok", "templates": items}


@app.get("/api/node/egress-pubkey")
async def node_egress_pubkey(request: Request):
    """Мастер отдаёт БЕКУ строку authorized_keys egress-ключа (бек ставит её сам на бутстрапе
    — БЕЗ ручной вставки). Ключ ДЕРИВИТСЯ из SERVERS_FERNET_KEY (stores/egress_key), в ответе
    ТОЛЬКО ПУБЛИЧНЫЙ материал (приватный мастер кладёт на exit'ы, не на бек). Авторизация —
    деплой-токен (как conn-templates), гейт NODE_ENROLL_ENABLED (деф. False → 404)."""
    if not config.NODE_ENROLL_ENABLED:
        return JSONResponse({"status": "error", "msg": "disabled"}, status_code=404)
    if not _node_deploy_token_ok(request.query_params.get("token")):
        return JSONResponse({"status": "error", "msg": "bad_token"}, status_code=401)
    from stores import egress_key as egk
    line = egk.bek_authorized_line(config.SERVERS_FERNET_KEY)
    if not line:
        return JSONResponse({"status": "error", "msg": "SERVERS_FERNET_KEY пуст"}, status_code=500)
    return {"status": "ok", "bek_line": line,
            "pubkey": egk.egress_public_openssh(config.SERVERS_FERNET_KEY)}


def _node_deploy_token_ok(token) -> bool:
    """Деплой-токен ноды валиден, пока жива его директория раздачи (revoke = rm dir) —
    тот же гейт, что node-notify/conn-templates. token строго hex/alnum (анти-traversal)."""
    import os
    tok = str(token or "").strip()
    if not tok or not tok.isalnum():
        return False
    return os.path.isdir(os.path.join(config.APPAZ_DEPLOY_DIR, os.path.basename(tok)))


async def _token_ticket_ok(request: Request, token: str) -> bool:
    """Гейт поднятия ноды по ПАРОЛЮ ТОКЕНА. True, если: фича выключена (kill-switch) ИЛИ у
    токена нет пароля ИЛИ заголовок X-Token-Ticket валиден (HMAC `make_ticket`). Тикет нода
    получает из POST /api/node/token-auth, введя пароль. Проверка дешёвая (HMAC, без bcrypt)."""
    if not config.NODE_TOKEN_PASSWORD_ENABLED:
        return True
    from stores import node_token_auth, node_tokens
    async with app.state.db.acquire() as conn:
        pw_hash = await node_tokens.get_password_hash(conn, token)
    if not pw_hash:
        return True                                   # у токена нет пароля → тикет не нужен
    ticket = request.headers.get("x-token-ticket", "")
    return node_token_auth.verify_ticket(
        config.ADMIN_SECRET, token, ticket, now=int(time.time()))


@app.post("/api/node/token-auth")
async def node_token_auth(request: Request):
    """Проверка ПАРОЛЯ токена при поднятии ноды. bootstrap POST'ит {token, password}:
      • фича off / у токена нет пароля → 200 {ok:true, ticket:""} (нода продолжает);
      • пароль не передан, но у токена он есть → 401 {password_required:true} (спросить);
      • верный пароль → 200 {ok:true, ticket} (нода шлёт его в enroll заголовком);
      • неверный → 403; неизвестный токен → 404. Анти-брутфорс — Redis-лимит на токен."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "bad_json"}, status_code=400)
    token = str(body.get("token") or "").strip().lower()
    if not _node_deploy_token_ok(token):
        return JSONResponse({"ok": False, "msg": "unknown_token"}, status_code=404)
    installing = body.get("install") is True
    if not config.NODE_TOKEN_PASSWORD_ENABLED and not installing:
        return {"ok": True, "ticket": ""}
    from stores import node_token_auth, node_tokens
    async with app.state.db.acquire() as conn:
        pw_hash = await node_tokens.get_password_hash(conn, token)
    if not pw_hash:
        return {"ok": True, "ticket": ""}             # токен без пароля — гейта нет
    password = str(body.get("password") or "")
    if not password:
        return JSONResponse({"ok": False, "password_required": True}, status_code=401)
    # Рейт-лимит на токен (анти-брутфорс). Redis-сбой → fail-open (bcrypt сам тормозит).
    try:
        r = await redis_store.get_redis()
        rl_key = f"nodetok:auth:rl:{token}"
        cnt = await r.incr(rl_key)
        if cnt == 1:
            await r.expire(rl_key, 3600)
        if cnt > 30:
            return JSONResponse({"ok": False, "msg": "rate_limited"}, status_code=429)
    except Exception:
        log.warning("token-auth rate-limit check failed (redis)")
    if not await asyncio.to_thread(node_token_auth.check_password, password, pw_hash):
        log.warning("token-auth bad password")
        return JSONResponse({"ok": False, "msg": "bad_password"}, status_code=403)
    ticket = node_token_auth.make_ticket(config.ADMIN_SECRET, token, now=int(time.time()))
    log.info("token-auth ok")
    result = {"ok": True, "ticket": ticket, "ttl": node_token_auth.TICKET_TTL_SEC}
    if installing:
        from stores import node_presets
        try:
            async with app.state.db.acquire() as conn:
                result["grant"] = await node_presets.password_grant(
                    conn, token, pw_hash, request.headers.get("x-real-ip", ""))
        except ValueError:
            return JSONResponse({"ok": False, "msg": "invalid_source"}, status_code=403)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


def _pw_confirm_page(title: str, msg: str) -> str:
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport "
            f"content='width=device-width,initial-scale=1'>"
            f"<title>{title}</title>"
            f"<body style='font-family:system-ui;background:#0f1117;color:#e6e6e6;"
            f"display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0'>"
            f"<div style='max-width:460px;padding:28px;text-align:center'>"
            f"<h2 style='margin:0 0 12px'>{title}</h2><p style='opacity:.85'>{msg}</p></div>")


@app.get("/api/node-token/pw-confirm", response_class=HTMLResponse)
async def node_token_pw_confirm(request: Request):
    """Клик по email-ссылке активирует set/reset/remove пароля токена. Публичный путь (владелец
    открывает с почты, возможно с другого IP вне админ-whitelist). Капабилити — секрет `id`."""
    confirm_id = str(request.query_params.get("id") or "")
    from stores import node_token_auth, node_tokens
    try:
        async with app.state.db.acquire() as conn:
            await node_tokens.purge_expired_confirms(conn)
            row = await node_tokens.get_confirm(conn, confirm_id)
            ok, reason = node_token_auth.confirm_usable(row, now_epoch=time.time())
            if not ok:
                txt = {"not_found": "Ссылка недействительна.",
                       "used": "Ссылка уже была использована.",
                       "expired": "Срок действия ссылки истёк (24 часа)."}.get(
                           reason, "Ссылка недействительна.")
                return HTMLResponse(_pw_confirm_page("Ссылка недействительна", txt),
                                    status_code=400)
            token, kind, new_hash = row["token"], row["kind"], row.get("new_hash")
            await node_tokens.set_password_hash(
                conn, token, None if kind == "remove" else new_hash)
            await node_tokens.mark_confirm_used(conn, confirm_id)
    except Exception as e:  # noqa: BLE001 — не отдаём голый 500; логируем реальную причину
        log.exception("node-token pw-confirm failed id=%s…: %s", confirm_id[:8], e)
        return HTMLResponse(_pw_confirm_page(
            "Ошибка", "Не удалось применить. Попробуйте запросить ссылку заново."),
            status_code=500)
    done = {"set": "Пароль на токен установлен.",
            "reset": "Пароль токена сброшен (задан новый).",
            "remove": "Пароль с токена снят."}.get(kind, "Готово.")
    log.info("node-token pw %s confirmed tok=%s…", kind, token[:8])
    return HTMLResponse(_pw_confirm_page("Готово ✅", done))


@app.get("/api/node/server-flags")
async def node_server_flags(request: Request):
    """Список ФЛАГОВ (клиентских имён карточек) для меню выбора при поднятии ноды.
    Токен-gated (dir-gated, как conn-templates). Нода показывает номерами; выбранное →
    `display_name` карточки через enroll-exit. Данные неконфиденциальны (названия стран)."""
    if not _node_deploy_token_ok(request.query_params.get("token")):
        return JSONResponse({"status": "error", "msg": "revoked"}, status_code=403)
    from stores import server_flags
    async with app.state.db.acquire() as conn:
        flags = await server_flags.list_flags(conn)
    # emoji/code мастер считает сам (нода не делает Unicode-мат) — для префикса remark-ов и [flag-tag].
    return {"status": "ok", "flags": [
        {"id": f["id"], "label": f["label"],
         "emoji": server_flags.flag_emoji(f["label"]),
         "code": server_flags.flag_code(f["label"])} for f in flags]}


async def _enroll_sync_real_ip() -> None:
    """После enroll (нода включена / бек прикреплён) — пересобрать master-nginx real_ip из
    активных нод+беков, чтобы заход в админку через edge-прокси этой ноды не отвалился. Best-
    effort + само-гейт `MASTER_REAL_IP_AUTOSYNC_ENABLED` (off → no-op). НЕ роняет enroll."""
    try:
        from stores import master_realip
        res = await master_realip.sync_real_ip_conf(actor="enroll")
        if res.get("changed"):
            log.info("enroll real_ip autosync: %s", res.get("msg"))
    except Exception:  # noqa: BLE001 — real_ip не критичен для самого enroll
        log.warning("enroll: real_ip autosync failed", exc_info=True)


@app.post("/api/node/enroll-exit")
async def node_enroll_exit(request: Request):
    """Саморегистрация EXIT-ноды на мастере: создать НОВУЮ карточку (mode=new) ИЛИ изменить
    существующую (mode=edit, card_id) панель-кредами С САМОЙ НОДЫ (host/port/base_path/
    api_token/ssh_port). Новая создаётся is_active=FALSE (владелец дозаполнит пулы/тариф).
    Если у карточки привязан бек — перезаводим IPIP-туннель (IP exit мог смениться). Авторизация —
    деплой-токен (dir-gated) + гейт NODE_ENROLL_ENABLED (деф. False → 404). api_token шифруется."""
    if not config.NODE_ENROLL_ENABLED:
        return JSONResponse({"status": "error", "msg": "disabled"}, status_code=404)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "msg": "bad_json"}, status_code=400)
    if not _node_deploy_token_ok(body.get("token")):
        return JSONResponse({"status": "error", "msg": "revoked"}, status_code=403)
    if not await _token_ticket_ok(request, str(body.get("token") or "").strip().lower()):
        return JSONResponse({"status": "error", "msg": "token_locked"}, status_code=403)
    from stores import node_enroll
    ok, err, clean = node_enroll.parse_enroll_exit(body)
    if not ok:
        return JSONResponse({"status": "error", "msg": err}, status_code=400)
    from core import security_utils
    safe, reason = security_utils.is_safe_external_host(clean["host"])
    if not safe:
        return JSONResponse({"status": "error", "msg": f"host отклонён: {reason}"}, status_code=400)
    from stores import panel_access, server_flags, server_store as _ss
    panel = None
    if "panel_password" in clean:
        try:
            panel = panel_access.prepare(clean)
        except ValueError:
            return JSONResponse({"status": "error", "msg": "invalid_panel_address"}, status_code=400)
        except RuntimeError:
            return JSONResponse({"status": "error", "msg": "panel_encryption_unavailable"}, status_code=503)
    async with app.state.db.acquire() as conn, conn.transaction():
        # Флаг (клиентское имя) резолвим по НОМЕРУ из управляемого списка мастера — строго
        # из server_flags (нода прислать произвольный текст display_name не может).
        _dn = ""
        if clean["flag_choice"]:
            _dn = server_flags.pick_flag(
                await server_flags.list_flags(conn), clean["flag_choice"]) or ""
        _exit_addr_changed = False
        if clean["mode"] == "edit":
            _old = await conn.fetchrow(
                "SELECT host, client_host FROM servers WHERE id=$1", clean["card_id"])
            if not _old:
                return JSONResponse({"status": "error", "msg": "card_not_found"}, status_code=404)
            await _ss.enroll_update_connection(
                conn, clean["card_id"], host=clean["host"], port=clean["port"],
                base_path=clean["base_path"], login=clean["login"],
                api_token=clean["api_token"], ssh_port=clean["ssh_port"],
                name=clean["name"], display_name=_dn, client_host=clean.get("client_host") or "")
            card_id = clean["card_id"]
            # Адрес exit'а (client_host, иначе host) = serverName в to-exit-<id> на origin'ах.
            # Сменился → пере-связать exit на origin'ах (иначе origin держит старый адрес).
            _old_dom = (str(_old["client_host"] or "").strip() or str(_old["host"] or "").strip())
            _new_dom = ((clean.get("client_host") or "").strip() or clean["host"])
            _exit_addr_changed = bool(_old_dom and _new_dom and _old_dom != _new_dom)
        else:
            # display_name — выбранный при поднятии ФЛАГ (клиентское имя); нет флага →
            # fallback на техническое имя (hostname), чтобы карточка не была безымянной.
            card_id = await _ss.add_server(conn, {
                "name": clean["name"],
                "display_name": _dn or clean["name"],
                "host": clean["host"], "client_host": clean.get("client_host") or "",
                "port": clean["port"], "base_path": clean["base_path"], "login": clean["login"],
                "api_token": clean["api_token"], "ssh_port": clean["ssh_port"],
                "is_active": False,
            })
        if panel:
            await panel_access.save(conn, card_id, panel)
        bek_host = await conn.fetchval("SELECT bek_host FROM servers WHERE id=$1", card_id)
        # Доп-IP карточки (domain_pool): снести протухшие от прошлого владельца + добавить
        # РЕАЛЬНЫЕ публичные IP ЭТОЙ ноды (минус главный host и bek). Пустой список → только чистка.
        _extra = node_enroll.public_extra_ips(
            clean.get("extra_ips_raw") or "", exclude=(clean["host"], (bek_host or "")))
        from stores import domain_store as _ds
        _n_ip = await _ds.replace_server_ips(conn, card_id, _extra)
    await _ss.invalidate_servers()
    await _enroll_sync_real_ip()                        # нода (включена) → доверенные прокси
    # Сменился адрес exit'а → в ФОНЕ пере-связать его на origin'ах (force_repoint — без завязки
    # на to_exit_addrs, работает и со старым агентом origin). Fire-and-forget, само-гейт SSH.
    if _exit_addr_changed:
        import asyncio as _aio
        from stores import node_orchestrator as _no
        _aio.create_task(_no.repoint_exit_on_all_origins(card_id))
        log.info("enroll-exit: exit #%s адрес сменился → фоновая пере-связка origin'ов", card_id)
    egress = None
    if (bek_host or "").strip():
        from stores import node_orchestrator
        egress = await node_orchestrator.push_egress_back(
            card_id, dry_run=not config.EGRESS_BACK_ENABLED)
    log.info("node enroll-exit mode=%s card=%s host=%s client_host=%s extra_ips=%s",
             clean["mode"], card_id, clean["host"], clean.get("client_host") or "-", _n_ip)
    return {"status": "ok", "card_id": int(card_id), "mode": clean["mode"],
            "egress": egress, "extra_ips": _n_ip}


@app.post("/api/node/enroll-bek")
async def node_enroll_bek(request: Request):
    """Саморегистрация БЕКА: прикрепить бек (egress-шлюз) к карточке exit по card_id — записать
    bek_host/bek_ssh_port в поля карточки и поднять IPIP-туннель (dry, если EGRESS_BACK_ENABLED
    off). Авторизация — деплой-токен (dir-gated) + NODE_ENROLL_ENABLED (деф. False → 404)."""
    if not config.NODE_ENROLL_ENABLED:
        return JSONResponse({"status": "error", "msg": "disabled"}, status_code=404)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "msg": "bad_json"}, status_code=400)
    if not _node_deploy_token_ok(body.get("token")):
        return JSONResponse({"status": "error", "msg": "revoked"}, status_code=403)
    if not await _token_ticket_ok(request, str(body.get("token") or "").strip().lower()):
        return JSONResponse({"status": "error", "msg": "token_locked"}, status_code=403)
    from stores import node_enroll
    ok, err, clean = node_enroll.parse_enroll_bek(body)
    if not ok:
        return JSONResponse({"status": "error", "msg": err}, status_code=400)
    from core import security_utils
    safe, reason = security_utils.is_safe_external_host(clean["bek_host"])
    if not safe:
        return JSONResponse({"status": "error", "msg": f"bek_host отклонён: {reason}"}, status_code=400)
    from stores import server_store as _ss
    async with app.state.db.acquire() as conn:
        if not await conn.fetchval("SELECT 1 FROM servers WHERE id=$1", clean["card_id"]):
            return JSONResponse({"status": "error", "msg": "card_not_found"}, status_code=404)
        await conn.execute(
            "UPDATE servers SET bek_host=$1, bek_ssh_port=$2, "
            "bek_name=COALESCE(NULLIF($3,''), bek_name) WHERE id=$4",
            clean["bek_host"], clean["bek_ssh_port"], clean.get("bek_name") or "",
            clean["card_id"])
    await _ss.invalidate_servers()
    await _enroll_sync_real_ip()                        # бек прикреплён → его IP в доверенные прокси
    from stores import node_orchestrator
    egress = await node_orchestrator.push_egress_back(
        clean["card_id"], bek_host=clean["bek_host"], bek_ssh_port=clean["bek_ssh_port"],
        dry_run=not config.EGRESS_BACK_ENABLED)
    if config.EGRESS_BACK_ENABLED and (egress or {}).get("ok"):
        async with app.state.db.acquire() as conn:
            await conn.execute("UPDATE servers SET bek_up_at=NOW() WHERE id=$1", clean["card_id"])
    log.info("node enroll-bek card=%s bek=%s", clean["card_id"], clean["bek_host"])
    return {"status": "ok", "card_id": clean["card_id"], "egress": egress}


# ════════════════ Реле TG-уведомлений для нод (appaz-vpn bridge) ════════════════
# Bridge-нода (CDN-origin в РФ) без доступа к api.telegram.org шлёт TG через мастер:
# POST /api/node-notify → мастер форвардит в Telegram своим PROXY_URL
# (get_external_client проксирует api.telegram.org). Авторизация — DEPLOY-ТОКЕН ноды:
# пока жива директория раздачи <APPAZ_DEPLOY_DIR>/<token>, реле работает; удалил её
# (`rm -rf <APPAZ_DEPLOY_DIR>/<token>`, revoke) → 403. Мастер-гейт
# APPAZ_NOTIFY_RELAY_ENABLED (деф. False) → 404. Рейт-лимит на токен/час (Redis).
# Валидация полей — чистая stores/node_notify (тест=бой). Секреты не логируем.
_TG_API_BASE = "https://api.telegram.org"


def _node_notify_err(msg: str, code: int) -> JSONResponse:
    return JSONResponse({"status": "error", "msg": msg}, status_code=code)


@app.post("/api/node-notify")
async def node_notify_relay(request: Request):
    """Реле TG для нод appaz-vpn (bridge). Тело — application/x-www-form-urlencoded:
    token, bot_token, chat_id, text, [parse_mode]. Секреты (bot_token/chat_id/text)
    НЕ логируем — только префикс токена, reason и исход."""
    if not config.APPAZ_NOTIFY_RELAY_ENABLED:
        return _node_notify_err("disabled", 404)

    import os
    from urllib.parse import parse_qs
    from stores import node_notify

    # Тело парсим вручную (urlencoded) — без зависимости python-multipart.
    try:
        raw = await request.body()
        data = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
    except Exception:
        return _node_notify_err("bad_request", 400)

    def _first(key: str) -> str:
        v = data.get(key) or [""]
        return v[0] if v else ""

    token = _first("token")
    bot_token = _first("bot_token")
    ok, reason, clean = node_notify.validate_relay_request(
        token, bot_token, _first("chat_id"), _first("text"), _first("parse_mode"))
    tok_pref = (token or "")[:8]
    if not ok:
        log.warning("node-notify reject tok=%s… reason=%s", tok_pref, reason)
        return _node_notify_err(reason, 400)

    # Реальный гейт авторизации: директория раздачи токена должна существовать.
    # Токен уже hex (анти-traversal); basename — вторая страховка.
    token_dir = os.path.join(config.APPAZ_DEPLOY_DIR, os.path.basename(token))
    if not os.path.isdir(token_dir):
        log.warning("node-notify reject tok=%s… reason=revoked (no dir)", tok_pref)
        return _node_notify_err("revoked", 403)

    # Рейт-лимит на токен (анти-абуз, если токен утёк до revoke). Redis-сбой —
    # fail-open по рейту (токен-гейт и формат уже прошли), доставку не роняем.
    limit = config.APPAZ_NOTIFY_RATE_PER_HOUR
    try:
        r = await redis_store.get_redis()
        rl_key = f"appaz:notify:rl:{token}"
        cnt = await r.incr(rl_key)
        if cnt == 1:
            await r.expire(rl_key, 3600)
        if limit > 0 and cnt > limit:
            log.warning("node-notify reject tok=%s… reason=rate (%s/%s)",
                        tok_pref, cnt, limit)
            return _node_notify_err("rate_limited", 429)
    except Exception:
        log.warning("node-notify rate-limit check failed (redis) tok=%s…", tok_pref)

    # Форвард в Telegram через master-прокси (get_external_client).
    payload = {"chat_id": clean["chat_id"], "text": clean["text"]}
    if clean.get("parse_mode"):
        payload["parse_mode"] = clean["parse_mode"]
    try:
        from core import http_client
        client = await http_client.get_external_client("install-log")
        resp = await client.post(
            f"{_TG_API_BASE}/bot{bot_token}/sendMessage",
            data=payload, timeout=15.0)
    except Exception as e:
        log.warning("node-notify forward failed tok=%s… err=%s",
                    tok_pref, type(e).__name__)
        return _node_notify_err("upstream_unreachable", 502)

    if resp.status_code == 200:
        log.info("node-notify ok tok=%s…", tok_pref)
        return {"status": "ok"}
    log.warning("node-notify tg_error tok=%s… http=%s", tok_pref, resp.status_code)
    return _node_notify_err("tg_error", 502)


# ════════════════ Поддержка: веб-livechat (Ф2) ════════════════
# Виджет на сайте/в ЛК ↔ форум-топик владельца через Redis-реле бота:
#   web → publish `support.to_forum` → бот постит в топик;
#   ответ владельца в топике → бот → publish `support.web_reply:<thread>` → SSE.
# Мастер-гейт SUPPORT_WEB_ENABLED (деф. False) → все /api/support/* отвечают 404.
_SUPPORT_SESS_COOKIE = "siha_sup"              # кука веб-сессии поддержки (анон+SSE)
# Имена Redis-каналов — из support_store (единый источник, чтобы бот и web
# подписывались/публиковали в одни и те же каналы).
_SUPPORT_TO_FORUM_CHANNEL = support_store.TO_FORUM_CHANNEL


def _support_web_reply_channel(thread_id: int) -> str:
    return support_store.web_reply_channel(thread_id)


class SupportOpen(BaseModel):
    name: str = ""
    contact: str = ""
    turnstile_token: str = ""
    captcha_token: str = ""
    captcha_answer: str = ""


class SupportMessage(BaseModel):
    text: str = ""


def _support_disabled() -> JSONResponse:
    return JSONResponse({"status": "error", "msg": "disabled"}, status_code=404)


def _support_set_cookie(response: Response, web_session: str) -> None:
    """Кука веб-сессии поддержки: httponly, те же SameSite/Secure что у сессии ЛК
    (чтобы работало во встроенном iframe Telegram). TTL — 30 дней."""
    response.set_cookie(
        _SUPPORT_SESS_COOKIE, web_session,
        httponly=True, samesite=_session_samesite(), path="/",
        max_age=30 * 86400,
        secure=config.CABINET_BASE_URL.startswith("https"),
    )


async def _support_publish_to_forum(thread_id: int, text: str, header: str = "",
                                    *, kind: str = "") -> None:
    """web → бот: постинг в топик форума. header (!= '') — для создания топика
    (первая строка «кто это»); бот создаёт топик лениво, если его ещё нет.
    kind='note' — СЛУЖЕБНАЯ заметка владельцу в топик (БЕЗ эха клиенту и без
    маршрутизации в сессию), напр. пометка о слиянии дубль-тредов."""
    try:
        r = await redis_store.get_redis()
        payload = {"thread_id": int(thread_id), "text": text or "", "header": header or ""}
        if kind:
            payload["kind"] = kind
        await r.publish(_SUPPORT_TO_FORUM_CHANNEL, json.dumps(payload, ensure_ascii=False))
    except Exception as e:                                  # noqa: BLE001
        log.warning("support publish to_forum fail (thread=%s): %s", thread_id, e)


async def _support_resolve_thread(request: Request):
    """(thread|None, uid|None, web_session) по сессии ЛК / куке поддержки.

    ⚠️ Приватность (фикс утечки окт-2026). Залогиненный резолвится ТОЛЬКО по
    user_id (identity), аноним — ТОЛЬКО по web_session-куке браузера; эти два
    резолва НЕ смешиваются. РАНЬШЕ при промахе по user_id был фолбэк на куку —
    и анонимный тред прилипал к тому, кто залогинился на том же (часто ОБЩЕМ)
    браузере следом: его контент (видео/сообщения) утекал постороннему, а ответ
    уходил в чужой топик, а не в новый по ЛК. Теперь `web_session_applies(uid)`
    (== uid is None) гейтит `by_web`, а `find_open_thread_by_web_session` отдаёт
    только `user_id IS NULL` → by_user и by_web взаимоисключающи.
    Цена: СВОЙ до-логиновый анонимный разговор залогинившийся в виджете больше не
    видит (orphan-тред по куке) — осознанный размен, анонимный контент не должен
    втекать в аккаунт. Легитимный веб+TG одной личности и так идёт по user_id
    (TG-тред несёт user_id у зарегистрированного) — меж-ключевое слияние тут не
    нужно. Кука поддержки сбрасывается при логине/логауте (`_clear_support_cookie`)."""
    uid = await _user_id_from_request(request)
    ws = (request.cookies.get(_SUPPORT_SESS_COOKIE) or "").strip()
    async with app.state.db.acquire() as conn:
        by_user = await support_store.find_open_thread_by_user(conn, uid) if uid else None
        # web_session-резолв ТОЛЬКО для анонима (фикс утечки, см. docstring).
        by_web = (await support_store.find_open_thread_by_web_session(conn, ws)) \
            if (ws and support_store.web_session_applies(uid)) else None
        if by_user:
            thread = by_user
            if ws and not thread.get("web_session"):   # кука того же залогиненного → его тред
                await support_store.attach_web_session(conn, thread["id"], ws)
                thread["web_session"] = ws
        elif by_web:
            thread = by_web     # аноним по куке (user_id IS NULL гарантирован запросом)
        else:
            thread = None
    return thread, uid, ws


@app.post("/api/support/open")
async def api_support_open(data: SupportOpen, request: Request, response: Response):
    """Открыть (или вернуть существующий) веб-тред поддержки. Залогиненный — без
    капчи, имя/контакт из профиля, тред сливается с его TG-тредом (по user_id).
    Аноним — имя+контакт+Turnstile + строгий IP-rate-limit (анти-плодёж топиков)."""
    if not config.SUPPORT_WEB_ENABLED:
        return _support_disabled()
    if not config.SUPPORT_FORUM_CHAT_ID:
        return {"status": "error", "msg": "Поддержка временно недоступна."}
    # Идемпотентно: уже есть открытый тред → вернуть его. Резолв приватный —
    # залогиненный по user_id, аноним по web_session-куке (не смешиваются, фикс
    # утечки окт-2026) — единый путь резолва для open/message/history/stream.
    existing, uid, ws = await _support_resolve_thread(request)
    if existing:
        if not ws:
            ws = support_store.new_web_session()
            async with app.state.db.acquire() as conn:
                if not existing.get("web_session"):
                    await support_store.attach_web_session(conn, existing["id"], ws)
                    existing["web_session"] = ws
        _support_set_cookie(response, ws)
        return {"status": "ok", "thread_id": existing["id"], "resumed": True}

    # Новый тред.
    async with app.state.db.acquire() as conn:
        profile = None
        name, contact = "", ""
        if uid:
            prof = await conn.fetchrow(
                """SELECT user_short, username, full_name,
                          (COALESCE(balance_main,0)+COALESCE(balance_bonus,0))::float8 AS balance
                     FROM users WHERE user_id = $1""", int(uid))
            profile = dict(prof) if prof else None
            name = support_store.display_name(
                (profile or {}).get("full_name"), (profile or {}).get("username"),
                (profile or {}).get("user_short"), None)
        else:
            ip = _real_ip(request)
            rl = await ratelimit.check("support_web_open_ip", ip)
            if not rl.allowed:
                await ratelimit.penalty("support_web_open_ip", ip, severity="block")
                metrics.rate_limited_total.labels(endpoint="support_web_open_ip").inc()
                return {"status": "error",
                        "msg": f"Слишком много обращений с этого адреса. "
                               f"Попробуйте через {rl.retry_after} сек."}
            ok, cmsg = await captcha.verify_any(
                turnstile_token=data.turnstile_token, math_token=data.captcha_token,
                math_answer=data.captcha_answer, remote_ip=ip)
            if not ok:
                return {"status": "error", "msg": cmsg}
            ok2, name, contact, err = support_store.clean_web_intro(data.name, data.contact)
            if not ok2:
                return {"status": "error", "msg": err}

        if not ws:
            ws = support_store.new_web_session()
        try:
            thread = await support_store.create_thread(
                conn, tg_user_id=None, user_id=uid, web_session=ws,
                person_kind="web", forum_chat_id=config.SUPPORT_FORUM_CHAT_ID,
                title=name or "Клиент")
        except UniqueViolationError:
            # Гонка двойного open — перечитать и вернуть.
            thread = (await support_store.find_open_thread_by_user(conn, uid)) if uid \
                else await support_store.find_open_thread_by_web_session(conn, ws)
            if not thread:
                return {"status": "error", "msg": "Не удалось открыть чат. Повторите."}
            _support_set_cookie(response, ws)
            return {"status": "ok", "thread_id": thread["id"], "resumed": True}

    header = support_store.web_intro_header(name, contact, profile)
    await _support_publish_to_forum(thread["id"], "", header=header)   # создаст топик
    _support_set_cookie(response, ws)
    return {"status": "ok", "thread_id": thread["id"]}


@app.post("/api/support/message")
async def api_support_message(data: SupportMessage, request: Request):
    if not config.SUPPORT_WEB_ENABLED:
        return _support_disabled()
    thread, uid, ws = await _support_resolve_thread(request)
    if not thread:
        return {"status": "error", "msg": "Чат не открыт.", "need_open": True}
    subject = f"u{uid}" if uid else f"w{ws}"
    rl = await ratelimit.check("support_web_msg", subject)
    if not rl.allowed:
        await ratelimit.penalty("support_web_msg", subject, severity="block")
        metrics.rate_limited_total.labels(endpoint="support_web_msg").inc()
        return {"status": "error", "msg": f"Слишком часто — подождите {rl.retry_after}с."}
    text = support_store.web_message_cap(data.text, limit=config.SUPPORT_MSG_MAX_LEN)
    if not text:
        return {"status": "error", "msg": "Пустое сообщение."}
    async with app.state.db.acquire() as conn:
        msg = await support_store.append_message(
            conn, thread_id=thread["id"], direction="in",
            sender_role="client", channel="web", text=text)
        await support_store.touch_thread(conn, thread["id"])
    # header != '' на случай, если топик ещё не создан (open-событие потерялось,
    # бот был недоступен): бот поставит топик с минимальной шапкой из названия треда.
    header = "" if thread.get("forum_thread_id") else support_store.web_intro_header(
        thread.get("title") or "Клиент")
    await _support_publish_to_forum(thread["id"], text, header=header)
    created = msg["created_at"]
    return {"status": "ok", "message_id": msg["id"],
            "created_at": created.isoformat() if hasattr(created, "isoformat") else created}


@app.get("/api/support/history")
async def api_support_history(request: Request):
    if not config.SUPPORT_WEB_ENABLED:
        return _support_disabled()
    thread, uid, ws = await _support_resolve_thread(request)
    if not thread:
        return {"status": "ok", "thread_id": None, "messages": []}
    # Снимок «когда клиент читал в прошлый раз» — ДО stamp'а ниже (он ставит NOW()).
    # По нему виджет вставляет разделитель «непрочитано» перед первым свежим ответом.
    prev_read = thread.get("client_last_read_at")
    async with app.state.db.acquire() as conn:
        rows = await support_store.history(conn, thread["id"],
                                          config.SUPPORT_WEB_HISTORY_LIMIT)
        # Клиент открыл чат и видит сообщения = прочитал → сброс анти-спама нуджей
        # «вам ответили» + гашение колокольчика (support_bot ставит нудж заново
        # только на следующий ответ оператора ПОСЛЕ этого чтения).
        try:
            nid = await support_store.stamp_client_read(conn, thread["id"])
            if nid:
                await notifications_store.delete(conn, nid)
        except Exception as e:                              # noqa: BLE001 — не критично
            log.warning("support stamp read (web) thread=%s: %s", thread["id"], e)
    return {"status": "ok", "thread_id": thread["id"],
            "first_unread_id": support_store.first_unread_id(rows, prev_read),
            "messages": [support_store.message_public(r) for r in rows]}


async def _sse_acquire(ip: str) -> bool:
    """Счётчик одновременных SSE на IP (анти-DoS). TTL страхует от утечки при
    падении процесса. Возвращает False если лимит превышен."""
    try:
        r = await redis_store.get_redis()
        key = f"sup:sse:{ip}"
        n = await r.incr(key)
        await r.expire(key, config.SUPPORT_SSE_IDLE_SEC + 60)
        if n > config.SUPPORT_SSE_MAX_PER_IP:
            await r.decr(key)
            return False
        return True
    except Exception as e:                                  # noqa: BLE001
        log.warning("support sse acquire fail: %s", e)
        return True                                         # fail-open: не рубим чат


async def _sse_release(ip: str) -> None:
    try:
        r = await redis_store.get_redis()
        await r.decr(f"sup:sse:{ip}")
    except Exception:                                       # noqa: BLE001
        pass


@app.get("/api/support/stream")
async def api_support_stream(request: Request):
    """SSE-поток ответов владельца клиенту. Подписка на `support.web_reply:<id>`.
    Лимиты: не больше SUPPORT_SSE_MAX_PER_IP коннектов/IP + принудительный
    реконнект по SUPPORT_SSE_IDLE_SEC (EventSource переоткроет сам)."""
    if not config.SUPPORT_WEB_ENABLED:
        return _support_disabled()
    thread, uid, ws = await _support_resolve_thread(request)
    if not thread:
        return JSONResponse({"status": "error", "msg": "no thread"}, status_code=409)
    ip = _real_ip(request)
    if not await _sse_acquire(ip):
        return JSONResponse({"status": "error", "msg": "too many connections"},
                            status_code=429)
    channel = _support_web_reply_channel(thread["id"])

    async def _gen():
        client = redis_store.create_pubsub_client()
        ps = client.pubsub()
        try:
            await ps.subscribe(channel)
            yield ": ok\n\n"                                # первый байт — открыть поток
            start = time.monotonic()
            last_beat = start
            while True:
                if await request.is_disconnected():
                    break
                now = time.monotonic()
                if now - start > config.SUPPORT_SSE_IDLE_SEC:
                    yield "event: reconnect\ndata: {}\n\n"  # клиент переоткроет
                    break
                raw = await ps.get_message(timeout=1.0)
                if raw and raw.get("type") == "message":
                    yield f"data: {raw['data']}\n\n"
                    last_beat = now
                elif now - last_beat >= config.SUPPORT_SSE_HEARTBEAT_SEC:
                    last_beat = now
                    yield ": ping\n\n"                       # heartbeat (прокси не рубит)
        except asyncio.CancelledError:
            raise
        except Exception as e:                              # noqa: BLE001
            log.warning("support sse gen error: %s", e)
        finally:
            for closer in (ps, client):
                try:
                    await closer.aclose()
                except Exception:                           # noqa: BLE001
                    pass
            await _sse_release(ip)

    return StreamingResponse(_gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",      # nginx: не буферизировать SSE
        "Connection": "keep-alive",
    })


# ─────────── Веб-аплоад вложений (Ф2): хранилище = Telegram ───────────
# Клиент грузит файл сырым телом (без python-multipart) → мы валидируем тип/размер,
# кладём байты в Redis (base64, короткий TTL) и публикуем событие боту; бот шлёт
# файл в форум/оператору, получает file_id и проставляет его сообщению. Показ в
# браузере — через /api/support/file/{id} (бот-токен getFile + стрим). У нас на
# диске НИЧЕГО не хранится — только file_id (строка) в журнале.
_SUPPORT_UPLOAD_CATS = {"photo", "video", "document"}
# Безопасные inline Content-Type: ТОЛЬКО картинки/видео показываем в браузере,
# остальное — attachment (octet-stream + nosniff), чтобы прокси нельзя было
# превратить в stored-XSS (залить .html и открыть под нашим доменом).
_SUPPORT_VID_CT = {"mp4": "video/mp4", "webm": "video/webm",
                   "mov": "video/quicktime", "m4v": "video/x-m4v"}


def _support_safe_filename(name, msg_id: int) -> str:
    """Имя для Content-Disposition: без путей/кавычек/переводов строк. Пусто →
    'support-<id>'. Защита от header-инъекции в ответе прокси."""
    base = (name or "").replace("\\", "/").split("/")[-1]
    base = " ".join(str(base).split())                   # схлопнуть пробелы/переводы
    base = base.replace('"', "").replace("\r", "").replace("\n", "")[:200].strip()
    return base or f"support-{int(msg_id)}"


@app.post("/api/support/upload")
async def api_support_upload(request: Request):
    """Загрузка файла из веб-виджета. Сырое тело (Content-Type = тип файла,
    ?name=<имя>). Категория/потолок считаем СЕРВЕРНО. Хэндовер боту — base64 в
    Redis; бот отправит в Telegram и проставит file_id."""
    if not config.SUPPORT_WEB_ENABLED or not config.SUPPORT_WEB_UPLOAD_ENABLED:
        return _support_disabled()
    thread, uid, ws = await _support_resolve_thread(request)
    if not thread:
        return {"status": "error", "msg": "Чат не открыт.", "need_open": True}
    subject = f"u{uid}" if uid else f"w{ws}"
    rl = await ratelimit.check("support_web_upload", subject)
    if not rl.allowed:
        await ratelimit.penalty("support_web_upload", subject, severity="block")
        metrics.rate_limited_total.labels(endpoint="support_web_upload").inc()
        return {"status": "error", "msg": f"Слишком часто — подождите {rl.retry_after}с."}
    fname = " ".join((request.query_params.get("name") or "").split())[:200]
    mime = (request.headers.get("content-type") or "").split(";")[0].strip()
    category = support_store.upload_category(mime, fname)
    if category not in _SUPPORT_UPLOAD_CATS:
        return {"status": "error",
                "msg": "Тип файла не поддерживается (картинки, видео, логи/текст, PDF)."}
    cap = support_store.upload_cap_bytes(
        category, image_mb=config.SUPPORT_UPLOAD_MAX_IMAGE_MB,
        file_mb=config.SUPPORT_UPLOAD_MAX_FILE_MB,
        video_mb=config.SUPPORT_UPLOAD_MAX_VIDEO_MB)
    cap_mb = cap // (1024 * 1024)
    # Ранний отсев по заявленному Content-Length (не тянем тело, если явно больше).
    try:
        clen = int(request.headers.get("content-length") or 0)
    except ValueError:
        clen = 0
    if clen and clen > cap:
        return {"status": "error", "msg": f"Файл больше лимита ({cap_mb} МБ)."}
    # Читаем тело со СТРОГИМ потолком (content-length не доверяем — рвём поток).
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > cap:
            return {"status": "error", "msg": f"Файл больше лимита ({cap_mb} МБ)."}
    if not buf:
        return {"status": "error", "msg": "Пустой файл."}
    label = support_store.web_upload_label(category, fname)
    async with app.state.db.acquire() as conn:
        msg = await support_store.append_message(
            conn, thread_id=thread["id"], direction="in", sender_role="client",
            channel="web", text=label, file_type=category,
            file_name=(fname or None), file_size=len(buf))
        await support_store.touch_thread(conn, thread["id"])
    # Хэндовер байтов боту: base64 в Redis (общий клиент decode_responses=True),
    # короткий TTL; бот прочитает, отправит в Telegram и удалит ключ.
    try:
        r = await redis_store.get_redis()
        await r.set(support_store.upload_blob_key(msg["id"]),
                    base64.b64encode(bytes(buf)).decode("ascii"),
                    ex=support_store.UPLOAD_BLOB_TTL_SEC)
        header = "" if thread.get("forum_thread_id") else support_store.web_intro_header(
            thread.get("title") or "Клиент")
        await r.publish(_SUPPORT_TO_FORUM_CHANNEL, json.dumps({
            "thread_id": int(thread["id"]), "kind": "upload", "msg_id": int(msg["id"]),
            "file_type": category, "file_name": fname or "", "label": label,
            "header": header or "",
        }, ensure_ascii=False))
    except Exception as e:                                  # noqa: BLE001
        log.warning("support upload handoff fail (msg=%s): %s", msg["id"], e)
        return {"status": "error", "msg": "Не удалось загрузить файл. Повторите."}
    created = msg["created_at"]
    return {"status": "ok", "message_id": msg["id"], "file_type": category,
            "file_name": fname or "", "file_size": len(buf),
            "created_at": created.isoformat() if hasattr(created, "isoformat") else created}


@app.get("/api/support/file/{msg_id}")
async def api_support_file(msg_id: int, request: Request):
    """Прокси вложения из Telegram в браузер: getFile(file_id) → стрим. Доступ —
    только владельцу треда сообщения. Картинки/видео — inline, остальное —
    attachment (nosniff). Требует SUPPORT_BOT_TOKEN в юните sihaweb."""
    if not config.SUPPORT_WEB_ENABLED:
        return _support_disabled()
    thread, uid, ws = await _support_resolve_thread(request)
    if not thread:
        return JSONResponse({"status": "error", "msg": "no thread"}, status_code=403)
    token = (config.SUPPORT_BOT_TOKEN or "").strip()
    if not token:
        return JSONResponse({"status": "error", "msg": "unavailable"}, status_code=503)
    async with app.state.db.acquire() as conn:
        row = await support_store.message_for_proxy(conn, int(msg_id))
    if not row or int(row["thread_id"]) != int(thread["id"]):
        return JSONResponse({"status": "error", "msg": "not found"}, status_code=404)
    file_id = row.get("file_id")
    if not file_id:                                        # бот ещё не обработал аплоад
        return JSONResponse({"status": "error", "msg": "processing"}, status_code=404)
    fname = _support_safe_filename(row.get("file_name"), int(msg_id))
    import httpx
    from core.http_client import RoutedClient
    try:
        async with RoutedClient('support',timeout=30.0) as cli:
            gf = await cli.get(f"https://api.telegram.org/bot{token}/getFile",
                               params={"file_id": file_id})
            j = gf.json()
            if not (isinstance(j, dict) and j.get("ok")):
                return JSONResponse({"status": "error", "msg": "fetch failed"},
                                    status_code=502)
            fpath = j["result"]["file_path"]
            fr = await cli.get(f"https://api.telegram.org/file/bot{token}/{fpath}")
            if fr.status_code != 200:
                return JSONResponse({"status": "error", "msg": "fetch failed"},
                                    status_code=502)
            data = fr.content
    except Exception as e:                                 # noqa: BLE001
        log.warning("support file proxy fail (msg=%s): %s", msg_id, type(e).__name__)
        return JSONResponse({"status": "error", "msg": "fetch failed"}, status_code=502)
    headers = {"X-Content-Type-Options": "nosniff",
               "Cache-Control": "private, max-age=86400"}
    ftype = row.get("file_type")
    if ftype == "photo":
        ct = "image/jpeg"                                 # send_photo у Telegram → JPEG
    elif ftype == "video":
        ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
        ct = _SUPPORT_VID_CT.get(ext, "video/mp4")
    else:                                                 # document → только скачивание
        ct = "application/octet-stream"
        headers["Content-Disposition"] = f'attachment; filename="{fname}"'
    return Response(content=data, media_type=ct, headers=headers)


async def _attach_tx_items(conn, txns: list[dict]) -> None:
    """Догрузить transaction_items для списка транзакций одним запросом и
    положить в каждую как ключ `items` (список dict). Так ЛК рендерит детали
    сразу (одно устройство — инлайн, несколько — под «Детали»), без пер-строчных
    fetch'ей. Пустой список items — если детализации нет."""
    ids = [t["id"] for t in txns if t.get("id") is not None]
    for t in txns:
        t["items"] = []
    if not ids:
        return
    # Fail-soft: детализация — не критичная фича. Любой сбой (миграция hours/
    # amount_num ещё не прогнана, кэш prepared-statement после ALTER и т.п.) НЕ
    # должен ронять кабинет/историю — просто отдаём без деталей.
    try:
        rows = await conn.fetch(
            """SELECT transaction_id, device_short, device_name, plan_name,
                      price_per_day::float8 AS price_per_day, hours,
                      amount_num::float8 AS amount
                 FROM transaction_items
                WHERE transaction_id = ANY($1::int[])
                ORDER BY id""",
            ids,
        )
    except Exception as e:
        log.warning("_attach_tx_items: не удалось загрузить детали (%s) — "
                    "отдаю историю без детализации", e)
        return
    by_txn: dict[int, list] = {}
    for r in rows:
        by_txn.setdefault(int(r["transaction_id"]), []).append({
            "device_short": r["device_short"], "device_name": r["device_name"],
            "plan_name": r["plan_name"], "price_per_day": r["price_per_day"],
            "hours": r["hours"], "amount": r["amount"],
        })
    for t in txns:
        t["items"] = by_txn.get(int(t["id"]), [])


# ─── Публичные страницы (landing + документы + тарифы) ───

# П.6-5 fix: JS-код баннера вынесен в отдельную non-format константу.
# В прошлой версии он лежал прямо в _DOC_PAGE_BASE, и .format(title=, body=)
# на строке `return {'&':'&amp;', ...}` падал с ValueError: unexpected '{' —
# format() пытался парсить фигурные скобки JS-объекта как field name.
# Держать JS вне .format()-строки — самый надёжный способ (эскейп `{{` `}}`
# раскидан по всему коду был бы неопрятным).
_ADS_BANNER_JS = """
    <script>
    // Публичные объявления (kind='ad') баннером сверху страницы.
    // Dismiss хранится в localStorage — гости не трекаются в БД.
    (function() {
      function _esc(s) {
        return (s || '').replace(/[&<>"']/g, function(c) {
          return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];
        });
      }
      function _dismissedSet() {
        try {
          var raw = localStorage.getItem('siha_dismissed_ads');
          var arr = raw ? JSON.parse(raw) : [];
          return new Set(Array.isArray(arr) ? arr.map(function(x){return +x;}) : []);
        } catch (e) { return new Set(); }
      }
      function _persistDismiss(id) {
        try {
          var s = _dismissedSet(); s.add(+id);
          localStorage.setItem('siha_dismissed_ads', JSON.stringify(Array.from(s)));
        } catch (e) {}
      }
      function _renderAds(items) {
        var strip = document.getElementById('siha-ads-strip');
        if (!strip) return;
        if (!items.length) { strip.classList.add('hidden'); strip.innerHTML=''; return; }
        strip.classList.remove('hidden');
        strip.innerHTML = items.map(function(it) {
          return '<div data-ad="' + it.id + '" class="bg-gradient-to-r from-purple-600/90 to-pink-600/90 border-b border-purple-400/40 text-white">'
               + '<div class="max-w-4xl mx-auto px-4 py-3 flex items-start gap-3">'
               +   '<i class="fa-solid fa-bullhorn mt-1 text-white/90"></i>'
               +   '<div class="flex-1 min-w-0">'
               +     '<div class="font-semibold text-sm">' + _esc(it.title) + '</div>'
               +     (it.body ? '<div class="text-xs text-white/90 mt-0.5 whitespace-pre-wrap break-words">' + _esc(it.body) + '</div>' : '')
               +   '</div>'
               +   '<button data-close="' + it.id + '" class="text-white/80 hover:text-white flex-shrink-0" title="Закрыть"><i class="fa-solid fa-xmark"></i></button>'
               + '</div></div>';
        }).join('');
        strip.querySelectorAll('[data-close]').forEach(function(btn) {
          btn.addEventListener('click', function() {
            var id = btn.getAttribute('data-close');
            _persistDismiss(id);
            var card = btn.closest('[data-ad]');
            if (card) card.remove();
            if (!strip.querySelector('[data-ad]')) strip.classList.add('hidden');
          });
        });
      }
      async function loadAds() {
        try {
          var r = await fetch('/api/notifications/public_ads');
          var j = await r.json();
          if (j.status !== 'ok') return;
          var dismissed = _dismissedSet();
          _renderAds((j.items || []).filter(function(it) { return !dismissed.has(+it.id); }));
        } catch (e) {}
      }
      document.addEventListener('DOMContentLoaded', loadAds);
    })();
    </script>
"""


# Почта поддержки: в Telegram-webview (особенно Android) mailto: ловит
# ERR_UNKNOWN_URL_SCHEME, а надёжного способа открыть compose с нашим адресом
# из webview нет. Поэтому по решению пользователя — НЕ «открываем письмо», а
# просто копируем адрес в буфер по тапу (никакой навигации, никаких схем) +
# ненавязчивый тост. Адрес рендерим как <span> (не ссылку) с user-select:all,
# чтобы его легко было выделить и вставить вручную. Хранится сырой строкой
# (не через .format/f-string), поэтому фигурные скобки JS не парсятся Python'ом.
_SUPPORT_EMAIL_JS = """
<script>
function _sihaFlashCopied(){
  var n = document.getElementById('siha-copy-toast');
  if(!n){
    n = document.createElement('div');
    n.id = 'siha-copy-toast';
    n.style.cssText = 'position:fixed;left:50%;top:5vh;transform:translateX(-50%);'
      + 'background:#111827;color:#fff;border:1px solid #374151;padding:8px 14px;'
      + 'border-radius:12px;font-size:13px;z-index:9999;opacity:0;'
      + 'transition:opacity .2s;pointer-events:none';
    document.body.appendChild(n);
  }
  n.textContent = 'Почта скопирована ✓';
  n.style.opacity = '1';
  clearTimeout(window._sihaCopyTimer);
  window._sihaCopyTimer = setTimeout(function(){ n.style.opacity = '0'; }, 1600);
}
function copySupportEmail(email){
  var ok = false;
  try { navigator.clipboard.writeText(email); ok = true; } catch(e){}
  if(!ok){
    try {
      var t = document.createElement('textarea');
      t.value = email; t.style.position = 'fixed'; t.style.opacity = '0';
      document.body.appendChild(t); t.focus(); t.select();
      ok = document.execCommand('copy');
      document.body.removeChild(t);
    } catch(e2){}
  }
  if(ok){ _sihaFlashCopied(); }
  return false;
}
</script>
"""


# ─── Бренд SihaVPN (единый для сайта, кабинета, doc-страниц) ───
# Лого «SIHA VPN SECURE» (анимированные слои) и знак «щит VS» — core/brand.py
# (картинки владельца, отдаются по /api/brand/* → видны и через edge-домены ЛК).
# Значения вставляются в .format-шаблоны как значения → их скобки не парсятся.


def _flag_svg(code: str) -> str:
    """Инлайн-SVG флага (эмодзи-флаги не рендерятся на Windows — показывает
    буквы, поэтому рисуем векторно). Размер = высоте текста (16×11), чёткие
    границы (crispEdges, без размытия). Поддержаны lv/nl/us/fr/fi."""
    flags = {
        "lv": '<rect width="20" height="14" fill="#9d2235"/>'
              '<rect y="5.6" width="20" height="2.8" fill="#fff"/>',
        "nl": '<rect width="20" height="14" fill="#21468b"/>'
              '<rect width="20" height="9.33" fill="#fff"/>'
              '<rect width="20" height="4.67" fill="#ae1c28"/>',
        "us": '<rect width="20" height="14" fill="#b22234"/>'
              '<rect y="2" width="20" height="2" fill="#fff"/>'
              '<rect y="6" width="20" height="2" fill="#fff"/>'
              '<rect y="10" width="20" height="2" fill="#fff"/>'
              '<rect width="9" height="8" fill="#3c3b6e"/>',
        "fr": '<rect width="20" height="14" fill="#ef4135"/>'
              '<rect width="13.34" height="14" fill="#fff"/>'
              '<rect width="6.67" height="14" fill="#0055a4"/>',
        # Финляндия 18:11, синий скандинавский крест (верт. 5–8, гориз. 4–7 из 18×11)
        "fi": '<rect width="20" height="14" fill="#fff"/>'
              '<rect x="5.56" width="3.33" height="14" fill="#002f6c"/>'
              '<rect y="5.09" width="20" height="3.82" fill="#002f6c"/>',
    }
    body = flags.get(code, "")
    if not body:
        return ""
    return (
        '<span class="inline-block align-middle overflow-hidden" '
        'style="width:16px;height:11px;border-radius:2px;box-shadow:0 0 0 1px rgba(255,255,255,.12)">'
        '<svg width="16" height="11" viewBox="0 0 20 14" preserveAspectRatio="none" '
        'shape-rendering="crispEdges" style="display:block">' + body + '</svg></span>'
    )


_LOGO_STYLE = "<style>" + _brand.logo_css() + _brand.icon_css() + "</style>"
_FAVICON_LINKS = _brand.favicon_links()


_DOC_PAGE_BASE = """<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{title_tag}</title>
    {favicon_links}
    {logo_css}
    {anim_css}
    {head_extra}
    <script src="https://cdn.tailwindcss.com"></script>
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css" rel="stylesheet">
</head>
<body class="bg-gray-900 text-gray-100 min-h-screen flex flex-col">
    <!-- П.6-5: глобальный баннер публичной рекламы (kind='ad'). -->
    <div id="siha-ads-strip" class="hidden"></div>
    <header class="bg-gray-800/95 backdrop-blur border-b border-gray-700 sticky top-0 z-30">
        <div class="max-w-4xl mx-auto px-4 py-3 sm:py-2 flex items-center justify-between">
            <a href="/" class="inline-flex items-center" aria-label="SihaVPN — на главную">{logo_html}</a>
            <nav class="flex items-center gap-4 text-sm text-gray-300">
                <a href="/pricing" class="hidden sm:inline hover:text-white transition">Тарифы</a>
                <a href="/privacy" class="hidden sm:inline hover:text-white transition">Политика</a>
                <a href="/terms" class="hidden sm:inline hover:text-white transition">Соглашение</a>
                <a href="/" class="inline-flex bg-gradient-to-r from-green-500 to-blue-600 hover:from-green-400 hover:to-blue-500 text-white font-semibold px-4 py-2 rounded-xl transition shadow-lg shadow-blue-600/20">Кабинет</a>
            </nav>
        </div>
    </header>
    <div class="sticky top-14 z-20 bg-gray-900/90 backdrop-blur border-b border-gray-800">
        <div class="max-w-3xl mx-auto px-4 py-2">
            <a href="/" class="inline-flex items-center gap-2 text-sm text-gray-300 hover:text-white transition">
                <i class="fa-solid fa-house"></i> На главную
            </a>
        </div>
    </div>
    <main class="max-w-3xl w-full mx-auto px-4 py-8 siha-fade flex-1">
        <h1 class="text-3xl font-extrabold mb-6"><span class="siha-grad">{title}</span></h1>
        <div class="prose prose-invert max-w-none text-gray-200 leading-relaxed">
{body}
        </div>
    </main>
    <footer class="border-t border-gray-800 mt-12">
        <div class="max-w-4xl mx-auto px-4 py-6 text-sm text-gray-500 flex flex-col sm:flex-row flex-wrap gap-4 justify-between items-center">
            <span>© SihaVPN</span>
            <div class="flex flex-wrap gap-4 justify-center">
                <a href="/privacy" class="hover:text-gray-300">Политика</a>
                <a href="/terms" class="hover:text-gray-300">Соглашение</a>
                <a href="/pricing" class="hover:text-gray-300">Тарифы</a>
            </div>
            <div class="flex flex-wrap gap-4 justify-center">
                <a href="{support_url}" target="_blank" rel="noopener" class="text-cyan-400 hover:text-cyan-300"><i class="fa-solid fa-headset mr-1"></i>Поддержка</a>
                <span role="button" tabindex="0" onclick="copySupportEmail('{support_email}')" title="Нажмите, чтобы скопировать" style="user-select:all;cursor:pointer" class="hover:text-gray-300"><i class="fa-regular fa-envelope mr-1"></i>{support_email}</span>
            </div>
        </div>
    </footer>
    {support_js}
    {ads_script}
</body>
</html>"""


def _landing_seo_head() -> str:
    """SEO-теги для главной: meta description, og:, canonical и JSON-LD с
    alternateName (легальный способ подсказать Google синонимы бренда —
    «Сиха ВПН», «Siha VPN», опечатки). Скрытого keyword-stuffing НЕ делаем
    (Google за это штрафует). Общие термины (VPN/VLESS/Happ/…) — в видимом
    тексте лендинга естественной фразой, не списком."""
    import json as _json
    site = (config.CABINET_BASE_URL or "").rstrip("/")
    desc = ("SihaVPN (Сиха ВПН) — VPN-сервис с личным кабинетом: подключение в "
            "пару кликов, оплата подпиской, ссылка для приложений Happ, "
            "v2RayTun и INCY (протокол VLESS). Вход через Telegram.")
    aliases = ["Siha VPN", "Сиха ВПН", "СихаВПН", "сихавпн", "сиха впн",
               "siha vpn", "sihvpn", "сихвпн", "sih vpn", "сиха"]
    website_ld = {
        "@context": "https://schema.org", "@type": "WebSite",
        "name": "SihaVPN", "alternateName": aliases, "url": site + "/",
    }
    org_ld = {
        "@context": "https://schema.org", "@type": "Organization",
        "name": "SihaVPN", "alternateName": ["Сиха ВПН", "Siha VPN"],
        "url": site + "/", "logo": site + _brand.asset_url("logo-256.png"),
    }
    return (
        f'<meta name="description" content="{desc}">\n'
        '<meta property="og:site_name" content="SihaVPN">\n'
        '<meta property="og:title" content="SihaVPN — Сиха ВПН, VPN с личным кабинетом">\n'
        f'<meta property="og:description" content="{desc}">\n'
        '<meta property="og:type" content="website">\n'
        f'<meta property="og:url" content="{site}/">\n'
        f'<link rel="canonical" href="{site}/">\n'
        f'<script type="application/ld+json">{_json.dumps(website_ld, ensure_ascii=False)}</script>\n'
        f'<script type="application/ld+json">{_json.dumps(org_ld, ensure_ascii=False)}</script>'
    )


# Единый акцент/анимации публичных страниц — в стиле лендинга и ЛК
# (градиент green→blue, мягкий fade-in). Сырая строка (реальные {}), передаётся
# как значение в .format → скобки не парсятся.
_DOC_ANIM_CSS = (
    "<style>"
    "@keyframes sihaFadeUp{from{opacity:0;transform:translateY(12px)}"
    "to{opacity:1;transform:translateY(0)}}"
    ".siha-fade{animation:sihaFadeUp .5s ease-out both}"
    ".siha-grad{background:linear-gradient(90deg,#34d399,#3b82f6);"
    "-webkit-background-clip:text;background-clip:text;color:transparent}"
    "a{transition:color .2s ease}"
    "@media (prefers-reduced-motion:reduce){.siha-fade{animation:none}}"
    "</style>"
)


def _doc_page(title: str, body: str, head_extra: str = "",
              title_full: str = "") -> str:
    """Хелпер для всех публичных doc-страниц (landing, privacy, terms,
    pricing, expired-link, message). Собирает _DOC_PAGE_BASE + JS-баннер
    рекламы через .format(). JS в _ADS_BANNER_JS хранится сырым (не через
    format), поэтому фигурные скобки внутри него не парсятся Python'ом.
    `head_extra` — доп. теги в <head> (meta description, og:, JSON-LD для SEO).
    `title_full` — полный <title> без суффикса «| SihaVPN» (для главной, где
    бренд и так в заголовке — не дублируем). Передаются как значения, поэтому
    их фигурные скобки не парсятся .format."""
    return _DOC_PAGE_BASE.format(
        title=title, title_tag=(title_full or f"{title} | SihaVPN"),
        body=body, ads_script=_ADS_BANNER_JS,
        support_url=config.SUPPORT_URL, support_email=config.SUPPORT_EMAIL,
        support_js=_SUPPORT_EMAIL_JS, head_extra=head_extra,
        favicon_links=_FAVICON_LINKS, logo_css=_LOGO_STYLE,
        logo_html=_brand.header_logo_html(),
        anim_css=_DOC_ANIM_CSS,
    )


# Модалка описания тарифа для /pricing (высота строки таблицы фиксирована —
# длинное описание уезжает в модалку по кнопке «Подробнее»). __DESC_JSON__
# заменяется на карту {idx: описание} при рендере. JS хранится сырым (скобки
# не парсятся .format, т.к. body передаётся как значение).
_PRICING_DESC_MODAL = """
<style>
  /* Красивый тонкий скроллбар модалки (webkit + firefox). */
  .siha-scroll{scrollbar-width:thin;scrollbar-color:#3b82f6 transparent}
  .siha-scroll::-webkit-scrollbar{width:8px}
  .siha-scroll::-webkit-scrollbar-track{background:transparent;margin:6px 0}
  .siha-scroll::-webkit-scrollbar-thumb{
    background:linear-gradient(180deg,#34d399,#3b82f6);border-radius:9999px;
    border:2px solid transparent;background-clip:padding-box}
  .siha-scroll::-webkit-scrollbar-thumb:hover{
    background:linear-gradient(180deg,#4ade80,#60a5fa);background-clip:padding-box}
  /* Markdown внутри описания */
  .md-body p{margin:.5rem 0}
  .md-body ul{list-style:disc;padding-left:1.25rem;margin:.5rem 0}
  .md-body li{margin:.15rem 0}
  .md-body strong{color:#fff;font-weight:700}
  .md-body h2,.md-body h3{color:#fff;font-weight:700;margin:.9rem 0 .35rem}
  .md-body h2{font-size:1.05rem}.md-body h3{font-size:1rem}
  .md-body hr{border:0;border-top:1px solid #374151;margin:.9rem 0}
</style>
<div id="plan-desc-modal" style="display:none"
     onclick="if(event.target===this)closePlanDesc()"
     class="fixed inset-x-0 top-24 bottom-0 z-50 flex justify-center items-stretch p-0 sm:px-4 sm:pb-4 bg-gray-900">
  <!-- ОДНА логика для всех (чистый CSS, без JS-позиционирования): top-24 (=
       высота шапки+«На главную», константа дизайна — одинакова на всех экранах)
       + bottom-0 → верх модалки ПОД «На главную», низ до края. Карточка по центру
       по ширине (max-w-lg на десктопе, во всю ширину на мобиле), на всю высоту
       (items-stretch). Шапка карточки shrink-0 (имя тарифа + ×) всегда видна,
       тело flex-1 min-h-0 overflow — скролл до конца. -->
  <div id="plan-desc-card" class="bg-gray-800 w-full sm:max-w-lg sm:rounded-2xl border-x-0 sm:border border-gray-700 shadow-2xl flex flex-col overflow-hidden">
    <div class="shrink-0 bg-gray-800 flex justify-between items-center gap-3 px-5 py-4 border-b border-gray-700">
      <h3 id="plan-desc-title" class="text-lg font-bold siha-grad"></h3>
      <button onclick="closePlanDesc()" aria-label="Закрыть" class="text-gray-400 hover:text-white text-3xl leading-none shrink-0">&times;</button>
    </div>
    <div id="plan-desc-body" class="md-body siha-scroll text-sm text-gray-300 px-5 py-4 flex-1 min-h-0 overflow-y-auto"
         style="-webkit-overflow-scrolling:touch;padding-bottom:calc(1rem + env(safe-area-inset-bottom))"></div>
  </div>
</div>
<script>
  const PLAN_DESC = __DESC_JSON__;
  // Мини-Markdown → HTML (описание тарифа пишут в Markdown в админке). Сначала
  // экранируем HTML, затем подставляем ТОЛЬКО свои теги → без XSS.
  function _mdEsc(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
  function _mdInline(s){
    return s
      .replace(/\\*\\*([^*]+)\\*\\*/g,'<strong>$1</strong>')
      .replace(/__([^_]+)__/g,'<strong>$1</strong>')
      .replace(/(^|[^\\w])_([^_]+)_(?=[^\\w]|$)/g,'$1<em>$2</em>');
  }
  function mdToHtml(src){
    var lines = _mdEsc(src || '').split('\\n');
    var out = '', inList = false;
    function closeList(){ if(inList){ out += '</ul>'; inList = false; } }
    for (var i=0;i<lines.length;i++){
      var ln = lines[i].replace(/\\s+$/,'');
      var t = ln.trim();
      if (t === '' ){ closeList(); continue; }
      if (/^(---|\\*\\*\\*|___)$/.test(t)){ closeList(); out += '<hr>'; continue; }
      var h = t.match(/^(#{1,3})\\s+(.*)$/);
      if (h){ closeList(); var lv = h[1].length>=2?'h3':'h2'; out += '<'+lv+'>'+_mdInline(h[2])+'</'+lv+'>'; continue; }
      var li = t.match(/^[*\\-+]\\s+(.*)$/);
      if (li){ if(!inList){ out += '<ul>'; inList = true; } out += '<li>'+_mdInline(li[1])+'</li>'; continue; }
      closeList();
      out += '<p>'+_mdInline(t)+'</p>';
    }
    closeList();
    return out;
  }
  function showPlanDesc(id) {
    const d = PLAN_DESC[id]; if (d == null) return;
    // Прокрутка СТРАНИЦЫ наверх перед открытием: на Android в in-app браузере
    // Telegram position:fixed при прокрученной вниз странице смещается, и верх
    // модалки (шапка+начало описания) уезжает за экран. scrollTo(0,0) якорит
    // fixed-модалку к видимой области — тот же приём, что в _openPlanFromQuery
    // (deep-link из бота уже работал именно поэтому). Десктоп/мини-апп: страница
    // под полноэкранной модалкой скроллится незаметно — безвредно.
    try { window.scrollTo(0, 0); } catch(e){}
    document.getElementById('plan-desc-title').textContent = d.name || 'Описание тарифа';
    document.getElementById('plan-desc-body').innerHTML = mdToHtml(d.desc || '');
    var mo = document.getElementById('plan-desc-modal');
    mo.style.display = 'flex';
    document.body.style.overflow = 'hidden';
    document.getElementById('plan-desc-body').scrollTop = 0;
  }
  // Позиционирование — ЧИСТЫЙ CSS (классы top-24/bottom-0/sm:top-0/items-center).
  // JS ничего не двигает.
  function closePlanDesc() {
    document.getElementById('plan-desc-modal').style.display = 'none';
    document.body.style.overflow = '';
  }
  document.addEventListener('keydown', function(e){
    if (e.key === 'Escape') closePlanDesc();
  });
  // Deep-link из бота: /pricing?plan=<id> — авто-открыть описание нужного тарифа
  // (кнопка ℹ️ в боте ведёт сюда). Открываем ТОЧНО так же, как по клику
  // «Подробнее»: без scrollIntoView/smooth-скролла — он в Telegram-браузере
  // ломал fixed-модалку (карточка/шапка не отрисовывались). Скроллим страницу
  // наверх и показываем модалку.
  function _openPlanFromQuery(){
    try {
      var pid = new URLSearchParams(location.search).get('plan');
      if (pid && PLAN_DESC[pid]) { window.scrollTo(0, 0); showPlanDesc(pid); }
    } catch(e){}
  }
  if (document.readyState === 'loading')
    document.addEventListener('DOMContentLoaded', _openPlanFromQuery);
  else _openPlanFromQuery();
</script>
"""


# Разметка inline-кнопок бота из bot_messages: [[Текст|cmd:NAME]] /
# [[Текст|url:https://...]]. На сайте кнопок бота нет — вырезаем маркер целиком,
# иначе он протекал сырым текстом в /terms и /privacy (баг сен-2026).
# Совпадает с _INLINE_BTN_RE в bot/bot.py.
_BOT_BTN_RE = __import__("re").compile(r"\[\[[^|\]]+\|[^\]]+\]\]")


def _strip_bot_buttons(text: str) -> str:
    """Убирает [[label|cmd:...]]/[[label|url:...]] и схлопывает пустые строки,
    оставшиеся после выреза (та же чистка, что extract_inline_buttons в боте)."""
    import re as _re
    cleaned = _BOT_BTN_RE.sub("", text or "").strip()
    return _re.sub(r"\n{3,}", "\n\n", cleaned)


def _doc_html(text: str) -> str:
    """bot_messages хранятся в HTML с <b>/<i> — переводы строк превращаем в <br>.
    Разметку inline-кнопок бота ([[...|cmd:...]]) вырезаем — на сайте её не рендерим."""
    return _strip_bot_buttons(text).replace("\n", "<br>")


_LANG_COOKIE = "siha_lang"


def _detect_lang(request: Request) -> str:
    """П.4 language detection.

    Priority:
      1. ?lang=en override (query param) — приземляем и в cookie.
      2. cookie 'siha_lang'.
      3. Accept-Language: en → 'en', иначе 'ru'.
      4. fallback 'ru'.

    Возвращает 'ru' или 'en' (единственные поддерживаемые сейчас).
    """
    q = (request.query_params.get("lang") or "").strip().lower()
    if q in site_content_store.SUPPORTED_LANGS:
        return q
    cookie = (request.cookies.get(_LANG_COOKIE) or "").strip().lower()
    if cookie in site_content_store.SUPPORTED_LANGS:
        return cookie
    al = (request.headers.get("accept-language") or "").lower()
    # accept-language: "en-US,en;q=0.9,ru;q=0.8" — первый токен без региона.
    first = al.split(",", 1)[0].split("-", 1)[0].strip()
    if first in site_content_store.SUPPORTED_LANGS:
        return first
    return site_content_store.DEFAULT_LANG


def _render_expired_link_page() -> HTMLResponse:
    """Страница «Ссылка устарела» для /cabinet/{token} с невалидным/истёкшим
    токеном. Использует общий темплейт и даёт юзеру понятный путь к восстановлению:
    кнопки «Открыть бот» и «Войти по email» (тот же flow что на landing)."""
    bot_link = f"https://t.me/{config.BOT_USERNAME}"
    body = f"""
        <div class="text-center mt-4">
            <div class="inline-flex items-center justify-center w-20 h-20 rounded-full bg-red-500/10 border border-red-500/30 mb-6">
                <i class="fa-solid fa-link-slash text-3xl text-red-400"></i>
            </div>
            <h2 class="text-xl font-semibold text-white mb-3">Ссылка больше не работает</h2>
            <p class="text-gray-300 mb-2">Этой ссылке более 90 дней неактивности,
            либо её сбросили (обновление ключа / смена подписки).</p>
            <p class="text-gray-400 text-sm mb-8">Получите свежую ссылку — это бесплатно
            и занимает несколько секунд.</p>
            <div class="grid sm:grid-cols-2 gap-3 max-w-md mx-auto">
                <a href="{bot_link}" class="block bg-blue-600 hover:bg-blue-500 text-white font-bold py-3 px-6 rounded-2xl text-center transition">
                    <i class="fa-brands fa-telegram mr-2"></i> Открыть бот
                </a>
                <a href="/" class="block bg-gray-700 hover:bg-gray-600 text-white font-bold py-3 px-6 rounded-2xl text-center transition">
                    <i class="fa-solid fa-envelope mr-2"></i> Войти по email
                </a>
            </div>
            <p class="text-xs text-gray-500 mt-8">
                В боте нажмите «Личный кабинет» — придёт новая ссылка с тем же сроком.
            </p>
        </div>
    """
    return HTMLResponse(
        _doc_page(title="Ссылка устарела", body=body),
        status_code=404,
    )


async def _render_message_page(title: str, msg_key: str) -> HTMLResponse:
    async with app.state.db.acquire() as conn:
        text = await bc.get_message(msg_key, conn)
    text = text.replace("{support_url}", config.SUPPORT_URL) \
               .replace("{support_email}", config.SUPPORT_EMAIL) \
               .replace("{refund_commission}",
                        f"{config.REFUND_COMMISSION_PERCENT:.0f}")
    return HTMLResponse(_doc_page(title=title, body=_doc_html(text)))


# ─────────────────── ЛЕНДИНГ (главная) ───────────────────
# Контент секций редактируется через админку (landing_store → landing.json).
# Тарифы (из БД) и приложения (apps.json) подтягиваются автоматически.
_LANDING_CSS = (
    "<style>"
    ".marquee{overflow:hidden;white-space:nowrap;-webkit-mask-image:linear-gradient("
    "90deg,transparent,#000 8%,#000 92%,transparent);mask-image:linear-gradient("
    "90deg,transparent,#000 8%,#000 92%,transparent)}"
    # «Маятник»: плавно влево, затем плавно обратно (alternate + ease-in-out) —
    # без мгновенного сброса/прыжка на любой ширине экрана.
    ".marquee__track{display:inline-block;will-change:transform;"
    "animation:marq 45s ease-in-out infinite alternate}"
    "@keyframes marq{from{transform:translateX(0)}to{transform:translateX(-50%)}}"
    ".reveal{opacity:0;transform:translateY(14px);transition:opacity .6s ease,transform .6s ease}"
    ".reveal.in{opacity:1;transform:none}"
    ".faq-a{max-height:0;overflow:hidden;transition:max-height .35s ease}"
    ".faq-item.open .faq-a{max-height:500px}"
    ".faq-item.open .faq-chev{transform:rotate(180deg)}.faq-chev{transition:transform .3s ease}"
    ".card-hover{transition:transform .25s ease,box-shadow .25s ease,border-color .25s ease}"
    ".card-hover:hover{transform:translateY(-4px);border-color:rgba(59,130,246,.5);"
    "box-shadow:0 12px 32px -12px rgba(59,130,246,.28)}"
    "@keyframes floaty{0%,100%{transform:translateY(0)}50%{transform:translateY(-8px)}}"
    ".floaty{animation:floaty 5s ease-in-out infinite}"
    "@media(prefers-reduced-motion:reduce){.marquee__track,.floaty{animation:none}"
    ".reveal{opacity:1;transform:none;transition:none}.card-hover:hover{transform:none}}"
    "</style>"
)

# Серверы в телефоне-макете hero: (флаг, название, пинг мин, пинг макс) — единый
# источник строк и JS «живого» пинга. ≥150 мс — жёлтым.
_HERO_SERVERS = (
    ("lv", "Латвия", 100, 115),
    ("nl", "Нидерланды", 116, 130),
    ("fr", "Франция", 110, 140),
    ("fi", "Финляндия", 95, 115),
    ("us", "США", 150, 190),
)


def _hero_server_rows(servers=_HERO_SERVERS) -> str:
    """Строки серверов телефона-макета (стартовый пинг — середина диапазона, JS
    потом подставит случайный из диапазона)."""
    rows = []
    for code, name, lo, hi in servers:
        color = "text-yellow-400" if hi >= 150 else "text-green-400"
        rows.append(
            '<div class="flex justify-between text-gray-400"><span class="inline-flex items-center gap-2">'
            f'{_flag_svg(code)} {name}</span><span id="ping-{code}" class="{color}">{(lo + hi) // 2} мс</span></div>')
    return "\n              ".join(rows)


def _hero_ping_js(servers=_HERO_SERVERS) -> str:
    """JS: случайный пинг из диапазона каждого сервера (те же id, что у строк)."""
    return "".join(f"set('ping-{code}',r({lo},{hi}));" for code, _n, lo, hi in servers)


_LANDING_JS = (
    "<script>"
    "document.querySelectorAll('.faq-q').forEach(function(q){"
    "q.addEventListener('click',function(){q.closest('.faq-item').classList.toggle('open');});});"
    "document.querySelectorAll('a[data-scroll]').forEach(function(a){"
    "a.addEventListener('click',function(e){var id=a.getAttribute('href');"
    "if(id&&id.charAt(0)==='#'){var t=document.querySelector(id);"
    "if(t){e.preventDefault();t.scrollIntoView({behavior:'smooth',block:'start'});closeNav();}}});});"
    "function toggleNav(){var n=document.getElementById('nav-mobile');if(n)n.classList.toggle('hidden');}"
    "function closeNav(){var n=document.getElementById('nav-mobile');if(n)n.classList.add('hidden');}"
    "try{var io=new IntersectionObserver(function(es){es.forEach(function(en){"
    "if(en.isIntersecting){en.target.classList.add('in');io.unobserve(en.target);}});},{threshold:.12});"
    "document.querySelectorAll('.reveal').forEach(function(el){io.observe(el);});}"
    "catch(e){document.querySelectorAll('.reveal').forEach(function(el){el.classList.add('in');});}"
    "(function(){function r(a,b){return Math.floor(Math.random()*(b-a+1))+a;}"
    "function set(id,v){var e=document.getElementById(id);if(e)e.textContent=v+' мс';}"
    + _hero_ping_js() + "})();"
    "</script>"
)

_LANDING_SHELL = """<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{title_tag}</title>
    {favicon_links}
    {logo_css}
    {landing_css}
    {seo_head}
    <script src="https://cdn.tailwindcss.com"></script>
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css" rel="stylesheet">
</head>
<body class="bg-gray-950 text-gray-100 antialiased">
    <div id="siha-ads-strip" class="hidden"></div>
    <header class="sticky top-0 z-40 bg-gray-950/85 backdrop-blur border-b border-gray-800">
        <div class="max-w-6xl mx-auto px-4 py-2 flex items-center justify-between gap-3">
            <a href="/" class="inline-flex items-center" aria-label="SihaVPN — на главную">{logo_html}</a>
            <nav class="hidden md:flex items-center gap-6 text-sm text-gray-300">
                <a href="#how" data-scroll class="hover:text-white transition">Как начать</a>
                <a href="#apps" data-scroll class="hover:text-white transition">Приложения</a>
                <a href="#pricing" data-scroll class="hover:text-white transition">Тарифы</a>
                <a href="#faq" data-scroll class="hover:text-white transition">FAQ</a>
            </nav>
            <div class="flex items-center gap-2">
                <button onclick="openAuth('login')" class="inline-flex bg-gradient-to-r from-green-500 to-blue-600 hover:from-green-400 hover:to-blue-500 text-white text-sm font-semibold px-4 py-2 rounded-xl transition">Кабинет</button>
            </div>
        </div>
        <!-- Мобильная навигация: ссылки видны отдельной панелью под шапкой (не в
             «гамбургере»), горизонтальный скролл при нехватке ширины. На десктопе
             скрыта — там ссылки в основном nav (md:flex). -->
        <nav class="md:hidden border-t border-gray-800 px-4 py-2 flex items-center gap-5 text-sm text-gray-300 overflow-x-auto whitespace-nowrap">
            <a href="#how" data-scroll class="shrink-0 hover:text-white transition">Как начать</a>
            <a href="#apps" data-scroll class="shrink-0 hover:text-white transition">Приложения</a>
            <a href="#pricing" data-scroll class="shrink-0 hover:text-white transition">Тарифы</a>
            <a href="#faq" data-scroll class="shrink-0 hover:text-white transition">FAQ</a>
        </nav>
    </header>

    <main>
{sections}
    </main>

    <footer class="border-t border-gray-800 mt-4">
        <div class="max-w-6xl mx-auto px-4 py-8 text-sm text-gray-500 flex flex-col sm:flex-row flex-wrap gap-4 justify-between items-center">
            <span class="inline-flex items-center">{logo_footer_html}</span>
            <div class="flex flex-wrap gap-4 justify-center">
                <a href="/pricing" class="hover:text-gray-300">Тарифы</a>
                <a href="/privacy" class="hover:text-gray-300">Политика</a>
                <a href="/terms" class="hover:text-gray-300">Соглашение</a>
                <a href="{support_url}" target="_blank" rel="noopener" class="text-cyan-400 hover:text-cyan-300"><i class="fa-solid fa-headset mr-1"></i>Поддержка</a>
                <span role="button" tabindex="0" onclick="copySupportEmail('{support_email}')" title="Нажмите, чтобы скопировать" style="user-select:all;cursor:pointer" class="hover:text-gray-300"><i class="fa-regular fa-envelope mr-1"></i>{support_email}</span>
            </div>
        </div>
    </footer>

    {auth_block}
    {landing_js}
    {support_js}
    {ads_script}
    {support_widget}
</body>
</html>"""


def _landing_app_cards() -> list[dict]:
    """Карточки приложений для лендинга из apps.json (ЕДИНЫЙ источник):
    {app_id, title, logo, groups, os}. groups = вложенные store-группы
    (store_groups), os — легаси плоский список {os,store}. Порядок — по первому
    появлению в os_layout. Fail-soft → []."""
    order: list[str] = []
    cards: dict[str, dict] = {}
    try:
        for os_name in ("iOS", "Android", "Windows"):
            for a in app_registry.os_layout(os_name):
                aid = a.get("app_id")
                if not aid:
                    continue
                if aid not in cards:
                    meta = app_registry.app_meta(aid) or {}
                    cards[aid] = {
                        "app_id": aid,
                        "title": a.get("title") or aid,
                        "logo": meta.get("logo") or "",
                        "groups": app_registry.store_groups(aid),
                        "os": [],
                    }
                    order.append(aid)
                cards[aid]["os"].append(
                    {"os": os_name, "store": app_registry.store_url(aid, os_name) or ""})
    except Exception as e:
        log.warning("landing app cards: %s", e)
        return []
    return [cards[a] for a in order]


def _landing_sections_html(cfg: dict, plans: list, app_cards: list, bot_link: str) -> str:
    """Собирает HTML секций лендинга из редактируемого cfg + авто-данных
    (тарифы/приложения). Каждая секция рисуется только при visible!=False."""
    import html
    esc = html.escape
    vis = landing_store.section_visible
    parts: list[str] = []

    def icon(item, cls="text-3xl"):
        img = (item.get("image") or "").strip()
        if img:
            return f'<img src="{esc(img)}" alt="" class="w-10 h-10 object-contain mx-auto">'
        return f'<span class="{cls}">{esc(item.get("icon") or item.get("flag") or "•")}</span>'

    def head(sec, center=True):
        al = "text-center" if center else ""
        eyebrow = esc(sec.get("eyebrow") or "")
        title = esc(sec.get("title") or "")
        sub = esc(sec.get("subtitle") or "")
        h = f'<div class="{al} mb-10 reveal">'
        if eyebrow:
            h += f'<div class="text-xs font-bold uppercase tracking-widest text-blue-400 mb-2">{eyebrow}</div>'
        if title:
            h += f'<h2 class="text-2xl sm:text-3xl font-extrabold text-white">{title}</h2>'
        if sub:
            h += f'<p class="text-gray-400 mt-3 max-w-2xl {"mx-auto" if center else ""}">{sub}</p>'
        return h + '</div>'

    # ── HERO ──
    if vis(cfg, "hero"):
        h = cfg.get("hero", {})
        _one_pass = "".join(
            f'<span class="mx-6 text-gray-400"><i class="fa-solid fa-circle text-[5px] text-green-500 align-middle mr-6"></i>{esc(m)}</span>'
            for m in (h.get("marquee") or []))
        # Одна «половина» трека повторяется 4×, чтобы гарантированно быть шире
        # любого экрана — тогда сдвиг на −50% (в CSS) совпадает бесшовно, без
        # пустого хвоста и прыжка на новом цикле. track = _MARQ + _MARQ.
        marq = _one_pass * 4
        stats_html = ""
        if vis(cfg, "stats"):
            cells = "".join(
                f'<div><div class="text-2xl sm:text-3xl font-extrabold text-white">{esc(s.get("value") or "")}</div>'
                f'<div class="text-xs text-gray-400 mt-1">{esc(s.get("label") or "")}</div></div>'
                for s in (cfg.get("stats", {}).get("items") or []))
            stats_html = f'<div class="flex gap-8 mt-10">{cells}</div>'
        parts.append(f"""
    <section class="relative overflow-hidden">
      <div class="absolute -top-40 -left-40 w-96 h-96 bg-green-500/10 rounded-full blur-3xl"></div>
      <div class="absolute -bottom-40 -right-40 w-96 h-96 bg-blue-600/10 rounded-full blur-3xl"></div>
      <div class="max-w-6xl mx-auto px-4 pt-16 pb-14 grid md:grid-cols-2 gap-10 items-center relative">
        <div class="reveal">
          <div class="inline-flex items-center gap-2 text-xs font-semibold text-green-300 bg-green-500/10 border border-green-500/30 rounded-full px-3 py-1 mb-6"><span class="w-2 h-2 rounded-full bg-green-400"></span>{esc(h.get("eyebrow") or "")}</div>
          <h1 class="text-4xl sm:text-5xl font-extrabold leading-tight text-white">{esc(h.get("title_line1") or "")}<br><span class="text-transparent bg-clip-text bg-gradient-to-r from-green-400 to-blue-500">{esc(h.get("title_line2") or "")}</span></h1>
          <p class="text-gray-400 mt-5 text-lg max-w-lg">{esc(h.get("subtitle") or "")}</p>
          <div class="flex flex-wrap items-center gap-3 mt-8">
            <button onclick="openAuth('register')" class="bg-gradient-to-r from-green-500 to-blue-600 hover:from-green-400 hover:to-blue-500 text-white font-bold px-6 py-3.5 rounded-2xl transition shadow-lg shadow-blue-600/20">{esc(h.get("cta_primary") or "Подключиться")} <i class="fa-solid fa-arrow-right ml-1"></i></button>
            <a href="#how" data-scroll class="text-gray-200 hover:text-white font-semibold px-5 py-3.5 rounded-2xl border border-gray-700 hover:border-gray-500 transition">{esc(h.get("cta_secondary") or "Как это работает")}</a>
          </div>
          <a href="{esc(bot_link)}" class="inline-flex items-center gap-2 text-sm text-blue-400 hover:text-blue-300 mt-4"><i class="fa-brands fa-telegram"></i> Войти через Telegram</a>
          {stats_html}
        </div>
        <div class="reveal flex justify-center md:justify-end">
          <div class="floaty w-60 min-h-[440px] rounded-[2.2rem] border border-gray-700 bg-gray-900/80 p-4 pt-6 shadow-2xl flex flex-col">
            <div class="mx-auto w-16 h-1 rounded-full bg-gray-700 mb-5"></div>
            <div class="flex items-center justify-between text-xs text-gray-400 mb-6">{_brand.logo_html(30, variant="retract", layout="wide", delay=_brand.PHONE_DELAY_SEC)}<span class="inline-flex items-center gap-1 text-green-400"><span class="w-2 h-2 rounded-full bg-green-400"></span>Подключено</span></div>
            <div class="flex justify-center my-6">{_brand.icon_html(84, pulse=True)}</div>
            <div class="bg-gradient-to-r from-green-500 to-blue-600 text-white text-center font-semibold py-2.5 rounded-xl text-sm mb-5">Соединение защищено</div>
            <div class="space-y-2.5 text-xs mt-auto">
              {_hero_server_rows()}
            </div>
          </div>
        </div>
      </div>
      <div class="marquee border-y border-gray-800 bg-gray-900/40 py-3 text-sm font-medium"><div class="marquee__track">{marq}{marq}</div></div>
    </section>""")

    # ── STEPS ──
    if vis(cfg, "steps"):
        s = cfg.get("steps", {})
        cards = ""
        for i, it in enumerate(s.get("items") or [], 1):
            cards += f"""
        <div class="card-hover relative bg-gray-900 border border-gray-800 rounded-2xl p-6 reveal">
          <div class="absolute top-4 right-5 text-5xl font-extrabold text-gray-800 select-none">{i}</div>
          <div class="mb-4">{icon(it)}</div>
          <h3 class="font-bold text-white mb-2">{esc(it.get("title") or "")}</h3>
          <p class="text-sm text-gray-400">{esc(it.get("text") or "")}</p>
        </div>"""
        parts.append(f"""
    <section id="how" class="max-w-6xl mx-auto px-4 py-16">
      {head(s)}
      <div class="grid md:grid-cols-3 gap-4">{cards}</div>
    </section>""")

    # ── LOCATIONS ──
    if vis(cfg, "locations"):
        s = cfg.get("locations", {})
        chips = ""
        for it in (s.get("items") or []):
            online = (it.get("status") or "online") == "online"
            dot = "bg-green-400" if online else "bg-gray-500"
            chips += (f'<div class="card-hover inline-flex items-center gap-2 bg-gray-900 border border-gray-800 '
                      f'rounded-xl px-4 py-2.5 text-sm reveal"><span class="text-lg">{esc(it.get("flag") or "🏳️")}</span>'
                      f'<span class="text-gray-200">{esc(it.get("name") or "")}</span>'
                      f'<span class="w-1.5 h-1.5 rounded-full {dot}"></span></div>')
        parts.append(f"""
    <section id="locations" class="max-w-6xl mx-auto px-4 py-16">
      {head(s)}
      <div class="flex flex-wrap gap-3 justify-center">{chips}</div>
    </section>""")

    # ── RU SERVICES ──
    if vis(cfg, "ru_services"):
        s = cfg.get("ru_services", {})
        cards = ""
        for it in (s.get("items") or []):
            cards += (f'<div class="card-hover bg-gray-900 border border-gray-800 rounded-2xl p-5 text-center reveal">'
                      f'<div class="flex justify-center items-center h-10 mb-2">{icon(it, "text-3xl")}</div>'
                      f'<div class="text-sm font-semibold text-gray-200">{esc(it.get("name") or "")}</div>'
                      f'<div class="text-[11px] text-green-400 mt-1">✓ Работает</div></div>')
        parts.append(f"""
    <section class="max-w-6xl mx-auto px-4 py-16">
      {head(s)}
      <div class="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-6 gap-3">{cards}</div>
    </section>""")

    # ── FEATURES ──
    if vis(cfg, "features"):
        s = cfg.get("features", {})
        cards = ""
        for it in (s.get("items") or []):
            cards += f"""
        <div class="card-hover bg-gray-900 border border-gray-800 rounded-2xl p-6 reveal">
          <div class="inline-flex items-center justify-center w-12 h-12 rounded-xl bg-gradient-to-br from-green-500/20 to-blue-600/20 border border-gray-700 mb-4">{icon(it, "text-2xl")}</div>
          <h3 class="font-bold text-white mb-2">{esc(it.get("title") or "")}</h3>
          <p class="text-sm text-gray-400">{esc(it.get("text") or "")}</p>
        </div>"""
        parts.append(f"""
    <section class="max-w-6xl mx-auto px-4 py-16">
      {head(s)}
      <div class="grid md:grid-cols-3 gap-4">{cards}</div>
    </section>""")

    # ── APPS ──
    # Редактируемые карточки (cfg.apps.items: логотип + название + ссылки на
    # магазины). Если items не заданы — фолбэк на авто-набор из apps.json.
    if vis(cfg, "apps"):
        s = cfg.get("apps", {})
        items = s.get("items")
        cards = ""

        def _store_btn(url, ic, label):
            u = (url or "").strip()
            if not u:
                return ""
            return (f'<a href="{esc(u)}" target="_blank" rel="noopener" '
                    f'class="flex items-center justify-center gap-2 bg-gray-950/60 border border-gray-800 '
                    f'hover:border-blue-500/50 rounded-xl px-3 py-2 text-sm text-gray-200 transition">'
                    f'<i class="fa-brands {ic} text-gray-400"></i>{esc(label)}</a>')

        def _store_btn_icon(url, icon, label):
            u = (url or "").strip()
            if not u:
                return ""
            return (f'<a href="{esc(u)}" target="_blank" rel="noopener" '
                    f'class="flex items-center gap-2.5 bg-gray-950/60 border border-gray-800 '
                    f'hover:border-blue-500/50 rounded-xl px-4 py-2.5 text-sm text-gray-200 transition no-underline">'
                    f'<i class="{esc(icon or "fa-solid fa-download")} w-5 text-center text-gray-400"></i>'
                    f'<span>{esc(label)}</span></a>')

        def _btns_from_groups(groups):
            # Реальные бренд-иконки (App Store/Google Play/Windows) + вложенность
            # через нативный <details> (без JS): группа с 1 вариантом → прямая
            # кнопка; с >1 (iOS/Mac → App Store|dmg, Android → Google Play|APK) →
            # раскрывающееся подменю.
            out = ""
            for g in (groups or []):
                opts = g.get("options") or []
                gicon = g.get("icon") or "fa-solid fa-download"
                glabel = g.get("label") or ""
                if len(opts) == 1:
                    out += _store_btn_icon(opts[0]["url"], gicon, glabel)
                elif opts:
                    sub = "".join(_store_btn_icon(o["url"], o.get("icon"), o["label"]) for o in opts)
                    out += (f'<details class="bg-gray-950/40 border border-gray-800 rounded-xl overflow-hidden">'
                            f'<summary class="flex items-center gap-2.5 px-4 py-2.5 text-sm text-gray-200 '
                            f'cursor-pointer select-none" style="list-style:none">'
                            f'<i class="{esc(gicon)} w-5 text-center text-gray-400"></i>'
                            f'<span class="flex-1">{esc(glabel)}</span>'
                            f'<i class="fa-solid fa-chevron-down text-xs text-gray-500"></i></summary>'
                            f'<div class="flex flex-col gap-1.5 px-2 pb-2">{sub}</div></details>')
            return out

        def _logo_html(logo, title):
            logo = (logo or "").strip()
            if logo:
                return (f'<img src="{esc(logo)}" alt="" class="w-11 h-11 rounded-xl '
                        f'object-contain bg-gray-950/50 border border-gray-700 p-1">')
            return (f'<div class="w-11 h-11 rounded-xl bg-gradient-to-br from-green-500/20 '
                    f'to-blue-600/20 border border-gray-700 flex items-center justify-center '
                    f'font-bold text-white">{esc((title or "?")[:1])}</div>')

        if isinstance(items, list) and items:
            for it in items:
                # app_id задан → ссылки из apps.json (единый источник, всегда).
                # Без него — сопоставляем по НАЗВАНИЮ (INCY/HAPP/v2RayTun), но
                # берём registry ТОЛЬКО если там реально есть ссылки; иначе —
                # легаси ручные ссылки карточки (обратная совместимость).
                aid_explicit = (it.get("app_id") or "").strip()
                aid = aid_explicit or (app_registry.app_id_by_title(it.get("title")) or "")
                meta = app_registry.app_meta(aid) if aid else None
                reg_groups = app_registry.store_groups(aid) if meta else []
                use_registry = bool(meta) and (bool(aid_explicit) or bool(reg_groups))
                if not use_registry:
                    meta = None     # title/logo — из карточки, не из реестра
                title = it.get("title") or (meta.get("title") if meta else "") or ""
                logo = (it.get("image") or "").strip() or (meta.get("logo") if meta else "") or ""
                if use_registry:
                    btns = _btns_from_groups(reg_groups)
                else:
                    btns = (_store_btn(it.get("link_ios"), "fa-apple", "App Store (iOS / Mac)")
                            + _store_btn(it.get("link_android"), "fa-google-play", "Google Play")
                            + _store_btn(it.get("link_apk"), "fa-android", "Скачать APK")
                            + _store_btn(it.get("link_win"), "fa-windows", "Windows"))
                btns_html = f'<div class="grid gap-2 mt-4">{btns}</div>' if btns else ""
                cards += f"""
        <div class="card-hover bg-gray-900 border border-gray-800 rounded-2xl p-6 reveal">
          <div class="flex items-center gap-3">{_logo_html(logo, title)}
          <div><div class="font-bold text-white">{esc(title)}</div><div class="text-xs text-gray-400">{esc(it.get("text") or "Клиент VPN")}</div></div></div>
          {btns_html}
        </div>"""
        else:
            for a in app_cards:
                btns = _btns_from_groups(a.get("groups"))
                btns_html = (f'<div class="grid gap-2 mt-4">{btns}</div>' if btns else
                             '<div class="text-xs text-gray-500 mt-4">Доступно в приложении</div>')
                cards += f"""
        <div class="card-hover bg-gray-900 border border-gray-800 rounded-2xl p-6 reveal">
          <div class="flex items-center gap-3">{_logo_html(a.get("logo"), a.get("title"))}
          <div><div class="font-bold text-white">{esc(a.get("title") or "")}</div><div class="text-xs text-gray-400">Клиент VPN</div></div></div>
          {btns_html}
        </div>"""
        if not cards:
            cards = '<p class="text-gray-500 text-center col-span-2">Список приложений появится позже.</p>'
        parts.append(f"""
    <section id="apps" class="max-w-6xl mx-auto px-4 py-16">
      {head(s)}
      <div class="grid md:grid-cols-2 gap-4">{cards}</div>
    </section>""")

    # ── PRICING ──
    # Редактируемые карточки (cfg.pricing.items): для каждой выбирается тариф
    # (plan_id → цена из БД) + свои бейдж/название/описание/фичи/выделение.
    # Если items не заданы — фолбэк: показываем все публичные тарифы.
    if vis(cfg, "pricing"):
        s = cfg.get("pricing", {})
        plans_by_id = {int(p["id"]): p for p in plans}

        def _price_of(p):
            grid = bypass.effective_tier_prices(p.get("price_tiers"), bypass_settings.tier_prices())
            return bypass.plan_price_label(p.get("billing_period"), p.get("price_per_day"), grid)

        def _pricing_card(*, badge, price, title, desc, features, highlight):
            border = ("border-blue-500 ring-1 ring-blue-500/40" if highlight
                      else "border-gray-800")
            feats = ""
            for fx in (features or []):
                fx = (fx or "").strip()
                if fx:
                    feats += (f'<li class="flex items-start gap-2 text-sm text-gray-300">'
                              f'<i class="fa-solid fa-check text-green-400 mt-0.5"></i>{esc(fx)}</li>')
            feats_html = f'<ul class="space-y-2 mt-4 mb-6 flex-1">{feats}</ul>' if feats else '<div class="flex-1"></div>'
            badge_html = (f'<div class="text-xs font-bold uppercase tracking-widest text-blue-400 mb-2">{esc(badge)}</div>'
                          if badge else "")
            desc_html = f'<p class="text-sm text-gray-400 mt-1">{esc(desc)}</p>' if desc else ""
            return f"""
        <div class="card-hover bg-gray-900 border {border} rounded-2xl p-6 flex flex-col reveal">
          {badge_html}
          <div class="text-3xl font-extrabold text-white">{esc(price)}</div>
          <div class="font-semibold text-gray-200 mt-1">{esc(title)}</div>
          {desc_html}
          {feats_html}
          <button onclick="openAuth('register')" class="w-full bg-gradient-to-r from-green-500 to-blue-600 hover:from-green-400 hover:to-blue-500 text-white font-bold py-3 rounded-xl transition">Оформить</button>
        </div>"""

        items = s.get("items")
        cards = ""
        if isinstance(items, list) and items:
            for it in items:
                try:
                    pid = int(it.get("plan_id"))
                except (TypeError, ValueError):
                    continue
                p = plans_by_id.get(pid)
                if not p:
                    continue          # тариф не найден/выключен → карточку пропускаем
                cards += _pricing_card(
                    badge=it.get("badge") or "",
                    price=_price_of(p),
                    title=(it.get("title") or p.get("name") or ""),
                    desc=(it.get("description") or p.get("description") or ""),
                    features=it.get("features") or [],
                    highlight=bool(it.get("highlight")))
        else:
            for p in plans:
                cards += _pricing_card(
                    badge=p.get("name") or "", price=_price_of(p),
                    title=p.get("name") or "", desc=p.get("description") or "",
                    features=[], highlight=False)
        if not cards:
            cards = '<p class="text-gray-500 text-center col-span-3">Тарифы скоро появятся.</p>'
        parts.append(f"""
    <section id="pricing" class="max-w-6xl mx-auto px-4 py-16">
      {head(s)}
      <div class="grid sm:grid-cols-2 lg:grid-cols-3 gap-4">{cards}</div>
    </section>""")

    # ── FAQ ──
    if vis(cfg, "faq"):
        s = cfg.get("faq", {})
        items = ""
        for it in (s.get("items") or []):
            items += f"""
        <div class="faq-item bg-gray-900 border border-gray-800 rounded-2xl overflow-hidden reveal">
          <button class="faq-q w-full flex items-center justify-between gap-4 text-left px-5 py-4 hover:bg-gray-800/50 transition">
            <span class="font-semibold text-gray-100">{esc(it.get("q") or "")}</span>
            <i class="fa-solid fa-chevron-down faq-chev text-gray-500 flex-shrink-0"></i>
          </button>
          <div class="faq-a"><p class="px-5 pb-4 text-sm text-gray-400">{esc(it.get("a") or "")}</p></div>
        </div>"""
        parts.append(f"""
    <section id="faq" class="max-w-3xl mx-auto px-4 py-16">
      {head(s)}
      <div class="space-y-3">{items}</div>
    </section>""")

    return "".join(parts)


@app.get("/", response_class=HTMLResponse)
async def landing(request: Request):
    # Если уже залогинены через email — сразу в ЛК.
    # Sprint 2.B hotfix: cookie может ссылаться на удалённого юзера (soft-delete /
    # ручная чистка БД). В этом случае /cabinet будет редиректить обратно на /,
    # получим redirect loop. Проверяем существование юзера здесь — если нет,
    # чистим cookie и показываем landing.
    sess_uid = await auth.read_session(request)
    if sess_uid:
        async with app.state.db.acquire() as conn:
            user_exists = await conn.fetchval(
                "SELECT 1 FROM users WHERE user_id = $1 AND COALESCE(is_deleted, FALSE) = FALSE",
                int(sess_uid),
            )
        if user_exists:
            return RedirectResponse(url="/cabinet", status_code=302)
        # Stale cookie — чистим и показываем landing
        log.info("Очищаю stale session cookie для несуществующего user_id=%s", sess_uid)
        resp = RedirectResponse(url="/", status_code=302)
        resp.delete_cookie(config.SESSION_COOKIE_NAME, path="/")
        return resp
    # REG-046: если landing открыт по реф-ссылке (?ref=<short>), кнопка
    # «Войти через Telegram» сразу ведёт в бот с deep-link'ом ref_<short>,
    # чтобы рефералка сработала и для TG-flow юзеров пришедших с сайта.
    # ref валидируется ниже (alnum, <=16) — здесь только пробрасываем.
    _landing_ref = (request.query_params.get("ref") or "").strip().upper()
    _landing_ref_safe = _landing_ref if (
        len(_landing_ref) <= 16 and _landing_ref.isalnum()
    ) else ""
    if _landing_ref_safe:
        bot_link = f"https://t.me/{config.BOT_USERNAME}?start=ref_{_landing_ref_safe}"
    else:
        bot_link = f"https://t.me/{config.BOT_USERNAME}"
    email_disabled = "" if mail.is_configured() else "disabled"
    email_note = (
        "" if mail.is_configured()
        else "<p class='text-xs text-yellow-400 mb-2 text-center'>SMTP не настроен — регистрация пока недоступна.</p>"
    )
    use_turnstile = captcha.turnstile_enabled()
    turnstile_sitekey = config.TURNSTILE_SITE_KEY or ""
    turnstile_script = (
        '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" '
        'async defer></script>' if use_turnstile else ''
    )
    # CAPTCHA блок: либо Turnstile-виджет, либо math-капча
    if use_turnstile:
        lg_captcha_html = (
            f'<div class="cf-turnstile mx-auto" data-sitekey="{turnstile_sitekey}" '
            'data-callback="onTurnstileLg" data-theme="dark"></div>'
        )
        rg_captcha_html = (
            f'<div class="cf-turnstile mx-auto" data-sitekey="{turnstile_sitekey}" '
            'data-callback="onTurnstileRg" data-theme="dark"></div>'
        )
    else:
        lg_captcha_html = (
            '<div class="flex gap-2 items-center">'
            '<div class="flex-1 bg-gray-900 border border-gray-600 rounded-xl px-3 py-2.5 text-white text-sm flex items-center justify-between">'
            '<span id="lg-captcha-q" class="text-gray-300">…</span>'
            '<button type="button" onclick="loadCaptcha(\'lg\')" class="text-gray-500 hover:text-white text-xs"><i class="fa-solid fa-rotate"></i></button>'
            '</div>'
            '<input id="lg-captcha-a" type="text" inputmode="numeric" placeholder="=" class="w-16 bg-gray-900 border border-gray-600 rounded-xl px-3 py-2.5 text-white text-sm text-center focus:outline-none focus:border-green-500">'
            '</div>'
        )
        rg_captcha_html = (
            '<div class="flex gap-2 items-center">'
            '<div class="flex-1 bg-gray-900 border border-gray-600 rounded-xl px-3 py-2.5 text-white text-sm flex items-center justify-between">'
            '<span id="rg-captcha-q" class="text-gray-300">…</span>'
            '<button type="button" onclick="loadCaptcha(\'rg\')" class="text-gray-500 hover:text-white text-xs"><i class="fa-solid fa-rotate"></i></button>'
            '</div>'
            '<input id="rg-captcha-a" type="text" inputmode="numeric" placeholder="=" class="w-16 bg-gray-900 border border-gray-600 rounded-xl px-3 py-2.5 text-white text-sm text-center focus:outline-none focus:border-green-500">'
            '</div>'
        )
    use_turnstile_js = "true" if use_turnstile else "false"
    # REG-043 рефералка v2: пробрасываем ?ref=<user_short> в форму регистрации
    # и автоматически открываем модалку на вкладке «Регистрация». Сам факт
    # «инвайтер существует» проверяется на бэке — здесь только sanitization.
    # REG-046: переиспользуем _landing_ref_safe (вычислили выше для bot_link).
    ref_token = _landing_ref_safe
    ref_auto_open = "true" if ref_token else "false"
    # ?login=1 (из кнопки «Сайт» карточки подписки и т.п.) → сразу открыть
    # модалку входа на вкладке «Вход». ref имеет приоритет (регистрация).
    login_auto_open = "true" if (request.query_params.get("login")
                                 and not ref_token) else "false"
    # П.4: язык юзера + i18n тексты landing'а. lang детектится по
    # ?lang=/cookie/Accept-Language; каждый t() отдаёт кастомизированный из
    # БД текст или fallback на DEFAULTS.
    lang = _detect_lang(request)
    # Контент лендинга (редактируемый через админку) + авто-секции из БД/apps.json.
    cfg = landing_store.load()
    async with app.state.db.acquire() as conn:
        _plans = await users_store.get_plans(conn, active_only=True)
    _plans = [p for p in _plans if not p.get("is_private")]
    app_cards = _landing_app_cards()
    sections_html = _landing_sections_html(cfg, _plans, app_cards, bot_link)
    # Google-вход (GSI) — только если задан публичный Client ID.
    if config.GOOGLE_CLIENT_ID:
        import html as _html
        _gcid = _html.escape(config.GOOGLE_CLIENT_ID, quote=True)
        google_script = ('<script src="https://accounts.google.com/gsi/client" '
                         'async defer></script>')
        google_html = (
            f'<div id="g_id_onload" data-client_id="{_gcid}" '
            'data-callback="onGoogleCred" data-auto_prompt="false"></div>'
            '<div class="g_id_signin flex justify-center mb-1" data-type="standard" '
            'data-theme="filled_black" data-text="continue_with" data-shape="pill" '
            'data-logo_alignment="left" data-width="300"></div>'
        )
    else:
        google_script = ""
        google_html = ""
    auth_block = f"""
        <!-- Модалка авторизации -->
        <div id="auth-backdrop" class="hidden fixed inset-0 bg-black/70 backdrop-blur-sm z-40" onclick="closeAuth()"></div>
        <div id="auth-modal" class="hidden fixed inset-0 z-50 flex items-center justify-center p-4 pointer-events-none">
            <div class="bg-gray-800 w-full max-w-sm rounded-3xl p-6 border border-gray-700 shadow-2xl pointer-events-auto max-h-[90dvh] overflow-y-auto">
                <div class="flex justify-end -mt-2 -mr-2 mb-1">
                    <button onclick="closeAuth()" class="text-gray-400 hover:text-white p-1"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <div class="text-center mb-5">
                    <div class="inline-flex items-center justify-center w-16 h-16 rounded-2xl bg-gradient-to-br from-green-500/15 to-blue-600/15 border border-gray-700 mb-3">{_brand.icon_html(38)}</div>
                    <h3 class="text-xl font-bold text-white">Личный кабинет</h3>
                    <p id="auth-title" class="text-xs text-gray-400 mt-1">Безопасный доступ к вашей подписке</p>
                </div>

                <a href="{bot_link}" class="flex items-center justify-center gap-2 w-full bg-[#229ED9] hover:bg-[#1f8fc4] text-white font-semibold py-3 rounded-xl transition mb-3"><i class="fa-brands fa-telegram text-lg"></i> Войти через Telegram</a>
                {google_html}
                <div class="flex items-center gap-3 my-4 text-xs text-gray-500"><span class="flex-1 h-px bg-gray-700"></span>или по email<span class="flex-1 h-px bg-gray-700"></span></div>

                <div class="flex gap-1 mb-4 bg-gray-900 rounded-xl p-1 text-sm">
                    <button id="atab-login" onclick="authTab('login')" class="flex-1 py-2 rounded-lg bg-gray-700 text-white font-semibold">Вход</button>
                    <button id="atab-reg" onclick="authTab('register')" class="flex-1 py-2 rounded-lg text-gray-400">Регистрация</button>
                </div>
                {email_note}

                <!-- Login form. REG-024: Enter в email — переключает фокус
                     на пароль (не submit). Менеджеры паролей часто перехватывают
                     focus с email → blur → авто-submit давал ошибку «пустой пароль».
                     Полностью обнуляем дефолтный submit (return false в onkeydown). -->
                <form id="form-login" class="space-y-2" onsubmit="event.preventDefault(); authLogin(); return false;">
                    <input id="lg-email" name="username" type="email" autocomplete="username" autocapitalize="off" autocorrect="off" spellcheck="false" placeholder="Email" onkeydown="if(event.key==='Enter'){{event.preventDefault();document.getElementById('lg-pass').focus();return false;}}" class="w-full bg-gray-900 border border-gray-600 rounded-xl px-3 py-2.5 text-white text-sm focus:outline-none focus:border-green-500">
                    <div class="relative">
                        <input id="lg-pass" name="current-password" type="password" autocomplete="current-password" placeholder="Пароль" class="w-full bg-gray-900 border border-gray-600 rounded-xl px-3 py-2.5 pr-10 text-white text-sm focus:outline-none focus:border-green-500">
                        <button type="button" onclick="togglePwd('lg-pass', this)" class="absolute right-2 top-1/2 -translate-y-1/2 text-gray-400 hover:text-white p-1"><i class="fa-regular fa-eye"></i></button>
                    </div>
                    {lg_captcha_html}
                    <button type="submit" class="w-full bg-green-600 hover:bg-green-500 font-bold py-2.5 rounded-xl text-sm mt-2">Войти</button>
                </form>

                <!-- Register form -->
                <form id="form-register" class="space-y-2 hidden" onsubmit="event.preventDefault(); if(document.getElementById('rg-code-block').classList.contains('hidden')) {{ authRegister(); }} else {{ authVerify(); }} return false;">
                    <input id="rg-email" name="username" type="email" autocomplete="username" autocapitalize="off" autocorrect="off" spellcheck="false" placeholder="Email" onkeydown="if(event.key==='Enter'){{event.preventDefault();document.getElementById('rg-pass').focus();return false;}}" class="w-full bg-gray-900 border border-gray-600 rounded-xl px-3 py-2.5 text-white text-sm focus:outline-none focus:border-green-500" {email_disabled}>
                    <div class="relative">
                        <input id="rg-pass" name="new-password" type="password" autocomplete="new-password" placeholder="Пароль (минимум 8)" onkeydown="if(event.key==='Enter'){{event.preventDefault();document.getElementById('rg-pass2').focus();return false;}}" class="w-full bg-gray-900 border border-gray-600 rounded-xl px-3 py-2.5 pr-10 text-white text-sm focus:outline-none focus:border-green-500" oninput="validatePwdMatch()" {email_disabled}>
                        <button type="button" onclick="togglePwd('rg-pass', this)" class="absolute right-2 top-1/2 -translate-y-1/2 text-gray-400 hover:text-white p-1"><i class="fa-regular fa-eye"></i></button>
                    </div>
                    <div class="relative">
                        <input id="rg-pass2" name="new-password-confirm" type="password" autocomplete="new-password" placeholder="Пароль ещё раз" class="w-full bg-gray-900 border border-gray-600 rounded-xl px-3 py-2.5 pr-10 text-white text-sm focus:outline-none focus:border-green-500" oninput="validatePwdMatch()" {email_disabled}>
                        <button type="button" onclick="togglePwd('rg-pass2', this)" class="absolute right-2 top-1/2 -translate-y-1/2 text-gray-400 hover:text-white p-1"><i class="fa-regular fa-eye"></i></button>
                    </div>
                    <p id="rg-pwd-hint" class="text-xs text-center"></p>
                    {rg_captcha_html}
                    <button id="rg-submit" type="submit" class="w-full bg-green-600 hover:bg-green-500 font-bold py-2.5 rounded-xl text-sm mt-2" {email_disabled}>Получить код на email</button>

                    <!-- Шаг 2: поле кода. Появляется после отправки -->
                    <div id="rg-code-block" class="space-y-2 hidden pt-2 border-t border-gray-700">
                        <p class="text-xs text-gray-400 pt-2">Введите код из письма (6 цифр):</p>
                        <input id="rg-code" type="text" inputmode="numeric" maxlength="6" autocomplete="one-time-code" autocapitalize="off" placeholder="000000" oninput="onCodeInput(this)" class="w-full bg-gray-900 border border-gray-600 rounded-xl px-3 py-2.5 text-white text-sm text-center tracking-widest focus:outline-none focus:border-green-500">
                        <button type="button" onclick="authVerify()" class="w-full bg-green-600 hover:bg-green-500 font-bold py-2.5 rounded-xl text-sm">Подтвердить и войти</button>
                        <button type="button" onclick="rgResetStep1()" class="w-full text-xs text-gray-400 hover:text-white">← Запросить код заново</button>
                    </div>
                </form>

                <p id="auth-msg" class="text-sm mt-3 text-center"></p>

                <div class="grid grid-cols-3 gap-2 mt-5 pt-4 border-t border-gray-700 text-center">
                    <div><div class="text-yellow-400 text-lg">⚡</div><div class="text-[11px] text-gray-300 font-semibold">Скорость</div><div class="text-[9px] text-gray-500">высокая пропускная способность</div></div>
                    <div><div class="text-green-400 text-lg">🔒</div><div class="text-[11px] text-gray-300 font-semibold">Приватность</div><div class="text-[9px] text-gray-500">без логов</div></div>
                    <div><div class="text-blue-400 text-lg">🌍</div><div class="text-[11px] text-gray-300 font-semibold">Весь мир</div><div class="text-[9px] text-gray-500">50+ локаций</div></div>
                </div>
            </div>
        </div>

        {turnstile_script}
        {google_script}
        <script>
        const USE_TURNSTILE = {use_turnstile_js};
        const REF_TOKEN = "{ref_token}";
        const REF_AUTO_OPEN = {ref_auto_open};
        const LOGIN_AUTO_OPEN = {login_auto_open};
        // Google Identity Services: callback получает id_token → шлём на бэк.
        function onGoogleCred(resp) {{
            if (!resp || !resp.credential) return;
            fetch('/api/auth/google', {{
                method: 'POST', headers: {{'Content-Type': 'application/json'}},
                body: JSON.stringify({{credential: resp.credential, ref: REF_TOKEN}}),
            }}).then(function(r){{ return r.json(); }}).then(function(j){{
                if (j.status === 'ok') {{ window.location.href = j.redirect || '/cabinet'; }}
                else {{ _showMsg(j.msg || 'Ошибка входа через Google', false); }}
            }}).catch(function(){{ _showMsg('Сбой сети', false); }});
        }}
        const _captchaState = {{lg: null, rg: null}};
        const _turnstileState = {{lg: '', rg: ''}};
        // Turnstile callbacks (используются если USE_TURNSTILE=true)
        function onTurnstileLg(token) {{ _turnstileState.lg = token; }}
        function onTurnstileRg(token) {{ _turnstileState.rg = token; }}

        async function loadCaptcha(prefix) {{
            if (USE_TURNSTILE) return;  // Turnstile сам перезагружается
            const r = await fetch('/api/auth/captcha');
            const j = await r.json();
            if (j.status === 'ok') {{
                _captchaState[prefix] = j.token;
                const q = document.getElementById(prefix + '-captcha-q');
                if (q) q.innerText = j.question + ' =';
                const ans = document.getElementById(prefix + '-captcha-a');
                if (ans) ans.value = '';
            }}
        }}

        function _resetTurnstile() {{
            if (USE_TURNSTILE && window.turnstile) {{
                try {{ window.turnstile.reset(); }} catch(e) {{}}
                _turnstileState.lg = '';
                _turnstileState.rg = '';
            }}
        }}

        function validatePwdMatch() {{
            const a = document.getElementById('rg-pass').value;
            const b = document.getElementById('rg-pass2').value;
            const hint = document.getElementById('rg-pwd-hint');
            if (!b) {{ hint.innerText = ''; hint.className = 'text-xs text-center'; return true; }}
            if (a === b) {{
                hint.innerText = '✓ пароли совпадают';
                hint.className = 'text-xs text-center text-green-400';
                return true;
            }}
            hint.innerText = '✗ пароли не совпадают';
            hint.className = 'text-xs text-center text-red-400';
            return false;
        }}

        function openAuth(initialTab) {{
            document.getElementById('auth-backdrop').classList.remove('hidden');
            document.getElementById('auth-modal').classList.remove('hidden');
            const tab = initialTab || 'login';
            authTab(tab);
            loadCaptcha('lg');
            loadCaptcha('rg');
            // Autofocus на первое поле — иначе юзер должен сначала кликнуть.
            setTimeout(() => {{
                const id = tab === 'register' ? 'rg-email' : 'lg-email';
                const el = document.getElementById(id);
                if (el) el.focus();
            }}, 50);
        }}
        function closeAuth() {{
            document.getElementById('auth-backdrop').classList.add('hidden');
            document.getElementById('auth-modal').classList.add('hidden');
            document.getElementById('auth-msg').innerText = '';
        }}

        function togglePwd(id, btn) {{
            const inp = document.getElementById(id);
            const isHidden = inp.type === 'password';
            inp.type = isHidden ? 'text' : 'password';
            btn.innerHTML = isHidden ? '<i class="fa-regular fa-eye-slash"></i>' : '<i class="fa-regular fa-eye"></i>';
        }}

        function authTab(name) {{
            document.getElementById('form-login').classList.toggle('hidden', name !== 'login');
            document.getElementById('form-register').classList.toggle('hidden', name !== 'register');
            document.getElementById('atab-login').className = (name === 'login')
                ? 'flex-1 py-2 rounded-lg bg-gray-700 text-white font-semibold'
                : 'flex-1 py-2 rounded-lg text-gray-400';
            document.getElementById('atab-reg').className = (name === 'register')
                ? 'flex-1 py-2 rounded-lg bg-gray-700 text-white font-semibold'
                : 'flex-1 py-2 rounded-lg text-gray-400';
            document.getElementById('auth-msg').innerText = '';
        }}

        function _showMsg(text, ok) {{
            const m = document.getElementById('auth-msg');
            m.innerText = text;
            m.className = 'text-sm mt-3 text-center ' + (ok ? 'text-green-400' : 'text-red-400');
        }}

        function _captchaPayload(prefix) {{
            if (USE_TURNSTILE) {{
                return {{turnstile_token: _turnstileState[prefix] || ''}};
            }}
            const ansEl = document.getElementById(prefix + '-captcha-a');
            return {{
                captcha_token: _captchaState[prefix] || '',
                captcha_answer: ansEl ? ansEl.value : '',
            }};
        }}

        async function authLogin() {{
            const body = {{
                email: document.getElementById('lg-email').value.trim(),
                password: document.getElementById('lg-pass').value,
                ..._captchaPayload('lg'),
            }};
            const r = await fetch('/api/auth/login', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body: JSON.stringify(body)}});
            const j = await r.json();
            if (j.status === 'ok') {{ window.location.href = j.redirect || '/cabinet'; }}
            else {{ _showMsg(j.msg || 'Ошибка', false); _resetTurnstile(); loadCaptcha('lg'); }}
        }}

        async function authRegister() {{
            if (!validatePwdMatch()) {{ _showMsg('Пароли не совпадают', false); return; }}
            const body = {{
                email: document.getElementById('rg-email').value.trim(),
                password: document.getElementById('rg-pass').value,
                password_confirm: document.getElementById('rg-pass2').value,
                ref: REF_TOKEN,
                ..._captchaPayload('rg'),
            }};
            const r = await fetch('/api/auth/register', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body: JSON.stringify(body)}});
            const j = await r.json();
            if (j.status === 'ok') {{
                _showMsg(j.msg || 'Код отправлен на email', true);
                document.getElementById('rg-code-block').classList.remove('hidden');
                document.getElementById('rg-submit').classList.add('hidden');
                // Блокируем поля чтобы юзер не менял
                ['rg-email','rg-pass','rg-pass2'].forEach(id => {{
                    document.getElementById(id).disabled = true;
                }});
                const ansEl = document.getElementById('rg-captcha-a');
                if (ansEl) ansEl.disabled = true;
                document.getElementById('rg-code').focus();
            }} else {{
                _showMsg(j.msg || 'Ошибка', false);
                _resetTurnstile();
                loadCaptcha('rg');
            }}
        }}

        function rgResetStep1() {{
            document.getElementById('rg-code-block').classList.add('hidden');
            document.getElementById('rg-submit').classList.remove('hidden');
            ['rg-email','rg-pass','rg-pass2'].forEach(id => {{
                document.getElementById(id).disabled = false;
            }});
            const ansEl = document.getElementById('rg-captcha-a');
            if (ansEl) ansEl.disabled = false;
            _resetTurnstile();
            loadCaptcha('rg');
            _showMsg('', true);
        }}

        let _verifyInFlight = false;
        async function authVerify() {{
            if (_verifyInFlight) return;
            const codeEl = document.getElementById('rg-code');
            const code = (codeEl.value || '').trim();
            if (code.length !== 6) return;
            _verifyInFlight = true;
            const body = {{
                email: document.getElementById('rg-email').value.trim(),
                code,
            }};
            try {{
                const r = await fetch('/api/auth/verify', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body: JSON.stringify(body)}});
                const j = await r.json();
                if (j.status === 'ok') {{ window.location.href = j.redirect || '/cabinet'; return; }}
                _showMsg(j.msg || 'Ошибка', false);
                codeEl.value = '';
                codeEl.focus();
            }} finally {{ _verifyInFlight = false; }}
        }}

        // Auto-submit при вводе 6-й цифры. Нецифры фильтруются (paste/keypad).
        function onCodeInput(el) {{
            const digits = (el.value || '').replace(/\\D/g, '').slice(0, 6);
            if (el.value !== digits) el.value = digits;
            if (digits.length === 6) authVerify();
        }}

        // REG-043: ?ref=<short> → автоматически открываем модалку на
        // вкладке «Регистрация», чтобы юзер по реферальной ссылке сразу
        // увидел форму. ref передаётся в authRegister через REF_TOKEN.
        if (REF_AUTO_OPEN) {{
            window.addEventListener('DOMContentLoaded', () => openAuth('register'));
        }} else if (LOGIN_AUTO_OPEN) {{
            // ?login=1 — сразу открыть модалку входа (кнопка «Сайт» из подписки).
            window.addEventListener('DOMContentLoaded', () => openAuth('login'));
        }}
        </script>
    """
    page = _LANDING_SHELL.format(
        title_tag="SihaVPN — Сиха ВПН, VPN с личным кабинетом",
        favicon_links=_FAVICON_LINKS, logo_css=_LOGO_STYLE,
        landing_css=_LANDING_CSS, seo_head=_landing_seo_head(),
        logo_html=_brand.header_logo_html(),
        logo_footer_html=_brand.logo_html(40, animated=False), bot_link=bot_link,
        sections=sections_html, auth_block=auth_block,
        support_url=config.SUPPORT_URL, support_email=config.SUPPORT_EMAIL,
        support_js=_SUPPORT_EMAIL_JS, ads_script=_ADS_BANNER_JS,
        landing_js=_LANDING_JS,
        # Веб-livechat (Ф2): на лендинге посетитель всегда аноним (залогиненного
        # редиректит в /cabinet выше) → форма имя+контакт+капча.
        support_widget=support_widget.render(
            enabled=config.SUPPORT_WEB_ENABLED, logged_in=False,
            use_turnstile=use_turnstile, turnstile_sitekey=turnstile_sitekey,
            nudge_text=config.SUPPORT_WEB_NUDGE_TEXT,
            upload_enabled=config.SUPPORT_WEB_UPLOAD_ENABLED,
            max_image_mb=config.SUPPORT_UPLOAD_MAX_IMAGE_MB,
            max_file_mb=config.SUPPORT_UPLOAD_MAX_FILE_MB,
            max_video_mb=config.SUPPORT_UPLOAD_MAX_VIDEO_MB),
    )
    resp = HTMLResponse(page)
    # П.4: сохраняем выбранный язык в cookie, чтобы следующая навигация
    # без ?lang= помнила предпочтение. Не HttpOnly — JS баннера/переключателя
    # может его прочитать. Sliding TTL 90 дней; SameSite=Lax чтобы работало
    # при переходе с внешних ссылок (реферальных партнёров и т.п.).
    if request.query_params.get("lang"):
        resp.set_cookie(
            _LANG_COOKIE, lang, max_age=90 * 86400,
            httponly=False, samesite="lax",
        )
    return resp


_MEDIA_ROOT = Path(__file__).resolve().parent.parent / "frontend" / "files"
# The Mini App and the browser cabinet share this exact local asset.
_TIME_JS = (_MEDIA_ROOT.parent / "static" / "time.js").read_text(encoding="utf-8")


@app.get("/media/{kind}/{name}")
async def admin_media(kind: str, name: str):
    """Отдаёт медиа, загруженное из админки: карточки лендинга (`landing`),
    кнопки способов оплаты (`pay`), картинка/видео экранов бота (`bot`).
    Раздел — только из белого списка (`utils.media_kind`), имя файла — простое
    (без путей): защита от traversal; тип по расширению
    (`utils.media_content_type` — один источник с загрузкой)."""
    import os as _os
    if utils.media_kind(kind) != kind:
        return Response(status_code=404)
    safe = _os.path.basename(name)
    if safe != name or "/" in name or "\\" in name:
        return Response(status_code=404)
    path = _MEDIA_ROOT / kind / safe
    if not path.exists() or not path.is_file():
        return Response(status_code=404)
    mt = utils.media_content_type(safe)
    if not mt:
        return Response(status_code=404)
    return FileResponse(path, media_type=mt,
                        headers={"Cache-Control": "public, max-age=86400"})


def _brand_file_response(name: str, request: Request | None = None):
    """Отдать ассет бренда (белый список core/brand.ASSETS) или 404. С актуальным
    ?v= — кэш навсегда (immutable), иначе сутки."""
    path = _brand.asset_path(name)
    if path is None:
        return Response(status_code=404)
    v = request.query_params.get("v") if request is not None else None
    return FileResponse(path, media_type=_brand.ASSETS[name],
                        headers=_brand.cache_headers(name, v))


@app.get("/api/brand/{name}")
async def brand_asset(name: str, request: Request):
    """Картинки бренда (лого-слои, щит VS, фавиконы). Под /api/ — этот префикс
    проксируют и edge-домены ЛК, так что лого/фавикон видны и через них."""
    return _brand_file_response(name, request)


@app.get("/favicon.ico")
async def favicon_ico():
    """Корневой фавикон (браузер просит его сам; так фавикон есть и у админки)."""
    return _brand_file_response("favicon.ico")


@app.get("/apple-touch-icon.png")
async def apple_touch_icon():
    return _brand_file_response("apple-touch-icon.png")


@app.get("/favicon.svg")
async def favicon_svg():
    """Совместимость со старой ссылкой: SVG-обёртка над PNG-фавиконом (страницы
    ссылаются на /api/brand/favicon-32.png)."""
    svg = _brand.favicon_svg()
    if svg is None:
        return Response(status_code=404)
    return Response(content=svg, media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.get("/logo.png")
async def site_logo():
    """Знак бренда «щит VS», 256px (JSON-LD Organization.logo, внешние ссылки)."""
    return _brand_file_response("logo-256.png")


@app.get("/privacy", response_class=HTMLResponse)
async def page_privacy():
    return await _render_message_page("Политика конфиденциальности", "privacy_policy")


@app.get("/terms", response_class=HTMLResponse)
async def page_terms():
    return await _render_message_page("Пользовательское соглашение", "terms_of_service")


@app.get("/pricing", response_class=HTMLResponse)
async def page_pricing(request: Request):
    # Авторизованному юзеру показываем и приватные тарифы, к которым у него есть
    # доступ (get_plans_for_user учитывает grant'ы) — как в боте. Гостю — только
    # публичные активные.
    user_id = await _user_id_from_request(request)
    async with app.state.db.acquire() as conn:
        if user_id:
            plans = await users_store.get_plans_for_user(
                conn, user_id, active_only=True)
        else:
            plans = await users_store.get_plans(conn, active_only=True)
    if not user_id:
        plans = [p for p in plans if not p.get("is_private")]
    import html as _html
    default_grid = bypass_settings.tier_prices()
    desc_map: dict[str, dict] = {}
    row_list = []
    if plans:
        for p in plans:
            grid = bypass.effective_tier_prices(p.get("price_tiers"), default_grid)
            price_label = bypass.plan_price_label(
                p.get("billing_period"), p.get("price_per_day"), grid)
            desc = (p.get("description") or "").strip()
            if desc:
                # Ключ = plan_id (не позиционный индекс): позволяет deep-link
                # из бота `/pricing?plan=<id>` авто-открыть нужное описание.
                pid = str(p["id"])
                desc_map[pid] = {"name": p["name"], "desc": desc}
                desc_cell = (
                    f'<button onclick="showPlanDesc(\'{pid}\')" id="plan-row-{pid}" '
                    f'class="text-blue-400 hover:underline text-sm">Подробнее</button>')
            else:
                desc_cell = '<span class="text-gray-500">—</span>'
            row_list.append(
                f'<tr class="border-t border-gray-700">'
                f'<td class="px-4 py-3 font-semibold whitespace-nowrap">{_html.escape(p["name"])}</td>'
                f'<td class="px-4 py-3 whitespace-nowrap">{price_label}</td>'
                f'<td class="px-4 py-3">{desc_cell}</td>'
                f'</tr>'
            )
        rows_html = "".join(row_list)
    else:
        rows_html = (
            f'<tr class="border-t border-gray-700">'
            f'<td class="px-4 py-3 font-semibold whitespace-nowrap">Standard</td>'
            f'<td class="px-4 py-3 whitespace-nowrap">{config.PRICE_PER_DEVICE:.2f} ₽/день</td>'
            f'<td class="px-4 py-3"><span class="text-gray-500">—</span></td>'
            f'</tr>'
        )
    body = f"""
        <p class="mb-6">Стоимость зависит от тарифа: подневные тарифы оплачиваются ежедневно с баланса (за каждую активную подписку), месячные — разовым платежом за выбранный период.</p>
        <div class="overflow-x-auto bg-gray-800 rounded-2xl border border-gray-700">
            <table class="min-w-full text-sm">
                <thead class="bg-gray-700 text-gray-200">
                    <tr>
                        <th class="px-4 py-3 text-left">Тариф</th>
                        <th class="px-4 py-3 text-left">Цена</th>
                        <th class="px-4 py-3 text-left">Описание</th>
                    </tr>
                </thead>
                <tbody>
                    {rows_html}
                </tbody>
            </table>
        </div>
        <p class="text-xs text-gray-400 mt-4">Если баланса недостаточно — подписка автоматически приостанавливается до пополнения. Никаких автоматических списаний картой не происходит.</p>
    """ + _PRICING_DESC_MODAL.replace("__DESC_JSON__", json.dumps(desc_map, ensure_ascii=False))
    return HTMLResponse(_doc_page(title="Тарифы", body=body))


# Sprint 3.B: обмен одноразового entry_token (от бота) на v2 cookie-сессию.
# Old /cabinet/{magic_token} остаётся для backward-compat ещё ~30 дней.
@app.get("/auth/from_bot/{entry_token}")
async def auth_from_bot(entry_token: str, then: str = ""):
    """Bot выдал entry_token (TTL ENTRY_TOKEN_TTL_DAYS дней в Redis).
    Обменяем на cookie-сессию и редиректим на /cabinet. Токен multi-use,
    одна и та же ссылка работает много раз пока живёт. Новое нажатие
    «Личный кабинет» в боте инвалидирует прежний токен — старая ссылка
    перестаёт работать.

    `then` (строгий allowlist в entry_tokens) переносит намерение В ЛК через
    query редиректа (а НЕ #-якорь — его location.replace теряет): 'linkgoogle'
    → /cabinet?linkgoogle=1 (ЛК в браузере сам откроет привязку Google)."""
    dest = entry_tokens.cabinet_dest(then)   # только '/cabinet' | '/cabinet?linkgoogle=1'
    log.info("auth_from_bot called: token_prefix=%s (len=%d)",
             entry_token[:8] if entry_token else "<empty>", len(entry_token or ""))
    if not entry_token or len(entry_token) < 10 or len(entry_token) > 200:
        log.warning("auth_from_bot: token length out of range")
        return _render_expired_link_page()
    try:
        user_id_str = await redis_store.get(entry_tokens.tg_key(entry_token))
    except Exception as e:
        log.warning("auth_from_bot Redis error: %s", e)
        return _render_expired_link_page()
    if not user_id_str:
        log.info("auth_from_bot: token NOT in Redis (expired/replaced)")
        return _render_expired_link_page()
    try:
        user_id = int(user_id_str)
    except (TypeError, ValueError):
        log.warning("auth_from_bot: bad user_id in Redis: %r", user_id_str)
        return _render_expired_link_page()
    async with app.state.db.acquire() as conn:
        exists = await conn.fetchval(
            "SELECT 1 FROM users WHERE user_id = $1 "
            "AND COALESCE(is_deleted, FALSE) = FALSE",
            user_id,
        )
    if not exists:
        log.warning("auth_from_bot: user_id=%s не существует или soft-deleted", user_id)
        return _render_expired_link_page()
    # ВАЖНО: НЕ 302-редирект с Set-Cookie. В in-app webview Telegram кука на 302 часто
    # не успевает примениться ДО перехода на /cabinet → /cabinet видит пустую сессию →
    # лендит на логин, и ЛК «открывается только со второго раза» (боевой баг). Отдаём
    # 200 HTML: кука ставится заголовком (гарантированно применяется при парсинге
    # страницы), затем клиентский редирект на /cabinet уже С кукой. meta-refresh —
    # фолбэк без JS.
    resp = HTMLResponse(content=(
        "<!doctype html><html lang='ru'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<meta http-equiv='refresh' content='0;url={dest}'>"
        "<title>SihaVPN</title></head>"
        "<body style='margin:0;background:#0b1220;color:#9ca3af;font-family:sans-serif'>"
        "<div style='height:100vh;display:flex;align-items:center;justify-content:center'>"
        "Открываем кабинет…</div>"
        f"<script>location.replace('{dest}');</script>"
        f"<noscript><a href='{dest}' style='color:#60a5fa'>Открыть кабинет</a></noscript>"
        "</body></html>"))
    resp.set_cookie(
        config.SESSION_COOKIE_NAME,
        # Sprint 3.B.fix: entry_token в payload — сессия revoked когда бот
        # выдаёт новый токен (старый entry:tg:{X} удаляется → read_session видит
        # mismatch → возвращает None → юзер выкидывается из всех старых браузеров).
        await auth.create_session_cookie(user_id, entry_token=entry_token),
        httponly=True,
        # samesite=none (на https): на десктопе Telegram открывает web-app в
        # cross-site iframe, а Lax туда не отправляется → редирект /cabinet без
        # куки → юзер лендит на логин. None+Secure долетает и в iframe. CSRF
        # держит подписанный токен, не SameSite (см. _session_samesite).
        samesite=_session_samesite(),
        secure=config.CABINET_BASE_URL.startswith("https"),
        path="/",
        max_age=config.SESSION_TTL_DAYS * 86400,
    )
    log.info("auth_from_bot SUCCESS: uid=%s, cookie set (et bound), HTML→/cabinet",
             user_id)
    return resp


@app.get("/impersonate/{imp_token}")
async def admin_impersonate(imp_token: str):
    """Админ-имперсонизация ЛК: вход в кабинет юзера по ОДНОРАЗОВОМУ токену,
    выданному админкой (`POST /admin/api/users/{uid}/impersonate` под паролем
    админа). Токен живёт в Redis `imp:<token>` (TTL 300с) и ПОТРЕБЛЯЕТСЯ GETDEL.
    Ставит ОБЫЧНУЮ сессию юзера (полный доступ — админ действует от его имени) +
    НЕ-httponly маркер `siha_imp` для баннера «режим администратора». Гейт
    `ADMIN_IMPERSONATE_ENABLED`; сам факт имперсонизации логирует админка (аудит)."""
    if not config.ADMIN_IMPERSONATE_ENABLED:
        return _render_expired_link_page()
    if not imp_token or len(imp_token) < 10 or len(imp_token) > 200:
        return _render_expired_link_page()
    try:
        uid_str = await redis_store.getdel(f"imp:{imp_token}")   # одноразовый
    except Exception as e:                                       # noqa: BLE001
        log.warning("admin_impersonate redis error: %s", e)
        return _render_expired_link_page()
    if not uid_str:
        return _render_expired_link_page()
    try:
        user_id = int(uid_str)
    except (TypeError, ValueError):
        return _render_expired_link_page()
    async with app.state.db.acquire() as conn:
        exists = await conn.fetchval(
            "SELECT 1 FROM users WHERE user_id = $1 "
            "AND COALESCE(is_deleted, FALSE) = FALSE",
            user_id,
        )
    if not exists:
        return _render_expired_link_page()
    log.info("admin_impersonate: вход в ЛК uid=%s", user_id)
    # HTML-редирект (как auth_from_bot): кука ставится заголовком и гарантированно
    # применяется до перехода на /cabinet (в т.ч. в cross-site iframe админки).
    resp = HTMLResponse(content=(
        "<!doctype html><html lang='ru'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<meta http-equiv='refresh' content='0;url=/cabinet'>"
        "<title>SihaVPN</title></head>"
        "<body style='margin:0;background:#0b1220;color:#9ca3af;font-family:sans-serif'>"
        "<div style='height:100vh;display:flex;align-items:center;justify-content:center'>"
        "Открываем кабинет…</div>"
        "<script>location.replace('/cabinet');</script></body></html>"))
    _secure = config.CABINET_BASE_URL.startswith("https")
    resp.set_cookie(
        config.SESSION_COOKIE_NAME,
        await auth.create_session_cookie(user_id),   # без entry_token — обычная сессия
        httponly=True, samesite=_session_samesite(), secure=_secure,
        path="/", max_age=config.SESSION_TTL_DAYS * 86400,
    )
    # Маркер баннера «режим администратора» (не секрет; читается серверным
    # рендером ЛК через request.cookies; снимается на /api/auth/logout).
    resp.set_cookie(
        "siha_imp", "1", httponly=False, samesite=_session_samesite(),
        secure=_secure, path="/", max_age=2 * 3600,
    )
    return resp


# ──────────── Telegram Main Mini App «Open» (initData-авторизация) ────────────
# Кнопка «Open» снаружи (список чатов + профиль бота) — Telegram Main Mini App,
# URL статический (`{CABINET_BASE_URL}/tgapp`, включается в BotFather → Configure
# Mini App). Telegram грузит /tgapp в webview и кладёт подписанные данные в
# URL-фрагмент `#tgWebAppData=…`. Лоадер читает их и обменивает на сессию через
# /api/auth/tgwebapp (подпись проверяет бот). frame-ancestors + SameSite=None
# (см. _session_samesite / security_headers) обеспечивают работу в iframe ПК.
_TGAPP_LOADER_HTML = """<!doctype html>
<html lang="ru"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SihaVPN</title>
__FAVICON_LINKS__
__LOGO_STYLE__
</head><body style="margin:0;background:#0f172a;color:#e2e8f0;font-family:system-ui,-apple-system,sans-serif">
<div style="display:flex;flex-direction:column;align-items:center;justify-content:center;gap:16px;min-height:100vh;min-height:100dvh;font-size:15px;text-align:center">__LOADER_LOGO__<div>Открываем личный кабинет…</div></div>
<script>
(function(){
  function go(u){ location.replace(u); }
  try {
    var h = location.hash ? location.hash.slice(1) : "";
    var initData = new URLSearchParams(h).get("tgWebAppData") || "";
    if (!initData) { go("/"); return; }
    // PAY_SITE_ONLY_ENABLED: помечаем ЭТОТ webview как Mini App (есть initData).
    // sessionStorage пер-вкладка/webview, переживает replace→/cabinet и НЕ течёт в
    // обычную вкладку браузера (в отличие от cookie/localStorage). Кабинет по нему
    // прячет пополнение (оплата только на сайте в браузере, где флага нет).
    try { sessionStorage.setItem("siha_ctx_tg", "1"); } catch (e) {}
    fetch("/api/auth/tgwebapp", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      credentials: "include",
      body: JSON.stringify({init_data: initData})
    }).then(function(r){ go(r.ok ? "/cabinet" : "/"); })
      .catch(function(){ go("/"); });
  } catch (e) { go("/"); }
})();
</script>
</body></html>""".replace("__FAVICON_LINKS__", _FAVICON_LINKS).replace(
    "__LOGO_STYLE__", _LOGO_STYLE).replace("__LOADER_LOGO__", _brand.loader_logo_html())


@app.get("/tgapp", response_class=HTMLResponse)
async def tgapp_loader():
    """Main Mini App лоадер: читает `tgWebAppData` из URL-фрагмента (виден
    только JS, не серверу) и POSTит его на /api/auth/tgwebapp. Публичный GET,
    сессии не требует; без внешнего SDK (CSP не трогаем).

    SECURITY: чистим любую существующую сессию ПРИ ЗАГРУЗКЕ, до initData-обмена.
    Так даже при сетевой ошибке POST (лоадер уходит на `/`) не утечёт старая/чужая
    кука через landing→/cabinet. Успешный POST заново поставит корректную сессию."""
    resp = HTMLResponse(_TGAPP_LOADER_HTML)
    _clear_session_cookie(resp)
    return resp


@app.post("/api/auth/tgwebapp")
async def auth_tgwebapp(body: TgWebAppAuth):
    """Обмен подписанного Telegram initData на cookie-сессию. Подпись
    проверяется bot-токеном (auth.validate_tg_webapp_init_data). Юзер должен
    быть уже зарегистрирован (через бот) — иначе 404 и лоадер уводит на лендинг.

    SECURITY: на ЛЮБОЙ неудаче initData ОБЯЗАТЕЛЬНО чистим существующую куку.
    Mini App авторитетен по initData; без очистки на Telegram Web (общие куки
    браузера / iframe) чужая или старая сессия утекала бы: лоадер уходит на `/`,
    а landing по уцелевшей куке редиректит в /cabinet → показывался ЧУЖОЙ ЛК."""
    def _fail(msg: str, code: int):
        r = JSONResponse({"status": "error", "msg": msg}, status_code=code)
        _clear_session_cookie(r)
        return r

    data = auth.validate_tg_webapp_init_data(
        body.init_data, config.BOT_TOKEN, config.TG_WEBAPP_INITDATA_TTL_SEC)
    if not data:
        log.info("auth_tgwebapp: invalid/stale initData")
        return _fail("Не удалось подтвердить Telegram-данные", 401)
    tg_user = data.get("_user") or {}
    tg_id = tg_user.get("id")
    if not tg_id:
        log.info("auth_tgwebapp: initData без user.id")
        return _fail("Нет данных пользователя", 401)
    async with app.state.db.acquire() as conn:
        uid = await conn.fetchval(
            "SELECT user_id FROM users WHERE tg_id = $1 "
            "AND COALESCE(is_deleted, FALSE) = FALSE",
            int(tg_id),
        )
    if not uid:
        log.info("auth_tgwebapp: tg_id=%s не зарегистрирован", tg_id)
        return _fail("Аккаунт не найден — откройте бота", 404)
    resp = JSONResponse({"status": "ok"})
    await _set_session_cookie(resp, uid)
    log.info("auth_tgwebapp SUCCESS: tg_id=%s → uid=%s, cookie set", tg_id, uid)
    return resp


@app.get("/cabinet", response_class=HTMLResponse)
async def open_cabinet_session(request: Request):
    """Sprint 3.B.fix4: основной endpoint для ЛК. Cookie-based, без
    magic_token в URL. И email-юзеры, и TG-юзеры (после /auth/from_bot/)
    попадают сюда."""
    user_id = await auth.read_session(request)
    log.info("/cabinet: read_session → user_id=%s, has-cookie=%s",
             user_id, bool(request.cookies.get(config.SESSION_COOKIE_NAME)))
    if not user_id:
        return RedirectResponse(url="/", status_code=302)
    # ?linkgoogle=1 — пришли из мини-аппа «Привязать Google» через браузер:
    # ЛК сам откроет привязку Google (One-Tap). См. api_auth_browser_entry.
    auto_link_google = request.query_params.get("linkgoogle") == "1"
    # Маркер имперсонизации (вошли из админки) → баннер «режим администратора».
    impersonating = request.cookies.get("siha_imp") == "1"
    return await _render_cabinet_response(
        user_id, auto_link_google=auto_link_google, impersonating=impersonating)


def _pay_methods_for(user_id: int) -> list[dict]:
    """Способы оплаты, которые показываем ЭТОМУ юзеру (гейт раскатки
    PAYMENT_METHOD_PICKER_USERS). Один источник для списка кнопок и для их
    раскладки — иначе ряды разъедутся с кнопками."""
    if not payments.method_picker_on(user_id, config.PAYMENT_METHOD_PICKER_USERS):
        return []
    return payments.enabled_methods()


async def _render_cabinet_response(
        user_id: int, *, auto_link_google: bool = False, impersonating: bool = False,
) -> HTMLResponse | RedirectResponse:
    """Загружает данные юзера и рендерит ЛК. Возвращает RedirectResponse → /
    если user_id невалиден (soft-delete / удалён)."""
    async with app.state.db.acquire() as conn:
        user = await conn.fetchrow(
            """SELECT * FROM users
               WHERE user_id = $1 AND COALESCE(is_deleted, FALSE) = FALSE""",
            user_id,
        )
        if not user:
            resp = RedirectResponse(url="/", status_code=302)
            resp.delete_cookie(config.SESSION_COOKIE_NAME, path="/")
            return resp

        balance_main = float(user["balance_main"])
        balance_bonus = float(user["balance_bonus"])
        balance = round(balance_main + balance_bonus, 2)
        is_email_only = bool(user.get("email")) and not user.get("tg_id")
        # is_tg_only: пришёл через бота, email ещё не привязан — показываем
        # карточку «Не рискуйте потерять доступ»
        # Google привязан = есть запасной вход → не «рискуете потерять доступ».
        is_tg_only = (bool(user.get("tg_id")) and not user.get("email")
                      and not user.get("google_id"))

        db_devices = await conn.fetch(f"""
            SELECT d.id, d.short_id, d.device_short, d.name, d.os,
                   d.plan_id, d.plan_changed_at,
                   COALESCE(d.is_paused, FALSE) AS is_paused,
                   COALESCE(d.auto_renew, TRUE) AS auto_renew,
                   p.name AS plan_name, p.price_per_day::float8 AS plan_price,
                   COALESCE(p.is_bypass, FALSE) AS is_bypass,
                   COALESCE(p.billing_period, 'day') AS billing_period,
                   COALESCE(d.is_bonus, FALSE) AS is_bonus,
                   COALESCE(d.user_count, 1) AS user_count,
                   p.price_tiers,
                   d.expires_at,
                   (d.activated_at IS NOT NULL) AS activated,
                   COALESCE(d.delete_on_expiry, FALSE) AS delete_on_expiry,
                   d.created_at AS created_at
            FROM devices d
            LEFT JOIN plans p ON p.id = d.plan_id
            WHERE d.user_id = $1 ORDER BY d.created_at DESC
        """, user_id)
        devices_list = []
        _now_cab = utc_now()
        _default_grid = bypass_settings.tier_prices()   # дефолтная сетка цен (месячные)
        for d in db_devices:
            dd = dict(d)
            dd["created_at"] = iso_utc(d["created_at"])
            # Цена подписки (для списка устройств) — серверно, единый источник с ботом
            # (device_service.device_price_label). price_tiers в JS не шлём.
            dd["price_label"] = device_service.device_price_label(dd, _default_grid)
            dd.pop("price_tiers", None)
            # Остаток ПЕР-ПОДПИСКИ для месячной (дней оплачено до истечения) — общий
            # хелпер с ботом. Считаем ДО pop(expires_at) (datetime не сериализуется в JS).
            _lbl = device_service.monthly_sub_left_label(dd, _now_cab)
            if _lbl:
                dd["sub_left_label"] = _lbl
            dd.pop("expires_at", None)
            if dd.get("plan_changed_at"):
                dd["plan_changed_at"] = dd["plan_changed_at"].isoformat()
            devices_list.append(dd)

        plans_list = await users_store.get_plans_for_user(conn, user_id, active_only=True)
        # sub_trial: состояние кнопки «Получить бонус» — гейт по welcome-тарифу + дни из
        # карточки (не из config). Скрывает битую кнопку, если бонус-тариф не настроен.
        _trial_st = await trial_store.user_trial_state(conn, user_id)
        # Дневная стоимость + остаток подписки — одним проходом по уже загруженным
        # устройствам (без лишних запросов). forecast_rows раскладывает набор, а
        # subscription_card_numbers даёт (eff_daily_cost, days_left): days_left — прогноз
        # отключения ПОСЛЕДНЕЙ платной подписки (месячные доживают предоплату при любом
        # балансе, продлеваются пока хватает денег). Раньше брали баланс-ранвей + prepaid
        # «дальней» месячной — грубее (не симулировал продления и гибель дневных).
        _forecast = bypass.forecast_rows(
            db_devices, default_grid=_default_grid,
            price_per_device=config.PRICE_PER_DEVICE)
        # has_active: есть хоть одно НЕ приостановленное устройство. Нет платных, но есть
        # активное (бесплатное/бонусное) → «без ограничений» (∞), а не «0 дней» красным.
        _has_active = any(not d.get("is_paused") for d in devices_list)
        daily_cost, days_left, days_approx = utils.subscription_card_numbers(
            _forecast, balance, has_active=_has_active)
        # Статус подписки — ТРИ состояния (не два):
        #   'stopped' — subscription_stopped=TRUE (билинг не смог списать
        #               даже за старейшее устройство). Красный «Остановлен».
        #   'warning' — НЕ остановлен, но баланса не хватает на все
        #               устройства (balance < daily_cost) ИЛИ уже есть
        #               приостановленные устройства (partial billing). На
        #               следующем списании часть устройств уйдёт на паузу —
        #               предупреждаем заранее. Жёлтый «Пополните баланс».
        #   'active'  — баланса хватает на все устройства. Зелёный «Активен».
        # subscription_stopped ставит только billing-cron; warning считается
        # на лету по текущему балансу, чтобы юзер видел риск ДО полуночи.
        stopped = bool(user.get("subscription_stopped"))
        # warning только для пауз ОТ НЕХВАТКИ БАЛАНСА (partial billing:
        # is_paused=TRUE, но auto_renew=TRUE — устройство хочет продлеваться, но
        # денег не хватило). Пауза от ВЫКЛЮЧЕННОГО пользователем автопродления
        # (is_paused=TRUE, auto_renew=FALSE) — осознанное действие, не повод для
        # «Пополните баланс» (баг: при огромном балансе бейдж горел из-за этого).
        any_paused = any(
            d.get("is_paused") and d.get("auto_renew") for d in devices_list
        )
        # Phase 5: живое месячное (обход) устройство — оплачено отдельно, работает
        # даже когда подневной биллинг остановил подписку за подневные устройства.
        has_active_monthly = any(
            d.get("billing_period") == "month" and not d.get("is_paused")
            for d in devices_list
        )
        sub_status = _compute_sub_status(
            stopped=stopped, daily_cost=daily_cost,
            days_left=days_left, any_paused=any_paused,
            has_active_monthly=has_active_monthly,
        )
        header_status = _render_status_badge(sub_status)
        # «Активно до: ДД.ММ.ГГГГ» в правом верхнем углу карточки баланса.
        # Показываем дату только в зелёном состоянии; при warning/stopped —
        # соответствующий бейдж вместо даты.
        expires_at = user.get("subscription_expires_at")
        if sub_status == "active" and expires_at:
            # users.subscription_expires_at — timestamptz (см. выше про
            # devices.expires_at): без конверсии «Активно до» съезжает на день.
            expires_label = iso_utc(expires_at)
        else:
            expires_label = ""

        # REGEXP_REPLACE обрезает 4-символьный short_id устройства в конце
        # title'а — на сайте он дублируется описанием (которое ниже мелким
        # текстом уже содержит «ID XXXX …»). В боте title остаётся полным
        # (см. bot/bot.py) — там нет мелкого description, ID нужен.
        # Паттерн ` [A-Z0-9]{4}$` совпадёт с «Добавлено устройство B3DA»,
        # «Устройство удалено (админ) 2FBF» и не тронет «Списание за день»,
        # «Аккаунт восстановлен» и т.п. — там нет висячего 4-символьного ID.
        # LIMIT 100 при первичной загрузке: раньше отдавали ВСЮ историю юзера
        # в inline JS (userHistory = ...), при 400+ транзакциях страница
        # становилась тяжёлой. Дальнейшие батчи догружаются через
        # /api/history?filter=X&offset=Y с infinite scroll в модалке.
        db_history = await conn.fetch("""
            WITH t AS (
                SELECT id, type,
                       REGEXP_REPLACE(title, ' [A-Z0-9]{4}$', '') AS title,
                       description,
                       amount,
                       created_at
                FROM transactions
                WHERE user_id = $1
            )
            SELECT id, type, title, description AS desc, amount,
                   created_at
            FROM t ORDER BY created_at DESC, id DESC
            LIMIT 100
        """, user_id)
        history_list = [dict(h, created_at=iso_utc(h["created_at"])) for h in db_history]
        await _attach_tx_items(conn, history_list)
        # Totals по трём фильтрам — для заголовка «Операции (N)» и для JS,
        # чтобы понять когда прекратить infinite scroll (has_more).
        history_counts_row = await conn.fetchrow("""
            SELECT
                COUNT(*)                                            AS total,
                COUNT(*) FILTER (WHERE type IN ('income','expense')) AS transactions,
                COUNT(*) FILTER (WHERE type = 'income')             AS topups,
                COUNT(*) FILTER (WHERE type = 'action')             AS actions
            FROM transactions WHERE user_id = $1
        """, user_id)
        history_counts = {
            "all":          int(history_counts_row["total"] or 0),
            "transactions": int(history_counts_row["transactions"] or 0),
            "topups":       int(history_counts_row["topups"] or 0),
            "actions":      int(history_counts_row["actions"] or 0),
        }

    max_main = config.MAX_MAIN_BALANCE if config.MAX_MAIN_BALANCE > 0 else 0.0
    max_topup_now = payments.max_topup_for(balance_main) if max_main > 0 else 0.0
    if max_topup_now == float("inf"):
        max_topup_now = 100000.0
    presets = payments.topup_presets(balance_main)
    # REG-023/024: 7-дневное окно после reactivation для смены email/TG.
    # resurrected_via: 'tg' → можно сменить email (TG уже доказан);
    # 'email' → можно сменить tg (email уже доказан). После однократной
    # смены — обнуление resurrected_at в link_email_confirm / unlink_tg
    # (one-shot, кнопки исчезают сразу).
    resurrected_at = user.get("resurrected_at")
    resurrected_via = user.get("resurrected_via")
    in_window = False
    if resurrected_at:
        try:
            delta = utc_now() - resurrected_at
            in_window = delta.total_seconds() < 7 * 24 * 3600
        except Exception:
            in_window = False
    can_change_email = in_window and resurrected_via == "tg"
    can_change_tg = in_window and resurrected_via == "email"
    # PAY_SITE_ONLY_ENABLED гейтится ПЕР-ЮЗЕР: платившим (≥1 успешный платёж)
    # оплату в Mini App НЕ прячем. has_paid — дёшево (индекс idx_payments_user).
    async with app.state.db.acquire() as conn:
        _has_paid = await payments.user_has_paid(conn, user_id)
    _pay_site_only = payments.site_only_for_user(
        config.PAY_SITE_ONLY_ENABLED, _has_paid)
    return HTMLResponse(_render_cabinet(
        token="",   # больше не используется — оставлен для совместимости с _render_cabinet
        user_id=user_id,
        balance=balance, balance_main=balance_main, balance_bonus=balance_bonus,
        days_left=days_left, days_approx=days_approx,
        header_status=header_status, devices_list=devices_list, history_list=history_list,
        history_counts=history_counts,
        plans_list=plans_list, daily_cost=daily_cost,
        ref_url=config.REFERRAL_URL_TEMPLATE.format(
            user_short=user.get("user_short") or str(user_id)
        ),
        price=config.PRICE_PER_DEVICE,
        support_email=config.SUPPORT_EMAIL,
        min_topup=config.MIN_TOPUP_AMOUNT,
        # Выбор метода оплаты в модалке пополнения (пусто → как раньше: метод
        # выбирается на форме провайдера).
        pay_methods_js=json.dumps(
            [{"id": m["id"], "title": m["title"], "emoji": m["emoji"],
              "icon": m.get("icon", "")}
             for m in _pay_methods_for(user_id)],
            ensure_ascii=False),
        # Раскладка кнопок способов — «кирпичом» (3 → 2+1, 4 → 3+1): чистая
        # payments.method_button_rows, чтобы правило жило в одном месте и было
        # покрыто тестом, а не считалось в JS шаблона.
        pay_rows_js=json.dumps(
            payments.method_button_rows(len(_pay_methods_for(user_id)))),
        min_refund=config.MIN_REFUND_AMOUNT,
        refund_enabled_js="true" if config.REFUND_ENABLED else "false",
        max_main=max_main,
        max_topup_now=max_topup_now,
        topup_presets_json=json.dumps(presets),
        gb_packs_json=json.dumps(bypass_settings.gb_packs()),
        gb_price_per_gb=bypass_settings.overage_price_per_gb(),
        refund_commission_percent=config.REFUND_COMMISSION_PERCENT,
        is_email_only=is_email_only,
        is_tg_only=is_tg_only,
        first_topup_bonus=config.REFERRAL_FIRST_TOPUP_BONUS_RUB,
        first_topup_threshold=config.REFERRAL_FIRST_TOPUP_THRESHOLD_RUB,
        # Процент revshare — тот же, что реально начисляется в
        # users_store.apply_topup_referral_rewards (REFERRAL_REVSHARE_PERCENT),
        # чтобы баннер не расходился с фактическим начислением на бонусный баланс.
        ref_percent=config.REFERRAL_REVSHARE_PERCENT,
        # PROMO_MODE=True → CPA-схема (первое устройство), иначе стандарт
        # (первое пополнение + revshare). Оба значения в business_settings.json,
        # hot-reload через Redis — админ меняет без деплоя.
        first_device_bonus=float(getattr(config, "CPA_FIRST_DEVICE_BONUS_RUB", 0) or 0),
        promo_mode=bool(getattr(config, "PROMO_MODE", False)),
        # welcome-бонус для блока «Привяжи Telegram» в ЛК (динамический,
        # та же логика что в bot.welcome_bonus_amount).
        welcome_bonus_amount=float(
            0 if not config.balance_bonus_enabled()
            else config.BONUS_SUBSCRIBE_PROMO if getattr(config, "PROMO_MODE", False)
            else getattr(config, "BONUS_SUBSCRIBE", 0)
        ),
        has_welcome_bonus=bool(user.get("bonus_given")),
        # sub_trial: заметная кнопка «Получить бонус» (новым с go-live, ещё не получавшим,
        # при настроенном welcome-тарифе). days — из карточки тарифа.
        trial_visible=_trial_st["visible"],
        trial_days=int(_trial_st["days"] or config.MODE3_TRIAL_SUB_DAYS),
        is_partner=bool(user.get("is_partner")),
        subscription_stopped=stopped,
        # JS требует true/false с маленькой буквы; Python True/False ломает рендер.
        subscription_stopped_js="true" if stopped else "false",
        sub_status=sub_status,
        expires_label=expires_label,
        has_password=bool(user.get("password_hash")),
        has_email_or_login=bool(user.get("email") or user.get("login")),
        has_email=bool(user.get("email")),
        has_tg=bool(user.get("tg_id")),
        tg_id=user.get("tg_id"),
        email=user.get("email"),
        can_change_email=can_change_email,
        can_change_tg=can_change_tg,
        # PAY_SITE_ONLY_ENABLED: в Mini App (детект по sessionStorage siha_ctx_tg)
        # прячем пополнение — оплата только на сайте в браузере. bot_url — куда
        # увести юзера за ссылкой на ЛК в браузере (там кнопка «Личный кабинет»).
        pay_site_only_js="true" if _pay_site_only else "false",
        bot_url=config.BOT_URL,
        # Привязка Google из ЛК (безопасно: владелец доказан сессией). Модалка
        # показывается, если google ещё НЕ привязан и GSI настроен.
        has_google=bool(user.get("google_id")),
        google_email=user.get("google_email"),
        google_client_id=config.GOOGLE_CLIENT_ID or "",
        # ?linkgoogle=1 (из мини-аппа через браузер) → ЛК сам поднимает One-Tap.
        auto_link_google=auto_link_google,
        impersonating=impersonating,
    ))


@app.get("/cabinet/{token}", response_class=HTMLResponse)
async def open_cabinet_legacy(token: str):
    """Legacy /cabinet/{magic_token} — старые скриншоты, ссылки в email-письмах.
    Sprint 3.B.fix4: больше НЕ рендерит ЛК. Просто валидирует magic_token →
    ставит session-cookie → 302 на /cabinet. URL без токена остаётся в
    адресной строке. Через 30-60 дней удалим этот маршрут совсем."""
    async with app.state.db.acquire() as conn:
        user = await conn.fetchrow(
            f"""UPDATE users
                  SET magic_token_expires_at = NOW() + INTERVAL '{MAGIC_TOKEN_TTL_DAYS} days'
                WHERE magic_token = $1
                  AND (magic_token_expires_at IS NULL OR magic_token_expires_at > NOW())
            RETURNING user_id""",
            token,
        )
        if not user:
            return _render_expired_link_page()
    resp = RedirectResponse(url="/cabinet", status_code=302)
    resp.set_cookie(
        config.SESSION_COOKIE_NAME,
        await auth.create_session_cookie(int(user["user_id"])),
        httponly=True,
        samesite=_session_samesite(),   # см. /auth/from_bot — Telegram-webview iframe
        secure=config.CABINET_BASE_URL.startswith("https"),
        path="/",
        max_age=config.SESSION_TTL_DAYS * 86400,
    )
    return resp


# Остаток подписки с учётом месячных (prepaid до даты) — общий с ботом (core.utils).
effective_days_left = utils.effective_days_left


def _compute_sub_status(*, stopped: bool, daily_cost: float,
                        days_left: int, any_paused: bool,
                        has_active_monthly: bool = False) -> str:
    """Три состояния статуса подписки для бейджей ЛК:
      • 'stopped' — subscription_stopped=TRUE (билинг не смог списать).
      • 'warning' — НЕ остановлен, но баланса впритык (days_left <= 1 при
        наличии устройств) ИЛИ есть приостановленные устройства (partial).
      • 'active'  — баланса хватает с запасом.

    Гард daily_cost>0: у юзера без устройств (daily_cost=0, days_left=0)
    показываем 'active', не 'warning'. Чистая функция — тестируется без БД
    (регрессия: раньше бейдж был бинарным и при balance<daily_cost до
    полуночного cron показывал зелёный «Активен»).

    Phase 5: has_active_monthly — есть активное месячное (обход) устройство.
    subscription_stopped ставит подневный биллинг за ПОДНЕВНЫЕ устройства;
    месячное оплачено отдельно и продолжает работать. Поэтому при stopped, но
    живом месячном, кабинет НЕ красный «Остановлен», а жёлтый «Пополните
    баланс» (подневные устройства на паузе, месячное активно)."""
    if stopped:
        return "warning" if has_active_monthly else "stopped"
    # days_left < 0 = «без ограничений» (ничего не списывается) → НЕ впритык.
    tight = daily_cost > 0 and 0 <= days_left <= 1
    if any_paused or tight:
        return "warning"
    return "active"


def _account_identity(tg_id, email) -> tuple[str, str] | None:
    """Строка «кто вы» в ЛК: (label, value). TG ID приоритетнее почты (если есть
    оба — показываем TG ID); нет ни того ни другого → None (строку не рисуем).
    Чистая — тестируется без БД."""
    if tg_id:
        return ("Telegram ID", str(tg_id))
    if email:
        return ("Почта", str(email))
    return None


def _render_status_badge(sub_status: str) -> str:
    # Шапка компактная (1 кнопка ⋯) — текст влезает и на мобильных.
    # Три состояния: active (зелёный) / warning (жёлтый) / stopped (красный).
    if sub_status == "stopped":
        return ('<div class="bg-gray-800 px-3 py-1 rounded-full text-xs sm:text-sm text-red-400 border border-red-500/30 whitespace-nowrap">'
                '<i class="fa-solid fa-circle-xmark mr-1"></i>Остановлен</div>')
    if sub_status == "warning":
        return ('<div class="bg-gray-800 px-3 py-1 rounded-full text-xs sm:text-sm text-amber-400 border border-amber-500/30 whitespace-nowrap">'
                '<i class="fa-solid fa-triangle-exclamation mr-1"></i>Пополните баланс</div>')
    return ('<div class="bg-gray-800 px-3 py-1 rounded-full text-xs sm:text-sm text-green-400 border border-green-500/30 whitespace-nowrap">'
            '<i class="fa-solid fa-circle-check mr-1"></i>Активен</div>')


def _render_expires_badge(label: str, sub_status: str) -> str:
    """Badge в правом верхнем углу карточки баланса:
      • stopped → красный «Остановлен» (флаг ставится billing-cron'ом)
      • warning → жёлтый «Пополните баланс» (balance < daily_cost или есть
        приостановленные устройства; списание на след. cron частично упадёт)
      • active + есть label → зелёный «Активно до: ДД.ММ.ГГГГ»
      • active + нет label → ничего (нет устройств → дата неизвестна)
    """
    if sub_status == "stopped":
        return (
            '<div class="absolute top-4 right-4 z-10 bg-red-500/15 border border-red-500/30 '
            'text-red-300 text-xs font-semibold px-2.5 py-1 rounded-full whitespace-nowrap">'
            '<i class="fa-solid fa-circle-xmark mr-1"></i>Остановлен'
            '</div>'
        )
    if sub_status == "warning":
        return (
            '<div class="absolute top-4 right-4 z-10 bg-amber-500/15 border border-amber-500/30 '
            'text-amber-300 text-xs font-semibold px-2.5 py-1 rounded-full whitespace-nowrap">'
            '<i class="fa-solid fa-triangle-exclamation mr-1"></i>Пополните баланс'
            '</div>'
        )
    if not label:
        return ""
    return (
        '<div class="absolute top-4 right-4 z-10 bg-green-500/15 border border-green-500/30 '
        'text-green-300 text-xs font-semibold px-2.5 py-1 rounded-full whitespace-nowrap">'
        '<i class="fa-solid fa-circle-check mr-1"></i>Активно до: <time data-expiry datetime="' + label + '"></time>' +
        '</div>'
    )


# Sprint 14: _pluralize_ru / _format_subscription_left перенесены в utils.py
# чтобы и bot.py мог использовать тот же формат «1,5 месяца» в /start.
_format_subscription_left = utils.format_subscription_left


def _balance_color(days_left: int, stopped: bool) -> str:
    """П.2: цвет суммы баланса по остатку дней.
      >10 дней — белый (нет проблемы)
      ≤10     — светло-оранжевый (стоит обратить внимание)
      ≤7      — оранжевый
      ≤3      — красный
      ≤1 / stopped — тёмно-красный (срочно)
    days_left < 0 = «без ограничений» (ничего не списывается) → белый, НЕ красный.
    """
    if days_left < 0 and not stopped:
        return "text-white"
    if stopped or days_left <= 1:
        return "text-red-700"
    if days_left <= 3:
        return "text-red-400"
    if days_left <= 7:
        return "text-orange-500"
    if days_left <= 10:
        return "text-orange-400"
    return "text-white"


def _days_left_color(days_left: int, stopped: bool) -> str:
    """Цвет строки «Остаток подписки» — те же пороги что и для баланса.
    days_left < 0 = «без ограничений» → зелёный, НЕ красный."""
    if days_left < 0 and not stopped:
        return "text-green-400"
    if stopped or days_left <= 1:
        return "text-red-700"
    if days_left <= 3:
        return "text-red-400"
    if days_left <= 7:
        return "text-orange-500"
    if days_left <= 10:
        return "text-orange-400"
    return "text-green-400"


_PARTNER_ADDR_JS = r"""
            // ── Валидация адреса вывода по сети (контрольная сумма + префикс) ──
            // Инжектится как есть (обычные {} — это не f-string) во избежание двойного экранирования.
            function _crc16(bytes){let crc=0;for(let j=0;j<bytes.length;j++){crc^=(bytes[j]<<8);for(let i=0;i<8;i++){crc=(crc&0x8000)?((crc<<1)^0x1021):(crc<<1);crc&=0xffff;}}return crc;}
            function _b64bytes(s){s=s.replace(/-/g,'+').replace(/_/g,'/');const bin=atob(s);const out=new Uint8Array(bin.length);for(let i=0;i<bin.length;i++)out[i]=bin.charCodeAt(i);return out;}
            function _tonValid(a){
                if(/^(-1|0):[0-9a-fA-F]{64}$/.test(a))return true;
                if(!/^[A-Za-z0-9_\-+/]{48}$/.test(a))return false;
                let b; try{b=_b64bytes(a);}catch(e){return false;}
                if(b.length!==36)return false;
                return _crc16(b.slice(0,34))===((b[34]<<8)|b[35]);
            }
            const _B58='123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz';
            function _b58decode(s){let bytes=[0];for(const c of s){const val=_B58.indexOf(c);if(val<0)return null;let carry=val;for(let j=0;j<bytes.length;j++){carry+=bytes[j]*58;bytes[j]=carry&0xff;carry>>=8;}while(carry){bytes.push(carry&0xff);carry>>=8;}}for(const c of s){if(c==='1')bytes.push(0);else break;}return new Uint8Array(bytes.reverse());}
            async function _tronValid(a){
                if(!/^T[1-9A-HJ-NP-Za-km-z]{33}$/.test(a))return false;
                const dec=_b58decode(a);
                if(!dec||dec.length!==25||dec[0]!==0x41)return false;
                const h1=new Uint8Array(await crypto.subtle.digest('SHA-256',dec.slice(0,21)));
                const h2=new Uint8Array(await crypto.subtle.digest('SHA-256',h1));
                for(let i=0;i<4;i++)if(h2[i]!==dec[21+i])return false;
                return true;
            }
            function _evmValid(a){return /^0x[0-9a-fA-F]{40}$/.test(a);}
            async function _addrOk(addr, net){
                addr=(addr||'').trim();
                try{
                    if(net==='TON')return _tonValid(addr);
                    if(net==='TRC20')return await _tronValid(addr);
                    if(net==='ERC20'||net==='BEP20')return _evmValid(addr);
                }catch(e){return true;}
                return true;
            }
            function partnerConfirm(text, onYes){
                document.getElementById('pcf-text').textContent=text;
                const chk=document.getElementById('pcf-check'); chk.checked=false;
                const yes=document.getElementById('pcf-yes');
                yes.disabled=true; yes.classList.add('opacity-50');
                chk.onchange=function(){yes.disabled=!chk.checked; yes.classList.toggle('opacity-50', !chk.checked);};
                yes.onclick=function(){closeModalById('partner-confirm-modal'); onYes();};
                openModal('partner-confirm-modal');
            }
            async function submitPartnerWithdraw(){
                const amount=parseFloat(document.getElementById('p-amount').value)||0;
                const network=document.getElementById('p-network').value;
                const address=(document.getElementById('p-address').value||'').trim();
                const memo=(document.getElementById('p-memo').value||'').trim();
                const msg=document.getElementById('p-msg');
                if(amount<=0){msg.textContent='Введите сумму.'; return;}
                if(!address){msg.textContent='Введите адрес кошелька.'; return;}
                const body={token:CABINET_TOKEN, amount:amount, network:network, address:address, memo:memo};
                msg.textContent='Проверка адреса…';
                const ok=await _addrOk(address, network);
                msg.textContent='';
                if(!ok){
                    partnerConfirm('Адрес не прошёл проверку для сети '+network+'. Вы уверены, что адрес введён верно и сеть выбрана верная? При ошибке средства могут быть потеряны.', function(){_doPartnerWithdraw(body);});
                    return;
                }
                if(network==='TON' && !memo){
                    partnerConfirm('Вы не указали Memo. Если вы выводите средства на биржу или Кошелек где Memo объязателен, средства будут утеряны. Вы уверены, что выводите на личный кошелек и Memo не требуется?', function(){_doPartnerWithdraw(body);});
                    return;
                }
                if(network==='ERC20'||network==='BEP20'){
                    partnerConfirm('Сети ERC-20 (Ethereum) и BEP-20 (BSC) имеют одинаковый формат адреса — по адресу их не различить. Убедитесь, что выбрана правильная сеть: при ошибке средства могут быть потеряны. Продолжить с сетью '+network+'?', function(){_doPartnerWithdraw(body);});
                    return;
                }
                _doPartnerWithdraw(body);
            }
            async function _doPartnerWithdraw(body){
                const msg=document.getElementById('p-msg'); msg.textContent='…';
                try{
                    const r=await fetch('/api/partner/withdraw', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
                    const j=await r.json();
                    if(j.status==='ok'){
                        // Без alert-модалки: очищаем форму, обновляем сводку и открываем
                        // «Выводы» — заявка видна как «в обработке» (это НЕ «выведено»,
                        // пока админ не выплатит), затем показываем короткий инлайн-статус.
                        document.getElementById('p-amount').value='';
                        document.getElementById('p-address').value='';
                        document.getElementById('p-memo').value='';
                        PARTNER_TAB='wd';
                        await openPartnerModal();
                        const m=document.getElementById('p-msg');
                        if(m){m.textContent=j.msg||'Заявка создана — в обработке.';}
                    }
                    else{msg.textContent=j.msg||'Ошибка';}
                }catch(e){msg.textContent='Ошибка сети';}
            }
"""


def _render_cabinet(*, token, user_id, balance, balance_main, balance_bonus,
                    days_left, header_status,
                    devices_list, history_list, history_counts, plans_list, daily_cost,
                    ref_url, price, support_email,
                    min_topup, min_refund, max_main, max_topup_now,
                    topup_presets_json,
                    gb_packs_json="[1, 5, 10]", gb_price_per_gb=4.0,
                    refund_commission_percent=5.0,
                    is_email_only, is_tg_only=False,
                    first_topup_bonus=50.0, first_topup_threshold=50.0,
                    ref_percent=3.0,
                    first_device_bonus=0.0, promo_mode=False,
                    welcome_bonus_amount=0.0, has_welcome_bonus=False,
                    trial_visible=False, trial_days=1, is_partner=False,
                    subscription_stopped=False,
                    subscription_stopped_js="false",
                    sub_status="active",
                    refund_enabled_js="false",
                    expires_label="",
                    has_password=False,
                    has_email_or_login=False,
                    has_email=False,
                    has_tg=False,
                    tg_id=None,
                    email=None,
                    can_change_email=False,
                    can_change_tg=False,
                    pay_site_only_js="false",
                    pay_methods_js="[]",
                    pay_rows_js="[]",
                    bot_url="",
                    has_google=False,
                    google_email=None,
                    google_client_id="",
                    auto_link_google=False,
                    impersonating=False,
                    days_approx=False) -> str:
    # Sprint 3.B.fix6: блок под рефералами.
    #   is_email_only → есть email, нет TG → реклама ТГ-канала
    #     (привязка не критична, кнопка «Привязать Telegram» переехала
    #     в меню ⋯ — захочет, привяжет).
    #   is_tg_only    → есть TG, нет email → жёсткое «Не рискуйте
    #     потерять доступ» (потеря TG-аккаунта реалистичнее чем email).
    # sub_trial: заметный баннер «Получить пробный доступ» над устройствами
    # (виден только новым с go-live, кто ещё не получал — trial_visible).
    trial_banner = ""
    if trial_visible:
        trial_banner = f"""
            <div class="bg-gradient-to-br from-green-600/20 to-emerald-600/15 border border-green-500/40 rounded-3xl p-5 mb-6 shadow-lg text-center">
                <p class="text-3xl mb-1">🎁</p>
                <p class="font-bold text-white text-lg leading-tight">Бонусная подписка — {trial_days} дн. бесплатно</p>
                <p class="text-xs text-gray-300 mt-1 mb-4">Подключитесь прямо сейчас: без оплаты, за пару кликов. Разово, для новых аккаунтов.</p>
                <button onclick="openTrialModal()" class="w-full bg-green-600 hover:bg-green-500 text-white font-bold py-3.5 px-4 rounded-xl transition">
                    🎁 Получить бонус
                </button>
            </div>"""

    # Партнёрская программа (только для is_partner): вход во вкладку сейфа/вывода.
    partner_card = ""
    if is_partner:
        partner_card = """
            <div class="bg-gradient-to-br from-amber-600/15 to-yellow-600/10 border border-amber-500/30 rounded-3xl p-5 mb-6 shadow-lg">
                <div class="flex items-center justify-between gap-3">
                    <div>
                        <p class="font-bold text-white text-lg leading-tight"><i class="fa-solid fa-handshake text-amber-400 mr-1"></i> Партнёрам</p>
                        <p class="text-xs text-gray-300 mt-0.5">10% с пополнений рефералов · вывод в USDT</p>
                    </div>
                    <button onclick="openPartnerModal()" class="text-sm bg-amber-500/20 text-amber-300 hover:bg-amber-500/30 px-4 py-2 rounded-xl transition font-semibold whitespace-nowrap">Открыть</button>
                </div>
            </div>"""

    link_block = ""
    if is_email_only:
        link_block = f"""
            <div class="bg-gradient-to-br from-blue-600/15 to-cyan-600/15 border border-blue-500/30 rounded-2xl p-4 mt-6 shadow-lg">
                <p class="font-bold text-white"><i class="fa-brands fa-telegram text-blue-400 mr-1"></i> Новости и обновления</p>
                <p class="text-xs text-gray-300 mt-1 mb-3">Подпишитесь на наш Telegram-канал — узнавайте про новые серверы и акции первыми.</p>
                <a href="{config.CHANNEL_URL}" target="_blank" class="inline-block bg-blue-600 hover:bg-blue-500 text-white text-sm font-semibold px-4 py-2 rounded-xl transition">
                    <i class="fa-brands fa-telegram mr-1"></i> Открыть канал
                </a>
            </div>
        """
    elif is_tg_only:
        # REG-019: открывает модалку link_email вместо редиректа на «/»
        # (там залогиненного юзера всё равно редиректнет обратно на /cabinet —
        # кнопка визуально «не реагировала на нажатие»).
        link_block = """
            <div class="bg-gray-800 rounded-2xl p-4 mt-6 shadow-lg border border-gray-700">
                <p class="font-bold text-white">Не рискуйте потерять доступ</p>
                <p class="text-xs text-gray-400 mt-1 mb-3">Сохраните возможность входа при недоступности Telegram</p>
                <button type="button" onclick="openLinkEmailModal()" class="inline-block bg-blue-600 hover:bg-blue-500 text-white text-sm font-semibold px-4 py-2 rounded-xl transition">
                    <i class="fa-regular fa-envelope mr-1"></i> Привязать Email
                </button>
            </div>
        """
    tg_link_block = link_block

    # ── Bonus-block: «🎁 Привяжи Telegram — получи X₽» ──
    # Показываем ТОЛЬКО email-only юзерам, которые ещё не получили TG welcome
    # bonus. Логика:
    #   • есть TG → нечего привязывать → скрываем
    #   • bonus_given=True → бонус уже получен → скрываем
    #   • email-only + bonus_given=False → показываем крупный CTA перед
    #     «Новости и обновления». Кнопка идёт на ту же модалку что и
    #     «Привязать Telegram» в ⋯-меню (openLinkTgModal).
    # Сумма динамическая: welcome_bonus_amount из PROMO_MODE-логики
    # (business_settings.json, hot-reload).
    tg_bonus_block = ""
    if is_email_only and not has_welcome_bonus and welcome_bonus_amount > 0:
        tg_bonus_block = f"""
            <div class="bg-gradient-to-br from-emerald-600/25 to-teal-600/25 border border-emerald-500/40 rounded-2xl p-5 mt-6 text-center shadow-lg">
                <div class="text-3xl mb-2">🎁</div>
                <p class="font-bold text-white text-lg leading-tight">Привяжи Telegram — получи {welcome_bonus_amount:.0f}₽</p>
                <p class="text-xs text-gray-200 mt-1 mb-4">Подпишись на наш канал и получи <b>{welcome_bonus_amount:.0f} бонусных рублей</b> на баланс. Одноразово, для одного аккаунта.</p>
                <button type="button" onclick="openLinkTgModal()" class="inline-block bg-emerald-500 hover:bg-emerald-400 text-white text-base font-semibold px-5 py-2.5 rounded-xl transition">
                    <i class="fa-brands fa-telegram mr-1"></i> Привязать Telegram
                </button>
            </div>
        """

    # ── Реф-промо: динамический текст под PROMO_MODE ──
    # promo_mode=True (маркетинг): бонус за первое устройство друга (CPA).
    # promo_mode=False (стандарт): бонус за первое пополнение друга + revshare.
    # Если в PROMO_MODE first_device_bonus=0 — показываем стандарт как
    # fallback (чтобы блок не пустовал при неполной настройке).
    if promo_mode and first_device_bonus > 0:
        ref_promo_headline = (
            f"и получи <b>{first_device_bonus:.0f}₽</b> на баланс"
        )
        ref_promo_body = (
            f"Когда друг зарегистрируется и добавит первую подписку — "
            f"мы зачислим вам <b>{first_device_bonus:.0f}₽ бонусом</b>."
        )
    else:
        # Revshare-модель: пригласивший получает ref_percent% (REFERRAL_REVSHARE_PERCENT,
        # из конфига) на БОНУСНЫЙ баланс с каждого пополнения реферала — навсегда.
        # Единоразового бонуса за первое пополнение здесь нет.
        ref_promo_headline = (
            f"и получай <b>{ref_percent:.0f}%</b> с его пополнений"
        )
        ref_promo_body = (
            f"Как только друг пополняет баланс — мы начисляем тебе "
            f"<b>{ref_percent:.0f}%</b> от каждого его пополнения на "
            f"<b>бонусный баланс</b>. И так — навсегда."
        )

    # Пункт «Привязать Telegram» в dropdown-меню (⋯). Только для
    # email-only юзеров — у tg_only TG уже привязан, опция не нужна.
    menu_tg_link = ""
    if is_email_only:
        # Кнопка открывает модалку с тремя вариантами: приложение, браузер
        # и копирование команды /attach <TOKEN> для случая нескольких TG
        # на одном устройстве (Telegram Web всегда открывается под одной
        # сессией — командой можно привязать ЛК к любому аккаунту).
        menu_tg_link = (
            '<button type="button" onclick="openLinkTgModal()" '
            'class="w-full text-left flex items-center gap-3 px-4 py-3 hover:bg-gray-700 text-gray-200">'
            '<i class="fa-brands fa-telegram text-blue-400 w-4 text-center"></i><span>Привязать Telegram</span>'
            '</button>'
        )
    # REG-013/019: пункт «Пароль» в dropdown — только если есть email/login
    # (иначе паролем нечем логиниться). Лейбл и поведение меняются по has_password:
    # «Установить» для NULL-hash, «Сменить» если пароль уже есть. JS читает
    # data-has-password чтобы скрыть поле «Текущий пароль» при первой установке.
    menu_password_link = ""
    if has_email_or_login:
        password_menu_label = "Сменить пароль" if has_password else "Установить пароль"
        has_password_attr = "true" if has_password else "false"
        menu_password_link = (
            f'<button type="button" onclick="openPasswordModal()" '
            f'data-has-password="{has_password_attr}" '
            f'class="w-full text-left flex items-center gap-3 px-4 py-3 hover:bg-gray-700 text-gray-200">'
            f'<i class="fa-solid fa-key text-yellow-400 w-4 text-center"></i><span>{password_menu_label}</span>'
            f'</button>'
        )

    # REG-023/024: «Сменить email» — только если воскрешён через TG (canал
    # доступа доказан, можно менять email). «Сменить Telegram» — только
    # если воскрешён через email. После однократной смены resurrected_at
    # обнуляется (one-shot — link_email_confirm / unlink_tg).
    menu_change_email_link = ""
    menu_change_tg_link = ""
    if can_change_email and has_email:
        menu_change_email_link = (
            '<button type="button" onclick="openLinkEmailModal()" '
            'class="w-full text-left flex items-center gap-3 px-4 py-3 hover:bg-gray-700 text-gray-200">'
            '<i class="fa-regular fa-envelope text-blue-400 w-4 text-center"></i><span>Сменить email</span>'
            '</button>'
        )
    if can_change_tg and has_tg:
        menu_change_tg_link = (
            '<button type="button" onclick="changeTelegram()" '
            'class="w-full text-left flex items-center gap-3 px-4 py-3 hover:bg-gray-700 text-gray-200">'
            '<i class="fa-brands fa-telegram text-blue-400 w-4 text-center"></i><span>Сменить Telegram</span>'
            '</button>'
        )

    # Идентификатор аккаунта в шапке ⋯-меню: TG ID (приоритет) или привязанная
    # почта. Read-only, user-select:all — удобно скопировать для поддержки.
    account_id_row = ""
    _ident = _account_identity(tg_id, email or google_email)
    if _ident:
        import html as _html
        _ilabel, _ivalue = _ident
        account_id_row = (
            '<div class="px-4 py-2.5 border-b border-gray-700">'
            f'<div class="text-[10px] text-gray-500 uppercase tracking-wide">{_html.escape(_ilabel)}</div>'
            f'<div class="text-gray-200 text-sm font-mono" '
            f'style="user-select:all;word-break:break-all">{_html.escape(_ivalue)}</div>'
            '</div>'
        )
    # Почта — ЕДИНАЯ (email ИЛИ google_email): для юзера нет разницы «почта» vs
    # «гугл-почта» (разделение чисто бэкендовое — матчинг входа). Показываем ВТОРОЙ
    # строкой только когда первой идёт TG ID (иначе почту уже показал account_id_row).
    account_google_row = ""
    _eff_email = (email or google_email or "")
    if _eff_email and tg_id:
        import html as _html
        account_google_row = (
            '<div class="px-4 py-2.5 border-b border-gray-700">'
            '<div class="text-[10px] text-gray-500 uppercase tracking-wide">Почта</div>'
            '<div class="text-gray-200 text-sm font-mono" style="user-select:all;word-break:break-all">'
            f'{_html.escape(str(_eff_email))}</div>'
            '</div>'
        )

    plans_json = json.dumps([
        {
            "id": p["id"],
            "name": p["name"],
            "price": float(p["price_per_day"]),
            "description": p["description"] or "",
            # Phase 5: месячный (обход) тариф — цена из сетки по числу пользователей,
            # клиент показывает «от N ₽/мес» и даёт выбрать кол-во пользователей.
            "billing_period": p.get("billing_period") or "day",
            "is_bypass": bool(p.get("is_bypass")),
            "price_tiers": p.get("price_tiers") or {},
            "data_quota_gb": p.get("data_quota_gb"),
            "quota_tiers": p.get("quota_tiers") or {},
        }
        for p in plans_list
    ], ensure_ascii=False)
    devices_meta_json = json.dumps([
        {
            "id": d["id"],
            "plan_id": d.get("plan_id"),
            "plan_name": d.get("plan_name") or "",
            "plan_price": float(d["plan_price"]) if d.get("plan_price") is not None else None,
            "plan_changed_at": d.get("plan_changed_at"),  # уже ISO-строка
            "auto_renew": bool(d.get("auto_renew", True)),
            "is_paused": bool(d.get("is_paused", False)),
            "billing_period": d.get("billing_period") or "day",
            "user_count": int(d.get("user_count") or 1),
            # Единое правило видимости «Возобновить» (то же в боте) — тест=бой.
            "show_resume": device_service.show_resume_button(
                bool(d.get("is_paused", False)), bool(d.get("auto_renew", True)),
                d.get("billing_period") or "day"),
        }
        for d in devices_list
    ], ensure_ascii=False)
    # Экран выбора приложения: раскладка по ОС (набор + бейджи) из core/apps.json.
    # store-URL берётся per-request из /api/applink (авторитетно), в layout не кладём.
    app_os_layout_json = json.dumps({
        **{
            os_name: [
                {"app_id": a["app_id"], "title": a["title"], "badge": a["badge"]}
                for a in app_registry.os_layout(os_name)
            ]
            for os_name in ("iOS", "Android", "Windows")
        },
        # 'any' — OS-агностичный пикер (новые устройства без выбора ОС): все приложения.
        "any": [
            {"app_id": a["app_id"], "title": a["title"], "badge": a["badge"]}
            for a in app_registry.all_apps_layout()
        ],
    }, ensure_ascii=False)
    app_picker_enabled_js = "true" if config.APP_PICKER_ENABLED else "false"
    # Выбор ОС при добавлении устройства (рудимент — fp теперь по UA запроса). False →
    # минуем шаг платформы (os='any', пикер покажет все приложения).
    os_picker_enabled_js = "true" if config.DEVICE_OS_PICKER_ENABLED else "false"
    # Веб-livechat (Ф2): в ЛК юзер всегда залогинен → чат сразу, без капчи/формы.
    support_widget_html = support_widget.render(
        enabled=config.SUPPORT_WEB_ENABLED, logged_in=True,
        nudge_text=config.SUPPORT_WEB_NUDGE_TEXT,
        upload_enabled=config.SUPPORT_WEB_UPLOAD_ENABLED,
        max_image_mb=config.SUPPORT_UPLOAD_MAX_IMAGE_MB,
        max_file_mb=config.SUPPORT_UPLOAD_MAX_FILE_MB,
        max_video_mb=config.SUPPORT_UPLOAD_MAX_VIDEO_MB)
    # Модалка «Подключить Google» (безопасная привязка ИЗ авторизованного ЛК —
    # владелец доказан сессией, а не ссылкой). Показываем, если google ещё не
    # привязан и GSI настроен; раз в сессию (sessionStorage siha_gl_dismiss).
    # ── Привязка аккаунта: приглашение привязать ПОЧТУ (запасной вход) +
    # привязка Google ──
    # Приглашение (bottom-sheet) показываем залогиненному юзеру БЕЗ почты —
    # переиспользуем штатный механизм привязки почты (openLinkEmailModal).
    # Если почта уже привязана — НЕ приглашаем и Google не навязываем (пункт
    # «Привязать Google» остаётся в меню как ЯВНОЕ действие).
    import html as _htmlmod
    # GSI (вход через Google) — ТОЛЬКО когда Google ещё НЕ привязан. Отдельного
    # пункта меню «Привязать Google» НЕТ: Google живёт ВНУТРИ формы «Привязать
    # почту» как «или привязать гугл аккаунт» (одна точка привязки, быстро).
    _gsi_available = bool(google_client_id) and not has_google
    # Пункт меню «Привязать почту» (для юзера БЕЗ почты) — единая точка привязки;
    # форма внутри несёт Google-кнопку. Отдельного «Привязать Google» нет.
    menu_link_email = ""
    if not has_email:
        menu_link_email = (
            '<button type="button" onclick="openLinkEmailModal()" '
            'class="w-full text-left flex items-center gap-3 px-4 py-3 hover:bg-gray-700 text-gray-200">'
            '<i class="fa-regular fa-envelope text-blue-400 w-4 text-center"></i>'
            '<span>Привязать почту</span>'
            '</button>'
        )
    gsi_setup_block = ""
    google_in_form_block = ""      # «— или —» + Google-кнопка внутри формы почты
    link_google_modal_block = ""
    if _gsi_available:
        _gcid = _htmlmod.escape(google_client_id, quote=True)
        # One-Tap авто-подъём — ТОЛЬКО когда в ЛК зашли из мини-аппа через браузер
        # (?linkgoogle=1 → auto_link_google) И GSI доступен. Обычные визиты ЛК
        # One-Tap НЕ дёргают (data-auto_prompt=false). Если One-Tap не поднялся
        # (FedCM/кулдаун/тихий промах) — через 4с показываем кнопку в модалке.
        _auto_onetap_js = ""
        if auto_link_google:
            _auto_onetap_js = """
            document.addEventListener('DOMContentLoaded', function() {
                if (_gIsMiniApp()) return;              // внутри мини-аппа Google не работает
                var tries = 0, shown = false;
                function fallbackBtn() {
                    if (_gDone || shown) return; shown = true;
                    try { openModal('link-google-modal'); } catch(e) {}
                }
                (function waitGsi() {
                    if (window.google && google.accounts && google.accounts.id) {
                        try {
                            google.accounts.id.prompt(function(n) {
                                try {
                                    if (n && ((n.isNotDisplayed && n.isNotDisplayed()) ||
                                              (n.isSkippedMoment && n.isSkippedMoment()))) fallbackBtn();
                                } catch(e) {}
                            });
                        } catch(e) { fallbackBtn(); return; }
                        setTimeout(fallbackBtn, 4000);   // FedCM/тихий промах → кнопка-подстраховка
                        return;
                    }
                    if (tries++ < 40) { setTimeout(waitGsi, 150); } else { fallbackBtn(); }
                })();
            });"""
        gsi_setup_block = f"""
        <script src="https://accounts.google.com/gsi/client" async defer></script>
        <div id="g_id_onload" data-client_id="{_gcid}" data-callback="onGoogleLink" data-auto_prompt="false" data-use_fedcm_for_prompt="true"></div>
        <div id="g-toast" class="hidden fixed left-1/2 -translate-x-1/2 top-[5vh] z-[80] max-w-[90vw] px-4 py-3 rounded-xl shadow-2xl text-sm font-semibold text-white"></div>
        <script>
            // Google OAuth/GSI БЛОКИРУЕТ встроенные webview (Telegram Mini App) —
            // политика Google (disallowed_useragent → белый экран/зависание).
            // Поэтому внутри мини-аппа «Привязать Google» уводит в СИСТЕМНЫЙ
            // браузер (разовая entry-ссылка), а One-Tap/привязка идут уже там.
            var _gDone = false;    // привязка началась → не показывать кнопку-фолбэк One-Tap
            // Своя тост-плашка вместо браузерного alert() (договорённость: без
            // стандартных модалок). ok=true → зелёная, иначе красная; авто-скрытие.
            function gToast(msg, ok) {{
                var t = document.getElementById('g-toast'); if (!t) return;
                // На КОРЕНЬ body — чтобы fixed/top считался от ЭКРАНА (viewport), а не
                // от трансформированного предка. Отступ сверху 5vh = 1/20 высоты экрана.
                if (t.parentElement !== document.body) document.body.appendChild(t);
                t.textContent = msg;
                t.className = 'fixed left-1/2 -translate-x-1/2 top-[5vh] z-[80] max-w-[90vw] '
                    + 'px-4 py-3 rounded-xl shadow-2xl text-sm font-semibold text-white '
                    + (ok ? 'bg-emerald-600' : 'bg-red-600');
                try {{ clearTimeout(window._gToastT); }} catch(e) {{}}
                window._gToastT = setTimeout(function() {{ t.classList.add('hidden'); }}, ok ? 2600 : 4200);
            }}
            function _gIsMiniApp() {{
                try {{ return sessionStorage.getItem('siha_ctx_tg') === '1'; }} catch(e) {{ return false; }}
            }}
            // В мини-аппе подгружаем Telegram WebApp SDK — нужен его openLink, чтобы
            // открыть именно СИСТЕМНЫЙ браузер (а не навигацию внутри webview).
            try {{
                if (_gIsMiniApp() && !(window.Telegram && window.Telegram.WebApp)) {{
                    var _tgs = document.createElement('script');
                    _tgs.src = 'https://telegram.org/js/telegram-web-app.js';
                    document.head.appendChild(_tgs);
                }}
            }} catch(e) {{}}
            async function _openGoogleInBrowser() {{
                try {{
                    const r = await fetch('/api/auth/browser_entry?then=linkgoogle');
                    const j = await r.json();
                    const url = (j && j.url) || '';
                    if (!url) {{ gToast('Не удалось открыть браузер — попробуйте позже', false); return; }}
                    // Мобильный мини-апп (native webview): openLink → системный браузер.
                    if (window.Telegram && Telegram.WebApp && Telegram.WebApp.openLink) {{
                        Telegram.WebApp.openLink(url); return;
                    }}
                    // Десктопный Telegram Web (iframe): просим родителя открыть внешне.
                    try {{
                        if (window.self !== window.top) {{
                            let origin = 'https://web.telegram.org';
                            try {{ if (document.referrer) origin = new URL(document.referrer).origin; }} catch(e) {{}}
                            window.parent.postMessage(JSON.stringify({{eventType:'web_app_open_link',
                                eventData:{{url:url, try_instant_view:false}}}}), origin);
                            return;
                        }}
                    }} catch(e) {{}}
                    window.open(url, '_blank');
                }} catch(e) {{ gToast('Ошибка сети — попробуйте позже', false); }}
            }}
            document.addEventListener('DOMContentLoaded', function() {{
                if (!_gIsMiniApp()) return;
                // В мини-аппе настоящая GSI-кнопка формы в webview не сработает —
                // прячем её, но САМ блок «Привязать аккаунт Google» ОСТАВЛЯЕМ:
                // показываем кнопку-уводилку в браузер (как пункт меню). Так Google
                // есть и в форме «Привязать почту», и в меню ⋯.
                var g = document.getElementById('gsi-signin-form');
                if (g) g.classList.add('hidden');
                var b = document.getElementById('gsi-browser-form');
                if (b) b.classList.remove('hidden');
            }});
            async function onGoogleLink(resp) {{
                _gDone = true;    // One-Tap выбрал аккаунт → фолбэк-кнопку не поднимаем
                try {{
                    const r = await fetch('/api/auth/link_google', {{
                        method: 'POST', headers: {{'Content-Type':'application/json'}},
                        body: JSON.stringify({{credential: (resp && resp.credential) || ''}}),
                    }});
                    const j = await r.json();
                    if (j.status === 'ok') {{
                        try {{ closeModals(); }} catch(e) {{}}
                        gToast('Google-аккаунт привязан ✅', true);
                        setTimeout(() => window.location.reload(), 1100);
                    }} else {{ _gDone = false; gToast(j.msg || 'Не удалось привязать Google', false); }}
                }} catch (e) {{ _gDone = false; gToast('Ошибка сети — попробуйте позже', false); }}
            }}
            {_auto_onetap_js}
        </script>"""
        # Блок в форме привязки почты — только когда почты НЕТ (её и предлагаем);
        # при «Сменить email» (почта есть) Google не показываем.
        if not has_email:
            google_in_form_block = """
                    <div id="google-in-form">
                    <div class="flex items-center gap-3 my-4">
                        <div class="flex-1 h-px bg-gray-700"></div>
                        <span class="text-xs text-gray-500">или</span>
                        <div class="flex-1 h-px bg-gray-700"></div>
                    </div>
                    <div id="gsi-signin-form" class="g_id_signin flex justify-center" data-type="standard" data-theme="filled_black" data-text="continue_with" data-shape="pill" data-logo_alignment="left" data-width="300"></div>
                    <button type="button" id="gsi-browser-form" onclick="_openGoogleInBrowser()" class="hidden w-full flex items-center justify-center gap-2 bg-white text-gray-800 font-semibold py-3 rounded-full hover:bg-gray-100 transition">
                        <i class="fa-brands fa-google text-[#4285F4]"></i> Привязать аккаунт Google
                    </button>
                    </div>"""
        link_google_modal_block = """
        <div id="link-google-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl">
                <div class="flex justify-between items-center mb-3">
                    <h3 class="text-xl font-bold"><i class="fa-brands fa-google mr-2 text-green-400"></i>Привязать Google</h3>
                    <button onclick="closeModals()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <p class="text-sm text-gray-300 mb-4">Быстрый вход и запасной способ, если потеряете доступ к Telegram.</p>
                <div class="g_id_signin flex justify-center" data-type="standard" data-theme="filled_black" data-text="continue_with" data-shape="pill" data-logo_alignment="left" data-width="300"></div>
            </div>
        </div>"""
    # Приглашение привязать почту (bottom-sheet) — только без почты И без Google
    # (Google = запасной вход, второй способ не навязываем). «Больше не показывать»
    # хранится ТОЛЬКО на фронте (localStorage, 30 дней); «Позже» — на сессию.
    invite_link_block = ""
    if not has_email and not has_google:
        invite_link_block = """
        <div id="link-account-invite" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl">
                <div class="flex justify-between items-center mb-3">
                    <h3 class="text-xl font-bold"><i class="fa-regular fa-envelope text-blue-400 mr-2"></i>Запасной вход</h3>
                    <button onclick="inviteLater()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <p class="text-sm text-gray-300 mb-4">Привяжите почту — сможете войти в кабинет, если потеряете доступ к Telegram. Это займёт минуту.</p>
                <button onclick="inviteLinkEmail()" class="w-full bg-blue-600 hover:bg-blue-500 text-white font-bold py-3 rounded-xl transition mb-2"><i class="fa-regular fa-envelope mr-1"></i> Привязать почту</button>
                <button onclick="inviteLater()" class="w-full text-sm text-gray-300 hover:text-white py-2">Позже</button>
                <button onclick="inviteNever()" class="w-full text-sm text-gray-500 hover:text-gray-300 py-2">Больше не показывать</button>
            </div>
        </div>
        <script>
            var _INVITE_KEY = 'siha_link_invite_dismiss';
            function inviteLinkEmail() { try { closeModals(); } catch(e) {} try { openLinkEmailModal(); } catch(e) {} }
            function inviteLater() { try { sessionStorage.setItem('siha_invite_later','1'); } catch(e) {} try { closeModals(); } catch(e) {} }
            function inviteNever() {
                try { localStorage.setItem(_INVITE_KEY, String(Date.now() + 30*24*3600*1000)); } catch(e) {}
                try { closeModals(); } catch(e) {}
            }
            document.addEventListener('DOMContentLoaded', function() {
                var skip = false;
                try { if (sessionStorage.getItem('siha_invite_later') === '1') skip = true; } catch(e) {}
                try { var until = parseInt(localStorage.getItem(_INVITE_KEY) || '0', 10); if (until && Date.now() < until) skip = true; } catch(e) {}
                if (!skip) setTimeout(function() { try { openModal('link-account-invite'); } catch(e) {} }, 1400);
            });
        </script>"""
    # Вставляется в конце body (заменяет прежний google_link_block).
    google_link_block = gsi_setup_block + invite_link_block + link_google_modal_block
    # Баннер имперсонизации (вошли из админки) — fixed сверху, «Выйти из режима»
    # зовёт штатный cabinetLogout (снимает сессию + маркер siha_imp).
    imp_banner = ""
    if impersonating:
        imp_banner = (
            '<div id="imp-banner" style="position:fixed;top:0;left:0;right:0;z-index:95;'
            'background:#b45309;color:#fff;font-size:12.5px;font-weight:600;padding:8px 12px;'
            'display:flex;align-items:center;justify-content:center;gap:12px;text-align:center;'
            'box-shadow:0 1px 10px rgba(0,0,0,.45)">'
            '<span>⚠️ Режим администратора — вы в ЛК пользователя (действия от его имени)</span>'
            '<button onclick="cabinetLogout()" style="background:rgba(0,0,0,.28);border:0;color:#fff;'
            'border-radius:8px;padding:4px 10px;font-weight:700;cursor:pointer;white-space:nowrap">'
            'Выйти из режима</button></div>'
            '<script>document.addEventListener("DOMContentLoaded",function(){'
            'try{document.body.style.paddingTop="42px";}catch(e){}});</script>'
        )
    return f"""
    <!DOCTYPE html>
    <html lang="ru">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>SihaVPN | Личный Кабинет</title>
        {_FAVICON_LINKS}
        {_LOGO_STYLE}
        <script src="https://cdn.tailwindcss.com"></script>
        <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css" rel="stylesheet">
        <script src="https://cdn.jsdelivr.net/npm/qrcodejs@1.0.0/qrcode.min.js"></script>
        <style>::-webkit-scrollbar {{ width: 0px; background: transparent; }} .modal-active {{ display: flex !important; }}
        /* Видимый скроллбар в прокручиваемых модалках (описание тарифа / список тарифов) */
        #plan-desc-body::-webkit-scrollbar, #change-plan-cards::-webkit-scrollbar,
        #new-device-plan-cards::-webkit-scrollbar {{ width: 8px; background: transparent; }}
        #plan-desc-body::-webkit-scrollbar-thumb, #change-plan-cards::-webkit-scrollbar-thumb,
        #new-device-plan-cards::-webkit-scrollbar-thumb {{ background: #4b5563; border-radius: 4px; }}
        #plan-desc-body, #change-plan-cards, #new-device-plan-cards {{ scrollbar-width: thin; scrollbar-color: #4b5563 transparent; }}</style>
        <!-- Sprint 3.A.4: CSRF init. Кладёт токен в window.SIHA_CSRF и оборачивает
             window.fetch — на любой /api/* POST/PUT/DELETE/PATCH добавляется
             X-CSRF-Token header. Если токен из cookie ещё не получен — GET /api/csrf. -->
        <script>
        (function() {{
          function readCookie(name) {{
            var m = document.cookie.match(new RegExp('(?:^|;\\\\s*)' + name + '=([^;]+)'));
            return m ? decodeURIComponent(m[1]) : null;
          }}
          window.SIHA_CSRF = readCookie('siha_csrf');
          var pending = window.SIHA_CSRF ? Promise.resolve() : fetch('/api/csrf')
              .then(function(r) {{ return r.json(); }})
              .then(function(j) {{ window.SIHA_CSRF = j.token; }})
              .catch(function(e) {{ console.error('CSRF init failed', e); }});
          window.SIHA_CSRF_READY = pending;
          var origFetch = window.fetch.bind(window);
          window.fetch = function(input, init) {{
            // ИСПРАВЛЕНИЕ: Ждем получения CSRF-токена перед отправкой любого запроса
            return window.SIHA_CSRF_READY.then(function() {{
                init = init || {{}};
                init.headers = init.headers || {{}};
                var url = typeof input === 'string' ? input : (input && input.url) || '';
                var method = (init.method || (input && input.method) || 'GET').toUpperCase();
                if (url.indexOf('/api/') === 0 &&
                    ['POST','PUT','DELETE','PATCH'].indexOf(method) !== -1) {{
                        if (window.SIHA_CSRF) {{
                            if (init.headers instanceof Headers) {{
                                init.headers.set('X-CSRF-Token', window.SIHA_CSRF);
                            }} else {{
                                init.headers['X-CSRF-Token'] = window.SIHA_CSRF;
                            }}
                       }}
                    }}
                return origFetch(input, init);
            }});
        }};
        }})();
        </script>
    </head>
    <body class="bg-gray-900 text-white font-sans antialiased flex justify-center min-h-screen bg-gradient-to-b from-gray-900 to-black relative pb-10">
        {imp_banner}
        <!-- П.6-5: тот же публичный ads-strip что и на лендинге. Даже в ЛК
             баннер имеет смысл (крупные акции). Локальный dismiss живёт в
             том же localStorage 'siha_dismissed_ads'. -->
        <div id="siha-ads-strip" class="hidden absolute top-0 left-0 right-0 z-50"></div>

        <div class="w-full max-w-md">
            <!-- Sprint 4 (sticky-header): шапка прилипает к верху, при скролле
                 ниже карточки баланса появляется компактный «Баланс N₽» вместо
                 пустого места справа. -->
            <div class="sticky top-0 z-40 bg-gray-900/85 backdrop-blur-sm">
                <div class="flex justify-between items-center py-3 px-6 gap-2">
                    <h1 class="inline-flex items-center leading-none">{_brand.header_logo_html(sm=False)}</h1>
                    <div id="sticky-balance" class="hidden flex-col items-end text-right leading-tight overflow-hidden ml-auto">
                        <div class="text-[10px] uppercase tracking-wider text-gray-400" id="sticky-balance-label">Баланс</div>
                        <div class="font-bold text-white whitespace-nowrap" id="sticky-balance-value">{balance:.2f} ₽</div>
                    </div>
                    <div class="flex items-center gap-2 relative">
                        <!-- П.6: колокольчик уведомлений в ЛК. Badge с числом
                             непрочитанных, dropdown с items. Скрыт если inbox
                             пустой (после fetch устанавливается hidden/visible). -->
                        <button onclick="toggleNotifDropdown(event)" id="notif-btn" title="Уведомления"
                                class="hidden text-gray-400 hover:text-white text-sm bg-gray-800 px-2 py-1 rounded-full border border-gray-700 w-8 h-8 flex items-center justify-center relative">
                            <i class="fa-regular fa-bell"></i>
                            <span id="notif-badge" class="hidden absolute -top-1 -right-1 bg-red-500 text-white text-[10px] font-bold rounded-full w-4 h-4 flex items-center justify-center leading-none">0</span>
                        </button>
                        <div id="notif-dropdown" class="hidden absolute right-0 top-10 z-50 w-80 max-w-[calc(100vw-32px)] bg-gray-800 border border-gray-700 rounded-2xl shadow-2xl overflow-hidden text-sm">
                            <div class="flex items-center justify-between px-4 py-2 border-b border-gray-700">
                                <span class="font-semibold text-gray-200">Уведомления</span>
                                <button onclick="notifDismissAll(event)" class="text-[11px] text-blue-400 hover:text-blue-300">Прочитать всё</button>
                            </div>
                            <div id="notif-list" class="max-h-96 overflow-y-auto"></div>
                        </div>
                        <button onclick="toggleSettingsMenu(event)" id="settings-btn" title="Меню"
                                class="text-gray-400 hover:text-white text-sm bg-gray-800 px-2 py-1 rounded-full border border-gray-700 w-8 h-8 flex items-center justify-center">
                            <i class="fa-solid fa-ellipsis"></i>
                        </button>
                        <div id="settings-menu" class="hidden absolute right-0 top-10 z-50 w-56 bg-gray-800 border border-gray-700 rounded-2xl shadow-2xl overflow-hidden text-sm">
                            {account_id_row}
                            {account_google_row}
                            <a href="/pricing" class="flex items-center gap-3 px-4 py-3 hover:bg-gray-700 text-gray-200">
                                <i class="fa-solid fa-tags text-blue-400 w-4 text-center"></i><span>Тарифы</span>
                            </a>
                            <a href="/privacy" class="flex items-center gap-3 px-4 py-3 hover:bg-gray-700 text-gray-200">
                                <i class="fa-solid fa-shield-halved text-green-400 w-4 text-center"></i><span>Политика</span>
                            </a>
                            <a href="/terms" class="flex items-center gap-3 px-4 py-3 hover:bg-gray-700 text-gray-200">
                                <i class="fa-regular fa-file-lines text-yellow-400 w-4 text-center"></i><span>Соглашение</span>
                            </a>
                            <a href="{config.SUPPORT_URL}" target="_blank" rel="noopener" class="flex items-center gap-3 px-4 py-3 hover:bg-gray-700 text-gray-200">
                                <i class="fa-solid fa-headset text-cyan-400 w-4 text-center"></i><span>Поддержка (Telegram)</span>
                            </a>
                            <div role="button" tabindex="0" onclick="copySupportEmail('{support_email}')" title="Нажмите, чтобы скопировать" style="cursor:pointer" class="flex items-center gap-3 px-4 py-3 hover:bg-gray-700 text-gray-200">
                                <i class="fa-regular fa-envelope text-amber-400 w-4 text-center"></i><span style="user-select:all">{support_email}</span>
                            </div>
                            {menu_tg_link}
                            {menu_password_link}
                            {menu_change_email_link}
                            {menu_change_tg_link}
                            {menu_link_email}
                            <div class="border-t border-gray-700"></div>
                            <button onclick="cabinetLogout()" class="w-full text-left flex items-center gap-3 px-4 py-3 hover:bg-gray-700 text-gray-200">
                                <i class="fa-solid fa-right-from-bracket text-gray-400 w-4 text-center"></i><span>Выйти</span>
                            </button>
                            <button onclick="cabinetLogoutAll()" class="w-full text-left flex items-center gap-3 px-4 py-3 hover:bg-gray-700 text-red-400">
                                <i class="fa-solid fa-power-off w-4 text-center"></i><span>Выйти со всех устройств</span>
                            </button>
                        </div>
                    </div>
                </div>
            </div>

            <div class="px-6 pt-2">

            <div id="balance-card" class="bg-gray-800 rounded-3xl p-6 mb-6 shadow-lg border border-gray-700 relative overflow-hidden">
                <div class="absolute top-0 right-0 w-32 h-32 bg-green-500 rounded-full mix-blend-multiply filter blur-3xl opacity-20"></div>
                {_render_expires_badge(expires_label, sub_status)}
                <p class="text-gray-400 text-xs mb-0.5">Баланс</p>
                <div id="balance-value" class="text-2xl font-bold mb-1 {_balance_color(days_left, subscription_stopped)}">{balance:.2f} <span class="text-base text-gray-400">₽</span></div>
                <div class="text-[10px] text-gray-400 mb-4">
                    <span>основной <span class="text-white font-semibold">{balance_main:.2f}₽</span></span>
                    <span class="mx-1">+</span>
                    <span>бонусный <span class="text-purple-300 font-semibold">{balance_bonus:.2f}₽</span></span>
                </div>
                <p class="text-gray-400 text-xs mb-0.5">Остаток подписки</p>
                <div id="days-left" class="text-base font-semibold {_days_left_color(days_left, subscription_stopped)}">{_format_subscription_left(days_left, days_approx)}</div>
                <div class="text-[10px] text-gray-500 mt-1">Ежедневная стоимость: <span class="text-gray-300">{daily_cost:.2f}₽</span></div>
                <div class="grid grid-cols-2 gap-3 mt-6">
                    <button id="topup-btn" onclick="openTopupModal()" class="bg-gradient-to-r from-green-500 to-green-600 hover:from-green-400 hover:to-green-500 text-white font-bold py-3 px-2 rounded-xl transition shadow-[0_0_15px_rgba(34,197,94,0.3)] flex justify-center items-center"><i class="fa-solid fa-wallet mr-2"></i> Пополнить</button>
                    <button onclick="openModal('history-modal')" class="bg-gray-700 hover:bg-gray-600 text-white font-bold py-3 px-2 rounded-xl transition flex justify-center items-center border border-gray-600"><i class="fa-solid fa-clock-rotate-left mr-2 text-gray-400"></i> История</button>
                </div>
                <!-- П.13: инпут промокода. Compact — не отвлекает основной flow
                     топапа, но заметен. Enter в поле = submit. Reply-строка
                     под инпутом окрашивается по итогу (зелёный/красный). -->
                <div class="mt-4 pt-4 border-t border-gray-700/60">
                    <label class="text-[10px] text-gray-400 uppercase tracking-wider block mb-1.5">
                        <i class="fa-solid fa-ticket mr-1"></i> Промокод
                    </label>
                    <div class="flex gap-2">
                        <input id="promo-input" type="text" maxlength="20"
                               placeholder="XXXXX"
                               oninput="this.value=this.value.toUpperCase()"
                               onkeydown="if(event.key==='Enter'){{event.preventDefault();activatePromo();return false;}}"
                               class="flex-1 min-w-0 bg-gray-900 border border-gray-700 rounded-xl px-3 py-2 text-white text-sm text-center font-mono tracking-widest focus:outline-none focus:border-purple-500">
                        <button onclick="activatePromo()"
                                class="bg-purple-600 hover:bg-purple-500 text-white font-bold px-4 py-2 rounded-xl text-sm whitespace-nowrap">
                            <i class="fa-solid fa-gift mr-1"></i> Активировать
                        </button>
                    </div>
                    <div id="promo-msg" class="text-xs mt-1.5 min-h-[16px]"></div>
                </div>
            </div>

            {trial_banner}
            {partner_card}
            <!-- Sprint 4: «Мои устройства» — обёрнуты в карточку как баланс,
                 общий стиль. Внутренние строки чуть тёмнее (bg-gray-900/60)
                 чтобы визуально не сливались с внешним bg-gray-800. -->
            <div class="bg-gray-800 rounded-3xl p-5 mb-6 border border-gray-700">
                <div class="flex justify-between items-end mb-4">
                    <div>
                        <h2 class="text-xl font-bold leading-tight">Мои подписки</h2>
                        <p class="text-xs text-gray-400 mt-0.5">Активно <span id="device-count">0</span></p>
                    </div>
                    <button onclick="openAddDeviceModal()" class="text-sm bg-blue-500/20 text-blue-400 hover:bg-blue-500/30 px-3 py-1.5 rounded-lg transition font-semibold whitespace-nowrap"><i class="fa-solid fa-plus mr-1"></i> Добавить</button>
                </div>

                <div id="device-list" class="space-y-2"></div>
                <div id="empty-state" class="hidden text-center py-6 bg-gray-900/40 rounded-2xl border border-gray-700/50 border-dashed"><i class="fa-solid fa-mobile-screen text-4xl text-gray-600 mb-3"></i><p class="text-gray-400">Устройств пока нет</p></div>
            </div>

            <!-- Sprint 3.B.fix6: «Пригласи друга» — крупный блок под устройствами.
                 Промо-текст динамический: PROMO_MODE=True → CPA за первое
                 устройство (first_device_bonus), иначе — за первое пополнение
                 (first_topup_bonus) плюс revshare (ref_percent). Тексты
                 собираются в Python (ref_promo_headline / ref_promo_body) и
                 подставляются сюда, чтобы f-string не таскал условную логику. -->
            <div class="bg-gradient-to-br from-purple-600/20 to-pink-600/20 border border-purple-500/30 rounded-2xl p-5 mt-8 text-center">
                <div class="text-3xl mb-2">👉 👈</div>
                <p class="font-bold text-white text-lg leading-tight">Пригласи друга</p>
                <p class="text-sm text-white leading-tight mb-2">{ref_promo_headline}</p>
                <p class="text-xs text-gray-300 mb-4">{ref_promo_body}</p>
                <div class="flex gap-3 justify-center">
                    <button onclick="shareRef()" class="flex-1 bg-blue-600 hover:bg-blue-500 text-white font-semibold py-2.5 rounded-xl transition flex items-center justify-center gap-2">
                        <i class="fa-solid fa-share-nodes"></i> Отправить
                    </button>
                    <button onclick="copyRefFromInput()" class="flex-1 bg-gray-700 hover:bg-gray-600 text-white font-semibold py-2.5 rounded-xl transition flex items-center justify-center gap-2">
                        <i class="fa-regular fa-copy"></i> Скопировать
                    </button>
                </div>
                <input type="text" readonly value="{ref_url}" class="hidden" id="ref-link-input">
            </div>

            {tg_bonus_block}
            {tg_link_block}

            <div class="mt-6 flex flex-wrap justify-center gap-x-4 gap-y-2 text-xs text-gray-400">
                <a href="/pricing" class="hover:text-white transition"><i class="fa-solid fa-tags mr-1"></i> Тарифы</a>
                <span class="text-gray-700">·</span>
                <a href="/privacy" class="hover:text-white transition"><i class="fa-solid fa-shield-halved mr-1"></i> Политика</a>
                <span class="text-gray-700">·</span>
                <a href="/terms" class="hover:text-white transition"><i class="fa-solid fa-file-contract mr-1"></i> Соглашение</a>
                <span class="text-gray-700">·</span>
                <a href="{config.SUPPORT_URL}" target="_blank" rel="noopener" class="hover:text-white transition"><i class="fa-solid fa-headset mr-1"></i> Поддержка</a>
                <span class="text-gray-700">·</span>
                <span role="button" tabindex="0" onclick="copySupportEmail('{support_email}')" title="Нажмите, чтобы скопировать" style="user-select:all;cursor:pointer" class="hover:text-white transition"><i class="fa-regular fa-envelope mr-1"></i> {support_email}</span>
            </div>

            </div>  <!-- /px-6 pt-2 -->

        </div>

        <div id="backdrop" class="hidden fixed inset-0 bg-black/80 backdrop-blur-sm z-40 transition-opacity"></div>

        <div id="history-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl h-[85vh] flex flex-col">
                <div class="flex justify-between items-center mb-5">
                    <h3 class="text-xl font-bold">История операций</h3>
                    <button onclick="closeModals()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <div class="flex bg-gray-900 rounded-xl p-1 mb-5 border border-gray-700">
                    <button onclick="setHistoryFilter('transactions')" id="filter-transactions" class="flex-1 py-2 rounded-lg bg-gray-700 text-white font-semibold transition">Транзакции</button>
                    <button onclick="setHistoryFilter('topups')" id="filter-topups" class="flex-1 py-2 rounded-lg text-gray-400 transition">Пополнения</button>
                    <button onclick="setHistoryFilter('actions')" id="filter-actions" class="flex-1 py-2 rounded-lg text-gray-400 transition">Действия</button>
                </div>
                <div id="history-list-container" class="flex-1 overflow-y-auto space-y-5 pr-1"></div>
            </div>
        </div>

        <div id="tg-link-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl">
                <div class="flex justify-between items-center mb-4">
                    <h3 class="text-xl font-bold"><i class="fa-brands fa-telegram text-blue-400 mr-2"></i>Привязать Telegram</h3>
                    <button onclick="closeModals()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <p class="text-sm text-gray-400 mb-4">Выберите способ привязки. Если у вас несколько Telegram-аккаунтов на устройстве — используйте команду /attach в нужном аккаунте.</p>
                <div class="space-y-3">
                    <a id="tg-link-app" href="#" class="block w-full bg-blue-600 hover:bg-blue-500 text-white font-semibold py-3 rounded-xl text-center transition">
                        <i class="fa-solid fa-mobile-screen-button mr-2"></i> Открыть в приложении
                    </a>
                    <a id="tg-link-web" href="#" target="_blank" rel="noopener" class="block w-full bg-gray-700 hover:bg-gray-600 text-white font-semibold py-3 rounded-xl text-center transition">
                        <i class="fa-solid fa-globe mr-2"></i> Открыть в браузере (Telegram Web)
                    </a>
                    <button type="button" onclick="copyAttachCmd()" class="w-full bg-gray-700 hover:bg-gray-600 text-white font-semibold py-3 rounded-xl text-center transition flex items-center justify-center gap-2">
                        <i class="fa-regular fa-copy"></i> <span id="tg-link-copy-text">Скопировать команду /attach</span>
                    </button>
                </div>
                <input type="text" readonly value="" class="hidden" id="tg-link-attach">
                <p class="text-xs text-gray-500 mt-4 text-center">Команда действует 30 минут.</p>
            </div>
        </div>

        <div id="dl-choice-modal" class="hidden fixed inset-0 z-[70] bg-black/60 flex items-center justify-center p-4" onclick="closeDlChoice()">
            <div class="bg-gray-800 w-full max-w-sm rounded-2xl p-5 border border-gray-700 shadow-2xl" onclick="event.stopPropagation()">
                <div class="flex justify-between items-center mb-4">
                    <h3 id="dl-choice-title" class="text-lg font-bold"><i class="fa-solid fa-download text-blue-400 mr-2"></i>Скачать</h3>
                    <button onclick="closeDlChoice()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <div id="dl-choice-body" class="flex flex-col gap-2"></div>
            </div>
        </div>

        <div id="link-email-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl">
                <div class="flex justify-between items-center mb-4">
                    <h3 class="text-xl font-bold"><i class="fa-regular fa-envelope text-blue-400 mr-2"></i>Привязать Email</h3>
                    <button onclick="closeModals()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <form id="link-email-step1" onsubmit="event.preventDefault(); linkEmailRequest(); return false;">
                    <p class="text-xs text-gray-400 mb-3">Привяжите email — это резервный способ войти в кабинет, если потеряете доступ к Telegram. Минимум 8 символов в пароле.</p>
                    <label class="block text-xs text-gray-400 mb-1" for="link-email-input">Email</label>
                    <input id="link-email-input" name="username" type="email"
                           autocomplete="username" autocapitalize="off" autocorrect="off" spellcheck="false"
                           class="w-full bg-gray-900 border border-gray-600 text-white text-sm rounded-xl px-4 py-3 mb-3 focus:outline-none focus:border-blue-500 transition">
                    <label class="block text-xs text-gray-400 mb-1" for="link-email-pwd">Пароль (мин. 8 символов)</label>
                    <input id="link-email-pwd" name="new-password" type="password" autocomplete="new-password"
                           class="w-full bg-gray-900 border border-gray-600 text-white text-sm rounded-xl px-4 py-3 mb-3 focus:outline-none focus:border-blue-500 transition">
                    <label class="block text-xs text-gray-400 mb-1" for="link-email-pwd2">Повторите пароль</label>
                    <input id="link-email-pwd2" name="new-password-confirm" type="password" autocomplete="new-password"
                           class="w-full bg-gray-900 border border-gray-600 text-white text-sm rounded-xl px-4 py-3 mb-3 focus:outline-none focus:border-blue-500 transition">
                    <p id="link-email-msg1" class="text-xs text-red-400 min-h-[1em] mb-2"></p>
                    <button id="link-email-btn1" type="submit"
                            class="w-full bg-blue-600 hover:bg-blue-500 text-white font-bold py-3 rounded-xl transition">
                        Отправить код
                    </button>
                    {google_in_form_block}
                </form>
                <form id="link-email-step2" class="hidden" onsubmit="event.preventDefault(); linkEmailConfirm(); return false;">
                    <p id="link-email-step2-hint" class="text-xs text-gray-400 mb-3">Введите 6-значный код, отправленный на email.</p>
                    <label class="block text-xs text-gray-400 mb-1" for="link-email-code">Код подтверждения</label>
                    <input id="link-email-code" type="text" inputmode="numeric" maxlength="6"
                           autocomplete="one-time-code" autocapitalize="off"
                           class="w-full bg-gray-900 border border-gray-600 text-white text-lg tracking-widest text-center rounded-xl px-4 py-3 mb-3 focus:outline-none focus:border-blue-500 transition">
                    <p id="link-email-msg2" class="text-xs text-red-400 min-h-[1em] mb-2"></p>
                    <button id="link-email-btn2" type="submit"
                            class="w-full bg-blue-600 hover:bg-blue-500 text-white font-bold py-3 rounded-xl transition">
                        Подтвердить
                    </button>
                </form>
            </div>
        </div>

        <div id="password-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl">
                <div class="flex justify-between items-center mb-4">
                    <h3 id="password-modal-title" class="text-xl font-bold"><i class="fa-solid fa-key text-yellow-400 mr-2"></i>Сменить пароль</h3>
                    <button onclick="closeModals()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <p id="password-modal-hint" class="text-xs text-gray-400 mb-4">Введите текущий пароль, затем новый — он заменит старый при входе на сайт.</p>
                <form onsubmit="event.preventDefault(); savePassword(); return false;">
                    <div id="password-current-wrap" class="mb-3">
                        <label class="block text-xs text-gray-400 mb-1" for="password-current">Текущий пароль</label>
                        <input id="password-current" name="current-password" type="password" autocomplete="current-password"
                               class="w-full bg-gray-900 border border-gray-600 text-white text-sm rounded-xl px-4 py-3 focus:outline-none focus:border-yellow-500 transition">
                    </div>
                    <label class="block text-xs text-gray-400 mb-1" for="password-new">Новый пароль <span class="text-gray-500">(минимум 8 символов)</span></label>
                    <input id="password-new" name="new-password" type="password" autocomplete="new-password"
                           class="w-full bg-gray-900 border border-gray-600 text-white text-sm rounded-xl px-4 py-3 mb-3 focus:outline-none focus:border-yellow-500 transition">
                    <label class="block text-xs text-gray-400 mb-1" for="password-new-confirm">Повторите новый пароль</label>
                    <input id="password-new-confirm" name="new-password-confirm" type="password" autocomplete="new-password"
                           class="w-full bg-gray-900 border border-gray-600 text-white text-sm rounded-xl px-4 py-3 mb-3 focus:outline-none focus:border-yellow-500 transition">
                    <p id="password-msg" class="text-xs text-red-400 min-h-[1em] mb-2"></p>
                    <button id="password-submit" type="submit"
                            class="w-full bg-yellow-600 hover:bg-yellow-500 text-white font-bold py-3 rounded-xl transition">
                        Сохранить
                    </button>
                </form>
            </div>
        </div>

        <div id="add-step1-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl overflow-y-auto" style="max-height:88vh;max-height:88dvh">
                <div class="flex justify-between items-center mb-4"><h3 class="text-xl font-bold">Новая подписка</h3><button onclick="closeModals()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button></div>
                <input type="text" id="new-device-name" placeholder="Имя (например: Мой iPhone)" class="w-full bg-gray-900 border border-gray-600 text-white text-sm rounded-xl px-4 py-3 mb-4 focus:outline-none focus:border-green-500 transition">

                <p class="text-xs text-gray-400 mb-2">Тариф:</p>
                <!-- Кастомные карточки тарифов (имя + цена + описание) вместо
                     нативного select. Выбор пишется в скрытый #new-device-plan. -->
                <div id="new-device-plan-cards" class="space-y-2 mb-4 max-h-72 overflow-y-auto pr-1"></div>
                <input type="hidden" id="new-device-plan">

                <!-- Месячный (обход) тариф: выбор числа пользователей → цена из сетки -->
                <div id="monthly-users-block" class="hidden mb-4">
                    <p class="text-xs text-gray-400 mb-2">Количество устройств:</p>
                    <select id="new-device-users" onchange="onAddUsersChange()" class="w-full bg-gray-900 border border-gray-600 text-white text-sm rounded-xl px-4 py-3 focus:outline-none focus:border-green-500 transition"></select>
                    <p id="monthly-price-hint" class="text-sm text-green-400 font-semibold mt-2"></p>
                </div>

                <p id="add-plan-error" class="text-xs text-red-400 font-semibold mb-2 hidden">⚠️ Пожалуйста, выберите тариф.</p>
                <!-- Выбор платформы (DEVICE_OS_PICKER_ENABLED). Выключено → скрыт, вместо
                     него одна кнопка «Продолжить» (os='any', пикер покажет все приложения). -->
                <div id="add-os-block">
                    <p class="text-xs text-gray-400 mb-2">Выберите платформу:</p>
                    <div class="grid grid-cols-2 gap-3">
                        <button onclick="generateDevice('iOS')" class="bg-gray-700 hover:bg-gray-600 p-4 rounded-2xl flex flex-col items-center gap-2 transition"><i class="fa-brands fa-apple text-3xl"></i> <span>iOS / Mac</span></button>
                        <button onclick="generateDevice('Android')" class="bg-gray-700 hover:bg-gray-600 p-4 rounded-2xl flex flex-col items-center gap-2 transition"><i class="fa-brands fa-android text-3xl text-green-400"></i> <span>Android</span></button>
                        <button onclick="generateDevice('Windows')" class="bg-gray-700 hover:bg-gray-600 p-4 rounded-2xl flex flex-col items-center gap-2 transition col-span-2"><i class="fa-brands fa-windows text-3xl text-blue-400"></i> <span>Windows</span></button>
                    </div>
                </div>
                <div id="add-noos-block" class="hidden">
                    <button onclick="generateDevice('any')" class="w-full bg-green-600 hover:bg-green-500 text-white font-bold p-4 rounded-2xl flex items-center justify-center gap-2 transition"><i class="fa-solid fa-plus"></i> <span>Продолжить</span></button>
                </div>
            </div>
        </div>

        <!-- Пробный доступ (sub_trial): выбор ОС → бесплатная подписка (минуем имя/тариф) -->
        <div id="trial-os-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl">
                <div class="flex justify-between items-center mb-1"><h3 class="text-xl font-bold">🎁 Пробный доступ</h3><button onclick="closeModals()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button></div>
                <p class="text-xs text-gray-400 mb-4">Выберите вашу систему — дальше сразу ссылка и выбор приложения.</p>
                <div class="grid grid-cols-2 gap-3">
                    <button onclick="grantTrial('iOS')" class="bg-gray-700 hover:bg-gray-600 p-4 rounded-2xl flex flex-col items-center gap-2 transition"><i class="fa-brands fa-apple text-3xl"></i> <span>iOS / Mac</span></button>
                    <button onclick="grantTrial('Android')" class="bg-gray-700 hover:bg-gray-600 p-4 rounded-2xl flex flex-col items-center gap-2 transition"><i class="fa-brands fa-android text-3xl text-green-400"></i> <span>Android</span></button>
                    <button onclick="grantTrial('Windows')" class="bg-gray-700 hover:bg-gray-600 p-4 rounded-2xl flex flex-col items-center gap-2 transition col-span-2"><i class="fa-brands fa-windows text-3xl text-blue-400"></i> <span>Windows</span></button>
                </div>
            </div>
        </div>

        <div id="promo-os-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl">
                <div class="flex justify-between items-center mb-1"><h3 class="text-xl font-bold">🎟️ Новая подписка по промокоду</h3><button onclick="cancelPromoFlow()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button></div>
                <p class="text-xs text-gray-400 mb-4">Выберите вашу систему — дальше сразу ссылка и выбор приложения.</p>
                <div class="grid grid-cols-2 gap-3">
                    <button onclick="grantPromoNew('iOS')" class="bg-gray-700 hover:bg-gray-600 p-4 rounded-2xl flex flex-col items-center gap-2 transition"><i class="fa-brands fa-apple text-3xl"></i> <span>iOS / Mac</span></button>
                    <button onclick="grantPromoNew('Android')" class="bg-gray-700 hover:bg-gray-600 p-4 rounded-2xl flex flex-col items-center gap-2 transition"><i class="fa-brands fa-android text-3xl text-green-400"></i> <span>Android</span></button>
                    <button onclick="grantPromoNew('Windows')" class="bg-gray-700 hover:bg-gray-600 p-4 rounded-2xl flex flex-col items-center gap-2 transition col-span-2"><i class="fa-brands fa-windows text-3xl text-blue-400"></i> <span>Windows</span></button>
                </div>
            </div>
        </div>

        <!-- Партнёрская вкладка: сейф + вывод USDT + перевод в ЛК (только is_partner) -->
        <div id="partner-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl max-h-[88vh] overflow-y-auto">
                <div class="flex justify-between items-center mb-4"><h3 class="text-xl font-bold"><i class="fa-solid fa-handshake text-amber-400 mr-1"></i> Партнёрам</h3><button onclick="closeModals()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button></div>
                <div class="grid grid-cols-3 gap-2 mb-2 text-center">
                    <div class="bg-gray-900/60 rounded-2xl p-3"><p class="text-lg font-bold text-white" id="p-referrals">0</p><p class="text-[11px] text-gray-400">рефералов</p></div>
                    <div class="bg-gray-900/60 rounded-2xl p-3"><p class="text-lg font-bold text-amber-300" id="p-pending">0₽</p><p class="text-[11px] text-gray-400">заморожено</p></div>
                    <div class="bg-gray-900/60 rounded-2xl p-3"><p class="text-lg font-bold text-green-400" id="p-available">0</p><p class="text-[11px] text-gray-400">USDT к выводу</p></div>
                </div>
                <div class="grid grid-cols-2 gap-2 mb-4 text-center">
                    <div class="bg-gray-900/60 rounded-2xl p-3"><p class="text-lg font-bold text-white" id="p-earned-rub">0₽</p><p class="text-[11px] text-gray-400">получено с рефералов</p></div>
                    <div class="bg-gray-900/60 rounded-2xl p-3"><p class="text-lg font-bold text-white" id="p-withdrawn">0</p><p class="text-[11px] text-gray-400">USDT выведено</p></div>
                </div>
                <p class="text-[11px] text-gray-500 mb-4" id="p-hint"></p>

                <div class="bg-gray-900/40 rounded-2xl p-4 mb-3">
                    <p class="font-semibold text-sm mb-2">Мои промокоды <span class="text-[11px] text-gray-400 font-normal" id="p-codes-cap"></span></p>
                    <div id="p-codes" class="space-y-1.5 text-sm mb-2"></div>
                    <div class="flex gap-2">
                        <input type="text" id="p-newcode" maxlength="20" placeholder="Свой код (A-Z, 0-9)" class="flex-1 min-w-0 bg-gray-900 border border-gray-600 text-white text-sm rounded-xl px-3 py-2.5 focus:outline-none focus:border-amber-500">
                        <button onclick="createPartnerPromo()" class="bg-amber-600 hover:bg-amber-500 text-white font-bold px-4 rounded-xl transition whitespace-nowrap">Создать</button>
                    </div>
                    <p class="text-[11px] text-gray-500 mt-1.5" id="p-codes-hint"></p>
                </div>

                <div class="bg-gray-900/40 rounded-2xl p-4 mb-3">
                    <p class="font-semibold text-sm mb-2">Вывести в USDT</p>
                    <select id="p-network" onchange="partnerPreview()" class="w-full bg-gray-900 border border-gray-600 text-white text-sm rounded-xl px-3 py-2.5 mb-2 focus:outline-none focus:border-amber-500"></select>
                    <div class="flex gap-2 mb-2">
                        <input type="number" step="0.000001" min="0" id="p-amount" oninput="partnerPreview()" placeholder="Сумма к списанию (USDT)" class="flex-1 min-w-0 bg-gray-900 border border-gray-600 text-white text-sm rounded-xl px-3 py-2.5 focus:outline-none focus:border-amber-500">
                        <button type="button" onclick="partnerSetMax()" class="bg-gray-700 hover:bg-gray-600 text-white text-sm font-semibold px-3 rounded-xl whitespace-nowrap">Макс</button>
                    </div>
                    <input type="text" id="p-address" placeholder="Адрес кошелька" class="w-full bg-gray-900 border border-gray-600 text-white text-sm rounded-xl px-3 py-2.5 mb-2 focus:outline-none focus:border-amber-500">
                    <input type="text" id="p-memo" placeholder="memo / тег (для TON)" class="w-full bg-gray-900 border border-gray-600 text-white text-sm rounded-xl px-3 py-2.5 mb-2 focus:outline-none focus:border-amber-500 hidden">
                    <p class="text-xs text-gray-400 mb-2" id="p-withdraw-preview"></p>
                    <button id="p-withdraw-btn" onclick="submitPartnerWithdraw()" class="w-full bg-amber-600 hover:bg-amber-500 text-white font-bold py-2.5 rounded-xl transition disabled:opacity-50 disabled:cursor-not-allowed">Создать заявку</button>
                </div>

                <div class="bg-gray-900/40 rounded-2xl p-4 mb-3">
                    <p class="font-semibold text-sm mb-2">Перевести в баланс ЛК <span class="text-[11px] text-gray-400 font-normal">(без комиссии)</span></p>
                    <input type="number" step="0.000001" min="0" id="p-transfer-amount" oninput="partnerTransferPreview()" placeholder="Сумма (USDT)" class="w-full bg-gray-900 border border-gray-600 text-white text-sm rounded-xl px-3 py-2.5 mb-2 focus:outline-none focus:border-green-500">
                    <p class="text-xs text-gray-400 mb-2" id="p-transfer-preview"></p>
                    <button onclick="submitPartnerTransfer()" class="w-full bg-green-600 hover:bg-green-500 text-white font-bold py-2.5 rounded-xl transition">Перевести в ЛК</button>
                </div>

                <p class="text-xs text-red-400 min-h-[16px] mb-2" id="p-msg"></p>
                <div class="flex items-center gap-2 mb-2">
                    <p class="font-semibold text-sm">История</p>
                    <div class="flex gap-1 ml-auto text-[11px]">
                        <button id="p-tab-accr" onclick="partnerTab('accr')" class="px-2.5 py-1 rounded-lg bg-amber-600 text-white transition">Начисления</button>
                        <button id="p-tab-conv" onclick="partnerTab('conv')" class="px-2.5 py-1 rounded-lg bg-gray-700 text-gray-300 hover:bg-gray-600 transition">Конвертация</button>
                        <button id="p-tab-wd" onclick="partnerTab('wd')" class="px-2.5 py-1 rounded-lg bg-gray-700 text-gray-300 hover:bg-gray-600 transition">Выводы</button>
                    </div>
                </div>
                <!-- Фильтры: статус (на вкладке «Начисления») + период (все вкладки) -->
                <div class="flex flex-wrap gap-2 mb-2 text-[11px]">
                    <select id="p-filter-status" onchange="renderPartnerHistory()" class="bg-gray-900 border border-gray-600 text-gray-200 rounded-lg px-2 py-1 focus:outline-none focus:border-amber-500">
                        <option value="all">Все статусы</option>
                        <option value="pending">Заморожено</option>
                        <option value="converted">Сконвертировано</option>
                        <option value="refund">Возвраты</option>
                        <option value="refunded">Возвращённые</option>
                    </select>
                    <input type="date" id="p-filter-from" onchange="renderPartnerHistory()" class="bg-gray-900 border border-gray-600 text-gray-200 rounded-lg px-2 py-1 focus:outline-none focus:border-amber-500" title="С даты">
                    <input type="date" id="p-filter-to" onchange="renderPartnerHistory()" class="bg-gray-900 border border-gray-600 text-gray-200 rounded-lg px-2 py-1 focus:outline-none focus:border-amber-500" title="По дату">
                    <button onclick="partnerResetFilters()" class="px-2 py-1 rounded-lg bg-gray-700 text-gray-300 hover:bg-gray-600 transition">Сброс</button>
                </div>
                <div id="p-history" class="space-y-1.5 text-sm"></div>
            </div>
        </div>

        <!-- Подтверждение вывода (пустой memo для TON / неоднозначная сеть ERC↔BEP) -->
        <div id="partner-confirm-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-amber-500/40 shadow-2xl">
                <p class="text-lg font-bold mb-3">⚠️ Подтверждение</p>
                <p class="text-sm text-gray-200 mb-4" id="pcf-text"></p>
                <label class="flex items-start gap-2 mb-4 text-sm text-gray-300 cursor-pointer">
                    <input type="checkbox" id="pcf-check" class="w-4 h-4 mt-0.5"> <span>Подтверждаю, я понимаю риск.</span>
                </label>
                <div class="flex gap-2">
                    <button onclick="closeModalById('partner-confirm-modal')" class="flex-1 bg-gray-700 hover:bg-gray-600 text-white font-semibold py-2.5 rounded-xl transition">Отмена</button>
                    <button id="pcf-yes" class="flex-1 bg-amber-600 hover:bg-amber-500 text-white font-bold py-2.5 rounded-xl transition">Создать заявку</button>
                </div>
            </div>
        </div>

        <!-- Подробнее по строке истории партнёрки (начисление / конвертация) -->
        <div id="partner-detail-modal" class="hidden fixed inset-x-0 bottom-0 z-[70] p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl max-h-[88vh] overflow-y-auto">
                <div class="flex justify-between items-center mb-4">
                    <h3 class="text-lg font-bold" id="pd-title">Подробнее</h3>
                    <button onclick="closeModalById('partner-detail-modal')" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <div id="pd-body" class="space-y-2 text-sm"></div>
            </div>
        </div>

        <div id="ui-confirm-modal" class="hidden fixed inset-x-0 bottom-0 z-[70] p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl">
                <div class="flex justify-between items-start mb-3">
                    <p class="text-lg font-bold">⚠️ Подтверждение</p>
                    <button id="ui-confirm-x" class="text-gray-400 hover:text-white -mt-1 ml-2" title="Отмена"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <p class="text-sm text-gray-200 mb-5" id="ui-confirm-text" style="white-space: pre-line;"></p>
                <div class="flex gap-2">
                    <button id="ui-confirm-cancel" class="flex-1 bg-gray-700 hover:bg-gray-600 text-white font-semibold py-2.5 rounded-xl transition">Отмена</button>
                    <button id="ui-confirm-ok" class="flex-1 bg-purple-600 hover:bg-purple-500 text-white font-bold py-2.5 rounded-xl transition">Да</button>
                </div>
            </div>
        </div>

        <div id="add-step2-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl overflow-y-auto" style="max-height:88vh;max-height:88dvh">
                <h3 class="text-xl font-bold mb-2">Ваш ключ готов!</h3>
                <p class="text-sm text-yellow-400 mb-4"><i class="fa-solid fa-triangle-exclamation mr-1"></i>Только для одной подписки.</p>
                <div id="generated-key-display" class="bg-black/80 p-3 rounded-xl border border-gray-700 mb-3 font-mono text-xs text-green-400 break-all select-all max-h-32 overflow-y-auto"></div>
                <div id="generated-qr" class="hidden bg-white p-3 rounded-xl mb-3 mx-auto" style="width:fit-content;"></div>
                <div class="grid grid-cols-3 gap-2 mb-4">
                    <button onclick="toggleGeneratedQR()" class="bg-purple-600/20 border border-purple-500/30 text-purple-300 hover:bg-purple-600/30 font-semibold py-3 px-2 rounded-xl text-sm"><i class="fa-solid fa-qrcode mr-1"></i> QR</button>
                    <button class="bg-gray-700 text-white font-semibold py-3 px-2 rounded-xl text-sm"><i class="fa-solid fa-book-open mr-1"></i> Инструкция</button>
                    <button onclick="copyKey()" class="bg-blue-600 text-white font-semibold py-3 px-2 rounded-xl text-sm"><i class="fa-regular fa-copy mr-1"></i> Копировать</button>
                </div>
                <button id="btn-done" disabled onclick="window.location.reload()" class="w-full bg-gray-600 text-gray-400 font-bold py-3 px-4 rounded-xl cursor-not-allowed">Сначала скопируйте</button>
            </div>
        </div>

        <div id="app-picker-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl overflow-y-auto" style="max-height:88vh;max-height:88dvh">
                <div class="flex justify-between items-center mb-4">
                    <h3 class="text-xl font-bold" id="app-picker-title">Выберите приложение</h3>
                    <button onclick="closeAppPicker()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <p class="text-sm text-gray-400 mb-4">Нажмите приложение — получите QR-код и ссылку для подключения в пару касаний.</p>
                <div id="app-picker-buttons" class="grid gap-2"></div>
                <div id="app-screen" class="hidden">
                    <div id="app-qr" class="bg-white p-3 rounded-xl mb-3 mx-auto" style="width:fit-content;"></div>
                    <div id="app-link" class="bg-black/80 p-3 rounded-xl border border-gray-700 mb-3 font-mono text-[11px] text-green-400 break-all select-all max-h-24 overflow-y-auto"></div>
                    <div id="app-screen-actions" class="grid gap-2 mb-3"></div>
                    <button id="app-done-btn" disabled onclick="closeAppPicker()" class="w-full bg-gray-600 text-gray-400 font-semibold py-2.5 rounded-xl text-sm cursor-not-allowed mb-2">Готово</button>
                    <button onclick="appPickerBack()" class="w-full bg-gray-700 hover:bg-gray-600 text-white font-semibold py-2.5 rounded-xl text-sm"><i class="fa-solid fa-chevron-left mr-1"></i> Назад к приложениям</button>
                </div>
            </div>
        </div>

        <!-- «Подключение устройств»: вкладки Устройства/Блокировки.
             Устройства — подключённые приложения + управление слотами (Удалить =
             кулдаун, Заблокировать = permanent). Блокировки — активные блоки. -->
        <div id="connections-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl overflow-y-auto" style="max-height:88vh;max-height:88dvh">
                <div class="flex justify-between items-start mb-4">
                    <h3 class="text-xl font-bold">Подключение устройств</h3>
                    <button onclick="closeModals()" class="text-gray-400 hover:text-white flex-shrink-0 ml-2"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <!-- Вкладки -->
                <div class="flex gap-1 bg-gray-900/60 rounded-xl p-1 mb-4">
                    <button id="conn-tab-devices" onclick="switchConnTab('devices')" class="flex-1 py-2 px-3 rounded-lg text-sm font-semibold transition bg-gray-700 text-white">Устройства <span id="conn-tab-devices-n" class="text-xs opacity-70"></span></button>
                    <button id="conn-tab-blocks" onclick="switchConnTab('blocks')" class="flex-1 py-2 px-3 rounded-lg text-sm font-semibold transition text-gray-400 hover:text-white">Блокировки <span id="conn-tab-blocks-n" class="text-xs opacity-70"></span></button>
                </div>
                <!-- Вкладка «Устройства» -->
                <div id="conn-pane-devices">
                    <div id="conn-slots" class="text-sm text-gray-400 mb-3"></div>
                    <div id="conn-not-enforced" class="hidden text-xs text-amber-300/80 bg-amber-500/10 border border-amber-500/30 rounded-xl px-3 py-2 mb-3">Замок HWID сейчас выключен — удаление и блокировка слота не ограничат доступ.</div>
                    <div id="connections-list" class="space-y-3 mb-4"></div>
                    <button id="btn-add-another" onclick="addAnotherApp()" class="hidden w-full bg-green-600/20 border border-green-500/30 text-green-400 hover:bg-green-600/30 font-semibold py-3 px-4 rounded-xl transition">
                        <i class="fa-solid fa-plus mr-2"></i> <span id="btn-add-another-label">Добавить ещё</span>
                    </button>
                    <div id="conn-full-note" class="hidden text-xs text-gray-500 text-center">Все слоты заняты — удалите подключение, чтобы освободить место для нового.</div>
                </div>
                <!-- Вкладка «Блокировки» -->
                <div id="conn-pane-blocks" class="hidden">
                    <p class="text-sm text-gray-400 mb-3">Блокировка действует только на этот ключ. Новая подписка этот ключ не затронет.</p>
                    <div id="blocks-list" class="space-y-3"></div>
                </div>
            </div>
        </div>

        <div id="topup-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl">
                <div class="flex justify-between items-center mb-4">
                    <h3 class="text-xl font-bold">Пополнение баланса</h3>
                    <button onclick="closeModals()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <p class="text-sm text-gray-400 mb-2">Зачисление автоматическое.</p>
                <div id="topup-limit-note" class="text-xs mb-3"></div>
                <div id="topup-methods" class="flex flex-col gap-2 mb-4"></div>
                <div id="topup-presets" class="grid grid-cols-4 gap-2 mb-4"></div>
                <label class="text-xs text-gray-400">Сумма, ₽</label>
                <input id="topup-amount" type="number" min="{min_topup:.0f}" step="1" class="w-full bg-gray-900 border border-gray-600 text-white rounded-xl px-4 py-3 mb-4 focus:outline-none focus:border-green-500 transition" placeholder="500">
                <button onclick="createTopup()" id="topup-submit" class="w-full bg-green-600 hover:bg-green-500 font-bold py-3 rounded-xl"><i class="fa-solid fa-arrow-right mr-1"></i> Перейти к оплате</button>
                <button id="btn-refund-open" onclick="openModal('refund-modal'); closeModalById('topup-modal')" class="w-full text-sm text-gray-400 hover:text-white mt-3"><i class="fa-solid fa-rotate-left mr-1"></i> Запросить возврат средств</button>
            </div>
        </div>

        <!-- PAY_SITE_ONLY_ENABLED: в Mini App пополнение показываем как «на сайте» -->
        <div id="paysite-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl">
                <div class="flex justify-between items-center mb-4">
                    <h3 class="text-xl font-bold">💳 Пополнение — на сайте</h3>
                    <button onclick="closeModals()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <p class="text-sm text-gray-300 mb-4">Пополнить баланс можно в Личном кабинете <b>на сайте в браузере</b>. Откройте бота и нажмите «Личный кабинет» — там ваша личная ссылка на сайт.</p>
                <a id="paysite-bot-link" href="{bot_url}" class="block text-center w-full bg-green-600 hover:bg-green-500 text-white font-bold py-3 rounded-xl"><i class="fa-solid fa-up-right-from-square mr-2"></i> Открыть бота</a>
            </div>
        </div>

        {google_link_block}

        <div id="refund-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl">
                <div class="flex justify-between items-center mb-4">
                    <h3 class="text-xl font-bold">Возврат средств</h3>
                    <button onclick="closeModals()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <p class="text-sm text-gray-400 mb-3">Возврат возможен, только если услуга не была оказана по нашей вине — на реквизиты оплаты. Заявка рассматривается за 24 часа, возврат при одобрении — за 72 часа. Удерживается комиссия до {refund_commission_percent:.0f}%.</p>
                <label class="text-xs text-gray-400">Сумма к возврату, ₽</label>
                <input id="refund-amount" type="number" min="{min_refund:.0f}" step="1" class="w-full bg-gray-900 border border-gray-600 text-white rounded-xl px-4 py-3 mb-3 focus:outline-none focus:border-yellow-500 transition">
                <label class="text-xs text-gray-400">Причина (необязательно)</label>
                <textarea id="refund-reason" rows="3" class="w-full bg-gray-900 border border-gray-600 text-white rounded-xl px-4 py-3 mb-4 focus:outline-none focus:border-yellow-500 transition" placeholder="Например: услуга недоступна, технические проблемы..."></textarea>
                <button onclick="createRefund()" class="w-full bg-yellow-600 hover:bg-yellow-500 font-bold py-3 rounded-xl">Отправить запрос</button>
            </div>
        </div>

        <div id="buygb-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl">
                <div class="flex justify-between items-center mb-4">
                    <h3 class="text-xl font-bold">Докупить трафик</h3>
                    <button onclick="closeModals()" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <p class="text-sm text-gray-400 mb-3">Пакет добавится к остатку и переносится на следующий месяц, пока не израсходуется (тарифная квота обновляется отдельно). Учитывается весь трафик: 100% входящий + 100% исходящий.</p>
                <div id="buygb-presets" class="space-y-2 mb-3"></div>
                <label class="text-xs text-gray-400">Или своё количество, ГБ</label>
                <input id="buygb-amount" type="number" min="1" step="1" oninput="updateBuyGbTotal()" class="w-full bg-gray-900 border border-gray-600 text-white rounded-xl px-4 py-3 mb-2 focus:outline-none focus:border-emerald-500 transition" placeholder="напр. 15">
                <div id="buygb-total" class="text-sm text-gray-300 mb-2"></div>
                <div id="buygb-status" class="text-xs mb-2"></div>
                <button id="buygb-submit" onclick="confirmBuyGb()" class="w-full bg-emerald-600 hover:bg-emerald-500 font-bold py-3 rounded-xl">Купить</button>
            </div>
        </div>

        <div id="manage-device-modal" class="hidden fixed inset-x-0 bottom-0 z-50 p-4 pb-8 flex-col items-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl p-6 border border-gray-700 shadow-2xl overflow-y-auto" style="max-height:88vh;max-height:88dvh">
                <div class="flex justify-between items-start mb-6">
                    <div class="min-w-0">
                        <h3 class="text-xl font-bold">Настройки подписки</h3>
                        <div class="text-sm text-purple-300 mt-0.5 truncate"><i class="fa-solid fa-tags mr-1"></i>Тариф: <span id="manage-plan-name"></span></div>
                    </div>
                    <button onclick="closeModals()" class="text-gray-400 hover:text-white flex-shrink-0 ml-2"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <div class="mb-5 flex gap-2">
                    <input type="text" id="manage-name-input" placeholder="Название подписки (необязательно)" onkeydown="if(event.key==='Enter'){{event.preventDefault();saveDeviceName();}}" class="w-full bg-gray-900 border border-gray-600 text-white rounded-xl px-3 py-2 placeholder-gray-500">
                    <button onclick="saveDeviceName()" class="bg-blue-600 px-4 py-2 rounded-xl text-white"><i class="fa-solid fa-check"></i></button>
                </div>

                <button id="btn-resume-device" onclick="resumeCurrentDevice()" class="hidden w-full bg-green-600 hover:bg-green-500 text-white font-bold py-3 px-4 rounded-xl transition mb-3 text-left">
                    <i class="fa-solid fa-play mr-2"></i> Возобновить подписку <span id="resume-note" class="text-xs text-green-100/80 block mt-1 font-normal">Спишется плата за остаток дня</span>
                </button>

                <button id="btn-app-picker" onclick="openConnectionsModal()" class="w-full bg-green-600/20 border border-green-500/30 text-green-400 hover:bg-green-600/30 font-semibold py-3 px-4 rounded-xl transition mb-3 text-left">
                    <i class="fa-solid fa-qrcode mr-2"></i> Получить ссылку и QR-код
                    <span id="manage-conn-count" class="text-sm block mt-1 font-semibold tracking-wide text-gray-500"></span>
                    <span class="text-xs text-gray-400 block font-normal">Подключить ещё устройство</span>
                </button>

                <button onclick="updateDeviceKey()" class="w-full bg-amber-500/15 border border-amber-500/40 text-amber-300 hover:bg-amber-500/25 font-semibold py-3 px-4 rounded-xl transition mb-3 text-left">
                    <i class="fa-solid fa-arrows-rotate mr-2"></i> Обновить ключ <span class="text-xs text-amber-200/70 block mt-1 font-normal">Старый перестанет работать у всех по этой подписке</span>
                </button>

                <div id="manage-plan-block" class="mb-3 bg-gray-900/60 rounded-xl p-3 border border-gray-700">
                    <div class="flex justify-between items-center mb-2">
                        <div class="text-sm font-semibold"><i class="fa-solid fa-tags mr-1 text-purple-400"></i> Тариф</div>
                        <div id="current-plan-label" class="text-xs text-gray-400"></div>
                    </div>
                    <button onclick="openChangePlanModal()" class="w-full bg-purple-600/20 border border-purple-500/30 text-purple-300 hover:bg-purple-600/30 font-semibold py-2 px-3 rounded-xl transition text-sm">
                        <i class="fa-solid fa-tags mr-1"></i> Другие тарифы
                    </button>
                </div>

                <!-- Месячный (обход) тариф: изменить число пользователей → доплата разницы -->
                <div id="manage-users-block" class="hidden mb-3 bg-gray-900/60 rounded-xl p-3 border border-gray-700">
                    <!-- Прогресс по квоте трафика (учитывается 100% входящий + 100% исходящий) -->
                    <div id="quota-wrap" class="hidden mb-3">
                        <div class="flex justify-between items-center mb-1">
                            <div class="text-sm font-semibold"><i class="fa-solid fa-gauge-high mr-1 text-emerald-400"></i> Трафик за месяц</div>
                            <div id="quota-label" class="text-xs text-gray-400"></div>
                        </div>
                        <div class="w-full h-2.5 bg-gray-700 rounded-full overflow-hidden">
                            <div id="quota-bar" class="h-full rounded-full transition-all duration-500" style="width:0%"></div>
                        </div>
                    </div>
                    <div class="flex justify-between items-center mb-2">
                        <div class="text-sm font-semibold"><i class="fa-solid fa-mobile-screen-button mr-1 text-purple-400"></i> Устройства</div>
                        <div id="current-users-label" class="text-xs text-gray-400"></div>
                    </div>
                    <div class="flex items-baseline justify-between mb-1">
                        <div id="manage-users-value" class="text-base font-bold text-white"></div>
                        <div id="manage-users-tier" class="text-xs text-gray-400"></div>
                    </div>
                    <input type="range" id="manage-users-range" min="0" max="0" step="1" value="0"
                           oninput="onManageUsersChange()" onchange="onManageUsersChange()"
                           class="w-full accent-purple-500 cursor-pointer">
                    <div id="manage-users-ticks" class="flex justify-between text-[10px] text-gray-500 mt-0.5 mb-1"></div>
                    <p id="manage-users-hint" class="text-xs text-gray-400 mb-2"></p>
                    <button id="btn-change-users" onclick="changeDeviceUsers()" class="w-full bg-purple-600/20 border border-purple-500/30 text-purple-300 hover:bg-purple-600/30 font-semibold py-2 px-3 rounded-xl transition text-sm">
                        Изменить число устройств
                    </button>
                    <button id="btn-buy-gb" onclick="openBuyGb()" class="w-full mt-2 bg-emerald-600/20 border border-emerald-500/30 text-emerald-300 hover:bg-emerald-600/30 font-semibold py-2 px-3 rounded-xl transition text-sm">
                        ➕ Докупить трафик
                    </button>
                    <p id="buygb-quota-note" class="hidden text-xs text-gray-400 mt-2"></p>
                </div>

                <div class="mb-3 bg-gray-900/60 rounded-xl p-3 border border-gray-700">
                    <label class="flex items-center justify-between cursor-pointer">
                        <span class="text-sm font-semibold"><i class="fa-solid fa-rotate mr-1 text-purple-400"></i> Автопродление</span>
                        <input type="checkbox" id="autorenew-toggle" onchange="toggleAutoRenew()" class="w-5 h-5 accent-purple-500 cursor-pointer">
                    </label>
                    <div id="autorenew-note" class="text-xs text-gray-500 mt-1"></div>
                </div>

                <button id="btn-delete-device" onclick="deleteCurrentDevice()" class="w-full bg-red-600/20 text-red-400 font-semibold py-3 px-4 rounded-xl"><i class="fa-solid fa-trash-can mr-2"></i> Удалить подписку</button>
            </div>
        </div>

        <!-- Модалка «Сменить тариф» (для добавленного устройства) -->
        <div id="change-plan-modal" class="hidden fixed inset-0 z-[55] p-4 items-center justify-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl border border-gray-700 shadow-2xl flex flex-col" style="max-height:80vh">
                <div class="flex justify-between items-center p-5 pb-3">
                    <h3 class="text-lg font-bold">Сменить тариф</h3>
                    <button onclick="closeModalById('change-plan-modal')" class="text-gray-400 hover:text-white"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <div id="change-plan-cards" class="px-5 space-y-2 overflow-y-auto flex-1"></div>
                <div class="p-5 pt-3">
                    <input type="hidden" id="manage-plan-select">
                    <button id="btn-change-plan" onclick="changeDevicePlan()" class="w-full bg-purple-600 hover:bg-purple-500 text-white font-bold py-3 px-4 rounded-xl transition">
                        Сменить тариф
                    </button>
                </div>
            </div>
        </div>

        <!-- Модалка описания тарифа: фикс. размер, прокрутка (колесо/тач) -->
        <div id="plan-desc-modal" class="hidden fixed inset-0 z-[60] p-4 items-center justify-center">
            <div class="bg-gray-800 w-full max-w-md rounded-3xl border border-gray-700 shadow-2xl flex flex-col" style="max-height:75vh">
                <div class="flex justify-between items-center p-5 pb-3 border-b border-gray-700/60">
                    <h3 id="plan-desc-title" class="text-lg font-bold truncate pr-2"></h3>
                    <button onclick="closeModalById('plan-desc-modal')" class="text-gray-400 hover:text-white flex-shrink-0"><i class="fa-solid fa-xmark text-xl"></i></button>
                </div>
                <div id="plan-desc-body" class="p-5 pt-3 overflow-y-auto text-sm text-gray-200 leading-relaxed whitespace-pre-wrap"></div>
            </div>
        </div>

        <script>
            const CABINET_TOKEN = "{token}";
            const userBalance = {balance};
            const PRICE_PER_DEVICE = {price};
            // Sprint 4: флаг ставит билинг-cron при неудачном списании.
            // Когда true — на каждом устройстве показываем «Нехватка средств».
            const SUBSCRIPTION_STOPPED = {subscription_stopped_js};
            const DAILY_COST = {daily_cost};
            const MIN_TOPUP = {min_topup};
            // Методы оплаты (пусто → выбор не показываем, метод выберут на форме провайдера)
            const PAY_METHODS = {pay_methods_js};
            // Ряды кнопок считает бэкенд (payments.method_button_rows): 3 → 2+1,
            // 4 → 3+1. Узкий экран доложит перенос сам (flex-wrap + min-w).
            const PAY_ROWS = {pay_rows_js};
            let PAY_METHOD = (PAY_METHODS[0] || {{}}).id || '';
            function renderPayMethods() {{
                const box = document.getElementById('topup-methods');
                if (!box) return;
                if (!PAY_METHODS.length) {{ box.innerHTML = ''; box.classList.add('hidden'); return; }}
                box.classList.remove('hidden');
                // Ряды считает БЭКЕНД (payments.method_button_rows) — правило под тестом.
                const rows = (PAY_ROWS && PAY_ROWS.length) ? PAY_ROWS : [PAY_METHODS.length];
                let i = 0, html = '';
                rows.forEach(function(n) {{
                    if (i >= PAY_METHODS.length) return;
                    // Ряд из 1–2 кнопок = ШИРОКАЯ кнопка: лого слева от названия.
                    // Ряд из 3 = узкая: лого над названием (иначе текст не влезает).
                    const wide = n <= 2;
                    html += '<div class="flex flex-wrap gap-2">';
                    for (let k = 0; k < n && i < PAY_METHODS.length; k++, i++) {{
                        const m = PAY_METHODS[i];
                        const on = m.id === PAY_METHOD;
                        // Картинка способа (png/gif из админки) важнее эмодзи; нет ни
                        // того, ни другого — остаётся только название.
                        const icoCls = wide ? 'h-7 w-auto max-w-[56px]' : 'h-8 w-auto max-w-[64px]';
                        const ico = m.icon
                          ? '<img src="' + m.icon + '" alt="" loading="lazy" '
                            + 'class="' + icoCls + ' object-contain shrink-0 pointer-events-none">'
                          : (m.emoji
                              ? '<span class="' + (wide ? 'text-xl' : 'text-2xl') + ' leading-none shrink-0">'
                                + m.emoji + '</span>'
                              : '');
                        const shape = wide
                          ? 'flex-row items-center justify-start gap-2.5 px-3.5'
                          : 'flex-col items-center justify-center gap-1.5 px-2';
                        const label = wide
                          ? '<span class="truncate">' + m.title + '</span>'
                          : '<span class="truncate w-full text-center leading-tight">' + m.title + '</span>';
                        // id — в data-атрибут. Кавычки внутри кавычек тут уже схлопывались
                        // при рендере f-string → SyntaxError и ВЕСЬ скрипт ЛК не исполнялся
                        // (кнопка «Пополнить» молча умирала). Страж — tests/test_cabinet_js.py.
                        html += '<button type="button" data-pm="' + m.id + '" '
                          + 'onclick="setPayMethod(this.dataset.pm)" '
                          + 'class="flex-1 basis-0 min-w-[108px] min-h-[68px] py-2.5 rounded-[20px] '
                          + 'text-[13px] font-semibold border transition flex ' + shape + ' '
                          + (on ? 'bg-green-600 border-green-500 text-white shadow-lg shadow-green-900/30 ring-1 ring-green-400/40'
                                : 'bg-gray-900/80 border-gray-700 text-gray-300 hover:border-gray-500 hover:bg-gray-800/80') + '">'
                          + ico + label + '</button>';
                    }}
                    html += '</div>';
                }});
                box.innerHTML = html;
            }}
            function setPayMethod(id) {{ PAY_METHOD = id; renderPayMethods(); }}
            const MIN_REFUND = {min_refund};
            // Самостоятельный возврат может быть отключён (business_settings.
            // REFUND_ENABLED) — тогда прячем кнопку. Бекенд всё равно блокирует
            // POST /api/payment/refund_request, кнопка — только UX.
            const REFUND_ENABLED = {refund_enabled_js};
            if (!REFUND_ENABLED) {{
                const _rb = document.getElementById('btn-refund-open');
                if (_rb) _rb.style.display = 'none';
            }}
            const MAX_MAIN = {max_main};
            const MAX_TOPUP_NOW = {max_topup_now};
            const TOPUP_PRESETS = {topup_presets_json};
            const GB_PACKS = {gb_packs_json};          // пресеты докупки трафика (ГБ)
            const GB_PRICE = {gb_price_per_gb};          // ₽ за 1 ГБ
            const BALANCE_MAIN = {balance_main};
            const PLANS = {plans_json};
            let DEVICE_PLANS = {devices_meta_json};
            // Экран выбора приложения: раскладка по ОС (из core/apps.json) + мастер-флаг.
            const APP_OS_LAYOUT = {app_os_layout_json};
            const APP_PICKER_ENABLED = {app_picker_enabled_js};
            // Выбор ОС при добавлении устройства — рудимент (fp по UA запроса). False →
            // минуем шаг платформы (os='any', пикер покажет все приложения).
            const OS_PICKER_ENABLED = {os_picker_enabled_js};
            // APP_PICKER_ENABLED=false → прячем кнопку выбора приложения в
            // настройках устройства (полный откат к старому одиночному QR).
            // ВАЖНО: этот guard должен быть ПОСЛЕ объявления APP_PICKER_ENABLED —
            // иначе TDZ ReferenceError роняет весь скрипт кабинета (устройства
            // не рендерятся).
            if (!APP_PICKER_ENABLED) {{
                const _ap = document.getElementById('btn-app-picker');
                if (_ap) _ap.style.display = 'none';
            }}
            // Выбор ОС отключён → скрываем блок платформ, показываем «Продолжить» (os='any').
            if (!OS_PICKER_ENABLED) {{
                const _osb = document.getElementById('add-os-block');
                const _noosb = document.getElementById('add-noos-block');
                if (_osb) _osb.classList.add('hidden');
                if (_noosb) _noosb.classList.remove('hidden');
            }}
            let devices = {json.dumps(devices_list, ensure_ascii=False)};
            // Первый батч (100 записей всех типов) — уже в HTML. Дальше
            // догружается через /api/history?filter=X&offset=Y пачками по 100.
            {_TIME_JS}
            document.querySelectorAll("time[data-expiry]").forEach(el => el.textContent = ImperiaTime.format(el.dateTime,"date"));
            const _initialHistory = {json.dumps(history_list, ensure_ascii=False)};
            const historyCounts = {json.dumps(history_counts, ensure_ascii=False)};
            // Per-filter state для infinite scroll:
            //   items    — накопленные записи (в порядке новых сверху);
            //   offset   — сколько уже показали (для LIMIT/OFFSET на бэке);
            //   hasMore  — сервер сказал что есть ещё (true до первого «нет»);
            //   loaded   — обнулилась при первой попытке fetch/preload
            //             (защита от повторного preload первого батча).
            const historyState = {{
                transactions: {{items: [], offset: 0, hasMore: true,  loaded: false}},
                topups:       {{items: [], offset: 0, hasMore: true,  loaded: false}},
                actions:      {{items: [], offset: 0, hasMore: true,  loaded: false}},
            }};
            // Client-side split первого батча по типам: показываем сразу,
            // без спиннера, при открытии модалки. offset для каждого
            // фильтра выставляем на длину его отфильтрованной части — иначе
            // fetch «догрузки» задублирует те же записи. hasMore = true если
            // тотал по этому фильтру больше того, что попало в первый батч.
            (function _preloadHistoryFromInitial() {{
                _initialHistory.forEach(function(it) {{
                    if (it.type === 'income') {{ historyState.topups.items.push(it); }}
                    if (it.type === 'income' || it.type === 'expense') {{
                        historyState.transactions.items.push(it);
                    }}
                    if (it.type === 'action') {{ historyState.actions.items.push(it); }}
                }});
                ['transactions', 'topups', 'actions'].forEach(function(f) {{
                    const st = historyState[f];
                    st.offset = st.items.length;
                    st.hasMore = st.items.length < (historyCounts[f] || 0);
                    st.loaded = st.items.length > 0;
                }});
            }})();
            let currentHistoryFilter = 'transactions';
            let currentManageId = null;
            // Тиры сетки текущей подписки по возрастанию. Ползунок «Устройства»
            // ходит по ИНДЕКСАМ этого массива: сетка бывает непоследовательной
            // ({2,3,4,6}), и шаг «+1 устройство» по самому числу промахнулся бы.
            let _manageTiers = [];
            let QUOTA_MAP = {{}};  // device_id → {{used_gb, total_gb, percent}} для строк на карточках

            // XSS-защита для подстановок в innerHTML/template-strings. Имена устройств,
            // описания транзакций и прочие user-controlled поля рендерятся через esc().
            function esc(s) {{
                return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({{
                    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
                }}[c]));
            }}

            function planMetaFor(deviceId) {{
                return DEVICE_PLANS.find(m => m.id === deviceId) || null;
            }}

            function planById(id) {{
                return PLANS.find(p => p.id === id) || null;
            }}

            // Phase 5: минимальная цена месячного тарифа из сетки (для «от N₽/мес»).
            function _minTierPrice(p) {{
                const vals = Object.values(p.price_tiers || {{}}).map(Number).filter(v => !isNaN(v));
                return vals.length ? Math.min.apply(null, vals) : null;
            }}
            // Квота ГБ для тира N: per-тир override (quota_tiers) поверх общей
            // data_quota_gb. Зеркало bypass.tier_quota_gb. 0/нет → без лимита.
            function _tierGb(p, n) {{
                const q = (p.quota_tiers || {{}})[String(n)];
                const ov = parseFloat(q); if (Number.isFinite(ov) && ov > 0) return ov;
                const base = parseFloat(p.data_quota_gb); return Number.isFinite(base) ? base : 0;
            }}
            // Зеркало bypass.devices_label: тир = сколько УСТРОЙСТВ в подписке.
            function _devLabel(n) {{
                const k = Math.max(1, parseInt(n, 10) || 1);
                const w = (k % 10 === 1 && k % 100 !== 11) ? 'устройство'
                    : ((k % 10 >= 2 && k % 10 <= 4 && !(k % 100 >= 12 && k % 100 <= 14))
                        ? 'устройства' : 'устройств');
                return k + ' ' + w;
            }}
            function _tierOptionLabel(p, n) {{
                const gb = _tierGb(p, n);
                return _devLabel(n) + ' · ' + (gb > 0 ? (gb + ' ГБ') : 'без лимита');
            }}
            function _planPriceText(p) {{
                if (p.billing_period === 'month') {{
                    const m = _minTierPrice(p);
                    return (m != null) ? ('от ' + m.toFixed(0) + '₽/мес') : 'цена не задана';
                }}
                return p.price.toFixed(2) + '₽/день';
            }}
            // Компактная карточка тарифа: имя + цена + ОДНА строка описания
            // (truncate) + «Подробнее» (открывает модалку с полным описанием, не
            // выбирая карточку). Клик по самой карточке — выбор (fn). Так длинное
            // описание не раздувает карточку. accent: green (добавление) / purple (смена).
            function _planCardHtml(p, selected, fn, accent) {{
                accent = accent || 'green';
                const priceTxt = _planPriceText(p);
                const descLine = p.description
                    ? `<div class="text-[11px] text-gray-400 mt-0.5 truncate">${{esc(p.description)}}</div>` : '';
                const moreBtn = p.description
                    ? `<button type="button" onclick="event.stopPropagation();openPlanDescModal(${{p.id}})" class="text-[11px] text-blue-400 hover:text-blue-300 mt-1 underline underline-offset-2">Подробнее</button>` : '';
                const selCls = selected
                    ? `border-${{accent}}-500 bg-${{accent}}-500/10`
                    : 'border-gray-700 bg-gray-900/60 hover:border-gray-500';
                const priceCls = selected ? `text-${{accent}}-400` : 'text-gray-200';
                return `<div onclick="${{fn}}(${{p.id}})" class="cursor-pointer rounded-xl border px-3 py-2.5 transition ${{selCls}}">
                    <div class="flex items-center justify-between gap-2">
                        <span class="font-semibold text-sm">${{esc(p.name)}}</span>
                        <span class="text-sm font-bold ${{priceCls}} whitespace-nowrap">${{priceTxt}}</span>
                    </div>${{descLine}}${{moreBtn}}
                </div>`;
            }}
            // Модалка с полным описанием тарифа (прокрутка колесом/тачем).
            function openPlanDescModal(id) {{
                const p = planById(id);
                if (!p) return;
                document.getElementById('plan-desc-title').innerText = p.name;
                document.getElementById('plan-desc-body').innerText =
                    (p.description || '').trim() || 'Описание не задано.';
                openModal('plan-desc-modal');
            }}

            // ── ДОБАВЛЕНИЕ устройства: карточки тарифов ──
            // Подневные с ценой>0 + все месячные (у месячных price_per_day=0, цена
            // в сетке — фильтр по цене их бы спрятал). Выбор → скрытый #new-device-plan.
            function populateAddPlanCards() {{
                const box = document.getElementById('new-device-plan-cards');
                const hidden = document.getElementById('new-device-plan');
                if (!box || !hidden) return;
                const list = PLANS.filter(p => (p.billing_period === 'month') || p.price > 0);
                if (!list.length) {{
                    box.innerHTML = '<div class="text-xs text-gray-500 py-3 text-center">Нет доступных тарифов</div>';
                    hidden.value = ''; return;
                }}
                // Тариф по умолчанию НЕ выбираем — юзер обязан выбрать сам (как в боте).
                // Сбрасываем лишь невалидное значение (выбранный тариф исчез из списка);
                // пустое → ни одна карточка не подсвечена.
                if (hidden.value && !list.some(p => p.id === parseInt(hidden.value, 10))) {{
                    hidden.value = '';
                }}
                const selId = hidden.value ? parseInt(hidden.value, 10) : null;
                box.innerHTML = list.map(p => _planCardHtml(p, p.id === selId, 'selectAddPlan', 'green')).join('');
            }}
            function selectAddPlan(id) {{
                document.getElementById('new-device-plan').value = id;
                const _e = document.getElementById('add-plan-error');
                if (_e) _e.classList.add('hidden');   // выбрал тариф → прячем предупреждение
                populateAddPlanCards();
                onAddPlanChange();
            }}
            function onAddPlanChange() {{
                const el = document.getElementById('new-device-plan');
                const block = document.getElementById('monthly-users-block');
                const p = (el && el.value) ? planById(parseInt(el.value, 10)) : null;
                if (p && p.billing_period === 'month') {{
                    const usersSel = document.getElementById('new-device-users');
                    const tiers = Object.keys(p.price_tiers || {{}})
                        .map(Number).filter(n => !isNaN(n)).sort((a, b) => a - b);
                    usersSel.innerHTML = tiers
                        .map(n => `<option value="${{n}}">${{_tierOptionLabel(p, n)}}</option>`).join('');
                    block.classList.remove('hidden');
                    onAddUsersChange();
                }} else {{
                    block.classList.add('hidden');
                }}
            }}
            function onAddUsersChange() {{
                const el = document.getElementById('new-device-plan');
                const usersSel = document.getElementById('new-device-users');
                const hint = document.getElementById('monthly-price-hint');
                const p = (el && el.value) ? planById(parseInt(el.value, 10)) : null;
                if (!p || p.billing_period !== 'month' || !usersSel || !hint) return;
                const n = usersSel.value;
                const price = (p.price_tiers || {{}})[String(n)];
                hint.innerText = (price != null)
                    ? ('К оплате: ' + Number(price).toFixed(0) + '₽ / месяц') : '';
            }}

            // ── СМЕНА тарифа: отдельная модалка с карточками старших дневных тарифов ──
            let _changePlanCurId = null;
            function openChangePlanModal() {{
                if (currentManageId === null) return;
                const meta = planMetaFor(devices[currentManageId].id);
                _changePlanCurId = meta ? meta.plan_id : null;
                document.getElementById('manage-plan-select').value = '';
                populateManagePlanCards(_changePlanCurId);
                openModal('change-plan-modal');
            }}
            function populateManagePlanCards(currentPlanId) {{
                const box = document.getElementById('change-plan-cards');
                const hidden = document.getElementById('manage-plan-select');
                const btn = document.getElementById('btn-change-plan');
                if (!box || !hidden) return;
                const cur = planById(currentPlanId);
                const curPrice = cur ? cur.price : 0;
                const curBp = cur ? (cur.billing_period || 'day') : 'day';
                // СТАРШИЕ дневные тарифы (дороже текущего) + МЕСЯЧНЫЕ (переход с
                // подневного на месячный — та же ссылка, разовое списание за месяц).
                // Понижение дневного и смена между месячными тут не даём.
                const list = PLANS.filter(p => p.id !== currentPlanId && (
                    (p.billing_period !== 'month' && p.price > curPrice)
                    || (p.billing_period === 'month' && curBp !== 'month')));
                if (!list.length) {{
                    box.innerHTML = '<div class="text-xs text-gray-500 py-4 text-center">Нет доступных тарифов для перехода.<br>Понижение дневного тарифа недоступно (создайте новую подписку).</div>';
                    hidden.value = '';
                    if (btn) btn.classList.add('hidden');
                    return;
                }}
                if (btn) btn.classList.remove('hidden');
                if (!hidden.value || !list.some(p => p.id === parseInt(hidden.value, 10))) {{
                    hidden.value = list[0].id;
                }}
                const selId = parseInt(hidden.value, 10);
                box.innerHTML = list.map(p => _planCardHtml(p, p.id === selId, 'selectManagePlan', 'purple')).join('');
            }}
            function selectManagePlan(id) {{
                document.getElementById('manage-plan-select').value = id;
                populateManagePlanCards(_changePlanCurId);
            }}

            function openAddDeviceModal() {{
                document.getElementById('new-device-plan').value = '';
                populateAddPlanCards();
                onAddPlanChange();
                openModal('add-step1-modal');
            }}

            // ── Партнёрская вкладка (сейф + вывод USDT + перевод в ЛК) ──
            let PARTNER = null;
            async function openPartnerModal() {{
                openModal('partner-modal');
                document.getElementById('p-msg').textContent = 'Загрузка…';
                try {{
                    const r = await fetch('/api/partner/summary?token=' + encodeURIComponent(CABINET_TOKEN));
                    const j = await r.json();
                    if (j.status !== 'ok') {{ document.getElementById('p-msg').textContent = j.msg || 'Ошибка'; return; }}
                    PARTNER = j;
                    const s = j.summary;
                    document.getElementById('p-referrals').textContent = s.referrals;
                    // «Заморожено» с учётом долга (может быть в минусе, прозрачно).
                    var frozen = (s.frozen_rub != null) ? s.frozen_rub : s.pending_rub;
                    var pEl = document.getElementById('p-pending');
                    pEl.textContent = frozen.toFixed(2) + '₽';
                    pEl.className = 'text-lg font-bold ' + (frozen < 0 ? 'text-red-400' : 'text-amber-300');
                    document.getElementById('p-available').textContent = _trunc2(s.available_usdt);
                    document.getElementById('p-earned-rub').textContent = (s.earned_rub_total || 0).toFixed(2) + '₽';
                    document.getElementById('p-withdrawn').textContent = _trunc2(s.withdrawn_usdt || 0);
                    var hint = 'Замороженные ' + s.pending_rub.toFixed(2) + '₽ конвертируются в USDT через ' + s.convert_delay_days + ' дн. Вывод — вручную до ' + s.manual_eta_days + ' сут.';
                    if ((s.debt_rub || 0) > 0) {{
                        hint += ' Долг сервису ' + s.debt_rub.toFixed(2) + '₽ (возврат реферала после разморозки) спишется из будущих начислений.';
                    }}
                    document.getElementById('p-hint').textContent = hint;
                    const sel = document.getElementById('p-network');
                    sel.innerHTML = '';
                    (j.networks || []).forEach(function(n) {{
                        const o = document.createElement('option');
                        o.value = n.code;
                        o.textContent = n.code + ' · комиссия ' + n.commission + ' USDT';
                        sel.appendChild(o);
                    }});
                    partnerTab(PARTNER_TAB || 'accr');
                    document.getElementById('p-msg').textContent = '';
                    renderPartnerCodes(); partnerPreview(); partnerTransferPreview();
                }} catch(e) {{ document.getElementById('p-msg').textContent = 'Ошибка сети'; }}
            }}
            // ── История партнёрки: 3 вкладки + ЛЕНИВАЯ пагинация порциями + «Подробнее» ──
            // Грузим порциями через /api/partner/history (offset/limit), чтобы не
            // тянуть всё разом при плохом интернете/большом объёме. Локальное время браузера.
            let PARTNER_TAB = 'accr';
            let PARTNER_PAGE = {{ offset: 0, has_more: false, loading: false }};
            const PARTNER_PAGE_SIZE = 20;
            function _pStateBadge(st) {{
                return st === 'converted' ? '<span class="text-green-400">USDT</span>'
                     : (st === 'refund' || st === 'debt') ? '<span class="text-red-400">возврат</span>'
                     : (st === 'refunded' || st === 'voided') ? '<span class="text-gray-400">возвращён</span>'
                     : '<span class="text-amber-300">заморожено</span>';
            }}
            function _wdBadge(w) {{
                if (w.state === 'paid') return '<span class="text-green-400">' + (w.kind === 'internal' ? 'переведено' : 'выплачено') + '</span>';
                if (w.state === 'rejected') return '<span class="text-red-400">отклонено</span>';
                return '<span class="text-amber-300">в обработке</span>';
            }}
            function _usdtFmt(x) {{ return (x || 0).toFixed(6).replace(/0+$/,'').replace(/\\.$/,'') || '0'; }}
            function _pFilters() {{
                return {{
                    status: (document.getElementById('p-filter-status') || {{}}).value || 'all',
                    from: (document.getElementById('p-filter-from') || {{}}).value || '',
                    to: (document.getElementById('p-filter-to') || {{}}).value || '',
                }};
            }}
            function partnerResetFilters() {{
                var a = document.getElementById('p-filter-status'); if (a) a.value = 'all';
                var b = document.getElementById('p-filter-from'); if (b) b.value = '';
                var c = document.getElementById('p-filter-to'); if (c) c.value = '';
                partnerReloadHistory();
            }}
            function partnerTab(t) {{
                PARTNER_TAB = t;
                var on = 'px-2.5 py-1 rounded-lg bg-amber-600 text-white transition';
                var off = 'px-2.5 py-1 rounded-lg bg-gray-700 text-gray-300 hover:bg-gray-600 transition';
                var ids = {{accr: 'p-tab-accr', conv: 'p-tab-conv', wd: 'p-tab-wd'}};
                Object.keys(ids).forEach(function(k) {{
                    var el = document.getElementById(ids[k]);
                    if (el) el.className = (k === t) ? on : off;
                }});
                // Статус-фильтр имеет смысл только для «Начислений».
                var stSel = document.getElementById('p-filter-status');
                if (stSel) stSel.style.display = (t === 'accr') ? '' : 'none';
                partnerReloadHistory();
            }}
            // renderPartnerHistory — совместимость: полный сброс + первая порция.
            function renderPartnerHistory() {{ partnerReloadHistory(); }}
            function partnerReloadHistory() {{
                PARTNER_PAGE = {{ offset: 0, has_more: false, loading: false }};
                var hist = document.getElementById('p-history');
                if (hist) hist.innerHTML = '';
                partnerLoadMore();
            }}
            function _pRemoveEl(id) {{ var e = document.getElementById(id); if (e) e.remove(); }}
            // Строит DOM-строку истории по элементу текущей вкладки (местное время).
            function _pRowEl(it) {{
                var d = document.createElement('div');
                d.className = 'flex items-center gap-2 bg-gray-900/40 rounded-lg px-3 py-2 cursor-pointer hover:bg-gray-900/70 transition';
                if (PARTNER_TAB === 'conv') {{
                    // Показываем СКОНВЕРТИРОВАННОЕ (net = total_rub), а не gross-начисление:
                    // в USDT ушло именно net (то, что осталось после гашения прошлого долга).
                    d.innerHTML = '<div class="min-w-0 flex-1"><div class="flex justify-between gap-2">'
                                + '<span class="text-gray-400 text-xs truncate">' + ImperiaTime.format(it.converted_at) + ' · ' + it.count + ' трз</span>'
                                + '<span class="text-gray-200 whitespace-nowrap">' + it.total_rub.toFixed(2) + '₽ → <span class="text-green-400">' + _usdtFmt(it.total_usdt) + ' USDT</span></span></div></div>';
                    d.onclick = function() {{ showConvDetail(it); }};
                }} else if (PARTNER_TAB === 'wd') {{
                    d.innerHTML = '<div class="min-w-0 flex-1"><div class="flex justify-between gap-2">'
                                + '<span class="text-gray-300 truncate">' + it.network + ' · ' + ImperiaTime.format(it.created_at) + '</span>'
                                + '<span class="whitespace-nowrap">' + _usdtFmt(it.net_usdt) + ' USDT ' + _wdBadge(it) + '</span></div></div>';
                    d.onclick = function() {{ showWithdrawDetail(it); }};
                }} else {{
                    var out = (it.state === 'refund' || it.state === 'debt');
                    var icon = out ? '<i class="fa-solid fa-arrow-up text-red-400"></i>'
                                   : '<i class="fa-solid fa-arrow-down text-green-400"></i>';
                    // Начисление показываем как РЕАЛЬНО заработанное с реферала (earned_rub),
                    // а не net-после-долга. Возвраты (out) — по своей сумме (earned==amount).
                    var shown = (it.earned_rub != null) ? it.earned_rub : it.amount_rub;
                    var amt = (out ? '−' : '+') + Math.abs(shown).toFixed(2) + '₽';
                    var amtCls = out ? 'text-red-400'
                               : (it.state === 'refunded' || it.state === 'voided') ? 'text-gray-400'
                               : 'text-green-400';
                    var label = it.state === 'converted' ? 'сконвертировано'
                              : out ? 'возврат реферала'
                              : (it.state === 'refunded' || it.state === 'voided') ? 'начисление возвращено рефералом'
                              : 'ожидает конвертации';
                    d.innerHTML = '<span class="shrink-0 w-5 text-center">' + icon + '</span>'
                                + '<div class="min-w-0 flex-1">'
                                +   '<div class="flex justify-between gap-2"><span class="text-gray-200 truncate">' + it.who + '</span>'
                                +   '<span class="' + amtCls + ' whitespace-nowrap">' + amt + '</span></div>'
                                +   '<div class="text-[11px] text-gray-500">' + ImperiaTime.format(it.accrued_at) + ' · ' + label + '</div>'
                                + '</div>';
                    d.onclick = function() {{ showPartnerDetail(it); }};
                }}
                return d;
            }}
            async function partnerLoadMore() {{
                if (PARTNER_PAGE.loading) return;
                PARTNER_PAGE.loading = true;
                var hist = document.getElementById('p-history');
                if (!hist) {{ PARTNER_PAGE.loading = false; return; }}
                _pRemoveEl('p-more'); _pRemoveEl('p-empty');
                var loader = document.createElement('p');
                loader.id = 'p-loader';
                loader.className = 'text-gray-500 text-xs text-center py-1';
                loader.textContent = 'Загрузка…';
                hist.appendChild(loader);
                var f = _pFilters();
                try {{
                    var url = '/api/partner/history?' + ImperiaTime.query + '&token=' + encodeURIComponent(CABINET_TOKEN)
                        + '&tab=' + PARTNER_TAB + '&offset=' + PARTNER_PAGE.offset
                        + '&limit=' + PARTNER_PAGE_SIZE + '&status=' + encodeURIComponent(f.status)
                        + '&date_from=' + encodeURIComponent(f.from) + '&date_to=' + encodeURIComponent(f.to);
                    var r = await fetch(url);
                    var j = ImperiaTime.accept(await r.json());
                    _pRemoveEl('p-loader');
                    if (j.status !== 'ok') {{
                        var er = document.createElement('p'); er.id = 'p-empty';
                        er.className = 'text-red-400 text-xs'; er.textContent = j.msg || 'Ошибка';
                        hist.appendChild(er); PARTNER_PAGE.loading = false; return;
                    }}
                    var items = j.items || [];
                    items.forEach(function(it) {{ hist.appendChild(_pRowEl(it)); }});
                    PARTNER_PAGE.offset += items.length;
                    PARTNER_PAGE.has_more = !!j.has_more;
                    if (PARTNER_PAGE.offset === 0 && !items.length) {{
                        var em = document.createElement('p'); em.id = 'p-empty';
                        em.className = 'text-gray-500 text-xs';
                        em.textContent = PARTNER_TAB === 'conv' ? 'Конвертаций нет'
                                       : PARTNER_TAB === 'wd' ? 'Выводов нет' : 'Ничего не найдено';
                        hist.appendChild(em);
                    }} else if (PARTNER_PAGE.has_more) {{
                        var btn = document.createElement('button');
                        btn.id = 'p-more';
                        btn.className = 'w-full mt-1 py-1.5 rounded-lg bg-gray-700 hover:bg-gray-600 text-gray-200 text-xs transition';
                        btn.textContent = 'Показать ещё';
                        btn.onclick = partnerLoadMore;
                        hist.appendChild(btn);
                    }}
                }} catch(e) {{
                    _pRemoveEl('p-loader');
                    var er2 = document.createElement('p'); er2.id = 'p-empty';
                    er2.className = 'text-red-400 text-xs'; er2.textContent = 'Ошибка сети';
                    hist.appendChild(er2);
                }}
                PARTNER_PAGE.loading = false;
            }}
            function _pdRow(label, val) {{
                return '<div class="flex justify-between gap-3"><span class="text-gray-400">' + label +
                       '</span><span class="text-gray-100 text-right break-all">' + val + '</span></div>';
            }}
            function showPartnerDetail(h) {{
                var body = document.getElementById('pd-body');
                var isRefund = (h.state === 'refund' || h.state === 'debt');
                document.getElementById('pd-title').textContent =
                    (isRefund ? 'Возврат #' : 'Начисление #') + h.id;
                var html = '';
                html += _pdRow('Реферал', h.who);
                html += _pdRow('ID операции', '#' + h.id);
                html += _pdRow('Статус', _pStateBadge(h.state));
                if (isRefund) {{
                    html += _pdRow('Сумма возврата', Math.abs(h.amount_rub).toFixed(2) + '₽');
                    html += _pdRow('Дата', ImperiaTime.format(h.accrued_at));
                    html += '<div class="border-t border-gray-700 my-2"></div>';
                    html += '<p class="text-gray-400 text-xs">Реферал вернул платёж. Начисление по нему снято; если оно уже было сконвертировано в USDT, сумма вычтется из заморозки (уйдёт в минус) и покроется из будущих начислений.</p>';
                    body.innerHTML = html;
                    openModal('partner-detail-modal');
                    return;
                }}
                var earned = (h.earned_rub != null) ? h.earned_rub : h.amount_rub;
                html += _pdRow('Заработано с реферала', earned.toFixed(2) + '₽');
                // Если часть ушла на погашение прошлого возврата — показываем прозрачно.
                if (earned > h.amount_rub + 0.001) {{
                    html += _pdRow('Из них на прошлые возвраты', '−' + (earned - h.amount_rub).toFixed(2) + '₽');
                    html += _pdRow('К конвертации', h.amount_rub.toFixed(2) + '₽');
                }}
                html += _pdRow('Начислено', ImperiaTime.format(h.accrued_at));
                if (h.state === 'converted') {{
                    html += '<div class="border-t border-gray-700 my-2"></div>';
                    html += _pdRow('Сконвертировано', ImperiaTime.format(h.converted_at));
                    html += _pdRow('Курс', (h.rate ? h.rate.toFixed(2) : '—') + ' ₽/USDT');
                    html += _pdRow('Сумма в USDT', _usdtFmt(h.amount_usdt) + ' USDT');
                }} else if (h.state === 'refunded' || h.state === 'voided') {{
                    html += '<div class="border-t border-gray-700 my-2"></div>';
                    html += '<p class="text-gray-400 text-xs">Начисление возвращено рефералом (отдельной строкой возврата) — в USDT не конвертируется.</p>';
                }} else {{
                    var dd = (PARTNER && PARTNER.summary) ? PARTNER.summary.convert_delay_days : '';
                    html += '<div class="border-t border-gray-700 my-2"></div>';
                    html += '<p class="text-amber-300/90 text-xs">Заморожено: конвертируется в USDT через ' + dd + ' дн. после начисления (окно отката).</p>';
                }}
                body.innerHTML = html;
                openModal('partner-detail-modal');
            }}
            function showConvDetail(op) {{
                var body = document.getElementById('pd-body');
                document.getElementById('pd-title').textContent = 'Детали конвертации';
                var html = '';
                var gross = (op.total_gross_rub != null) ? op.total_gross_rub : op.total_rub;
                html += _pdRow('Дата операции', ImperiaTime.format(op.converted_at));
                html += _pdRow('Курс', (op.rate ? op.rate.toFixed(2) : '—') + ' ₽/USDT');
                html += _pdRow('Пришло (начислено)', gross.toFixed(2) + '₽');
                html += _pdRow('Сконвертировано', op.total_rub.toFixed(2) + '₽ → ' + _usdtFmt(op.total_usdt) + ' USDT');
                if (gross > op.total_rub + 0.001) {{
                    html += _pdRow('Разница (прошлые возвраты)', '−' + (gross - op.total_rub).toFixed(2) + '₽');
                }}
                html += _pdRow('Транзакций', String(op.count));
                html += '<div class="border-t border-gray-700 my-2"></div>';
                html += '<p class="text-gray-400 text-xs mb-1">Входящие транзакции</p>';
                (op.txns || []).forEach(function(t) {{
                    var g = (t.gross_rub != null) ? t.gross_rub : t.amount_rub;
                    var amtTxt = (g > t.amount_rub + 0.001)
                        ? (g.toFixed(2) + '₽ → ' + t.amount_rub.toFixed(2) + '₽')
                        : (t.amount_rub.toFixed(2) + '₽');
                    html += '<div class="bg-gray-900/50 rounded-lg px-3 py-1.5">'
                          + '<div class="flex justify-between gap-2"><span class="text-gray-300 truncate">' + t.who + '</span>'
                          + '<span class="text-gray-100 whitespace-nowrap">' + amtTxt + '</span></div>'
                          + '<div class="flex justify-between gap-2 text-[11px] text-gray-500"><span>#' + t.id + '</span><span>' + ImperiaTime.format(t.date,'date') + '</span></div></div>';
                }});
                body.innerHTML = html;
                openModal('partner-detail-modal');
            }}
            function showWithdrawDetail(w) {{
                var body = document.getElementById('pd-body');
                document.getElementById('pd-title').textContent =
                    (w.kind === 'internal' ? 'Перевод в ЛК #' : 'Вывод #') + w.id;
                var html = '';
                html += _pdRow('ID операции', '#' + w.id);
                html += _pdRow('Направление', w.network);
                html += _pdRow('Статус', _wdBadge(w));
                html += _pdRow('Списано с сейфа', _usdtFmt(w.gross_usdt) + ' USDT');
                if (w.kind !== 'internal') html += _pdRow('Комиссия сети', _usdtFmt(w.commission_usdt) + ' USDT');
                html += _pdRow('На руки', _usdtFmt(w.net_usdt) + ' USDT');
                html += _pdRow('Создано', ImperiaTime.format(w.created_at));
                if (w.paid_at) html += _pdRow(w.kind === 'internal' ? 'Переведено' : 'Выплачено', ImperiaTime.format(w.paid_at));
                if (w.address) html += _pdRow('Адрес', w.address);
                if (w.memo) html += _pdRow('memo / тег', w.memo);
                if (w.note) {{
                    html += '<div class="border-t border-gray-700 my-2"></div>';
                    html += '<p class="text-gray-400 text-xs">' + w.note + '</p>';
                }}
                body.innerHTML = html;
                openModal('partner-detail-modal');
            }}
            function _partnerNet() {{
                if (!PARTNER) return null;
                const code = document.getElementById('p-network').value;
                const net = (PARTNER.networks || []).find(function(n) {{ return n.code === code; }});
                return net || null;
            }}
            // 2 знака после запятой БЕЗ округления (срез), для USDT-сумм на экране.
            function _trunc2(x) {{ return (Math.floor((Number(x) || 0) * 100) / 100).toFixed(2); }}
            function _partnerAvail() {{ return (PARTNER && PARTNER.summary) ? (PARTNER.summary.available_usdt || 0) : 0; }}
            // «Макс» — вставить максимум доступного к списанию (полная точность, срез до 1e-6).
            function partnerSetMax() {{
                document.getElementById('p-amount').value = Math.floor(_partnerAvail() * 1e6) / 1e6;
                partnerPreview();
            }}
            function partnerPreview() {{
                const n = _partnerNet();
                if (!n) return;
                document.getElementById('p-memo').classList.toggle('hidden', !n.memo);
                const amt = parseFloat(document.getElementById('p-amount').value) || 0;
                const avail = _partnerAvail();
                const el = document.getElementById('p-withdraw-preview');
                const inp = document.getElementById('p-amount');
                const btn = document.getElementById('p-withdraw-btn');
                // Нельзя вывести больше доступного: красная рамка + блок кнопки.
                const over = amt > avail + 1e-9;
                inp.classList.toggle('border-red-500', over);
                inp.classList.toggle('border-gray-600', !over);
                if (btn) btn.disabled = over || amt <= 0;
                if (over) {{ el.innerHTML = '<span class="text-red-400">Больше доступного (' + _trunc2(avail) + ' USDT).</span>'; return; }}
                if (amt <= 0) {{ el.textContent = 'Комиссия ' + n.commission + ' USDT спишется из суммы.'; return; }}
                const netv = amt - n.commission;
                if (netv <= 0) {{ el.innerHTML = '<span class="text-red-400">Сумма меньше комиссии — на руки ничего.</span>'; return; }}
                el.innerHTML = 'К получению <b class="text-green-400">' + _trunc2(netv) + ' USDT</b> (комиссия ' + n.commission + ').';
            }}
            function partnerTransferPreview() {{
                const el = document.getElementById('p-transfer-preview');
                const amt = parseFloat(document.getElementById('p-transfer-amount').value) || 0;
                if (!PARTNER || !PARTNER.rate) {{ el.textContent = 'Курс временно недоступен.'; return; }}
                if (amt <= 0) {{ el.textContent = 'Зачислим на баланс ЛК по курсу ' + PARTNER.rate.toFixed(2) + ' ₽/USDT.'; return; }}
                const rub = Math.floor(amt * PARTNER.rate * 100) / 100;
                el.innerHTML = 'Зачислим <b class="text-green-400">' + rub.toFixed(2) + '₽</b> на баланс.';
            }}
            {_PARTNER_ADDR_JS}
            async function submitPartnerTransfer() {{
                const body = {{ token: CABINET_TOKEN, amount: parseFloat(document.getElementById('p-transfer-amount').value) || 0 }};
                document.getElementById('p-msg').textContent = '…';
                try {{
                    const r = await fetch('/api/partner/transfer', {{ method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify(body) }});
                    const j = await r.json();
                    if (j.status === 'ok') {{ alert(j.msg); window.location.reload(); }}
                    else {{ document.getElementById('p-msg').textContent = j.msg || 'Ошибка'; }}
                }} catch(e) {{ document.getElementById('p-msg').textContent = 'Ошибка сети'; }}
            }}
            function renderPartnerCodes() {{
                if (!PARTNER) return;
                const codes = PARTNER.codes || [];
                const max = PARTNER.max_codes || 0;
                document.getElementById('p-codes-cap').textContent = codes.length + ' / ' + max;
                document.getElementById('p-codes-hint').textContent =
                    'Активация кода даёт другу ' + (PARTNER.promo_days || 0) + ' дн. подписки и делает его вашим рефералом (10% с его пополнений).';
                const box = document.getElementById('p-codes');
                box.innerHTML = '';
                if (!codes.length) {{ box.innerHTML = '<p class="text-gray-500 text-xs">Кодов пока нет</p>'; }}
                codes.forEach(function(c) {{
                    const d = document.createElement('div');
                    d.className = 'flex items-center justify-between bg-gray-900/40 rounded-lg px-3 py-1.5';
                    d.innerHTML = '<span class="font-mono font-bold text-amber-300">' + c.code + '</span>'
                        + '<span class="flex items-center gap-2"><span class="text-gray-400 text-xs">' + c.uses + ' актив.</span>'
                        + '<button onclick="deletePartnerPromo(\\'' + c.code + '\\')" class="text-red-400 hover:text-red-300 text-xs">удалить</button></span>';
                    box.appendChild(d);
                }});
                const inp = document.getElementById('p-newcode');
                const full = codes.length >= max;
                inp.disabled = full;
                inp.placeholder = full ? ('Лимит ' + max + ' достигнут') : 'Свой код (A-Z, 0-9)';
            }}
            async function createPartnerPromo() {{
                const code = (document.getElementById('p-newcode').value || '').trim();
                if (!code) return;
                document.getElementById('p-msg').textContent = '…';
                try {{
                    const r = await fetch('/api/partner/create_code', {{ method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{token: CABINET_TOKEN, code: code}}) }});
                    const j = await r.json();
                    if (j.status === 'ok') {{ document.getElementById('p-newcode').value = ''; document.getElementById('p-msg').textContent = ''; openPartnerModal(); }}
                    else {{ document.getElementById('p-msg').textContent = j.msg || 'Ошибка'; }}
                }} catch(e) {{ document.getElementById('p-msg').textContent = 'Ошибка сети'; }}
            }}
            async function deletePartnerPromo(code) {{
                if (!(await uiConfirm('Удалить промокод ' + code + '?\\n\\nКто уже активировал — останется вашим рефералом.', {{okText: 'Удалить'}}))) return;
                try {{
                    const r = await fetch('/api/partner/delete_code', {{ method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{token: CABINET_TOKEN, code: code}}) }});
                    const j = await r.json();
                    if (j.status === 'ok') {{ openPartnerModal(); }}
                    else {{ document.getElementById('p-msg').textContent = j.msg || 'Ошибка'; }}
                }} catch(e) {{ document.getElementById('p-msg').textContent = 'Ошибка сети'; }}
            }}

            // Пробный доступ (sub_trial): выбор ОС → бесплатная подписка → app-picker.
            function openTrialModal() {{ if (!OS_PICKER_ENABLED) {{ grantTrial('any'); return; }} openModal('trial-os-modal'); }}
            async function grantTrial(os) {{
                closeModalById('trial-os-modal');
                document.getElementById('add-step2-modal').querySelector('h3').innerText = 'Генерируем ключи';
                document.getElementById('generated-key-display').innerHTML =
                    '<div class="py-4 text-blue-400"><span>Подключаемся к серверам</span>'
                    +'<span id="dots-anim" class="inline-block text-left align-top" style="width:9ch">.</span>'
                    +'<div class="text-xs text-gray-500 mt-1">Может занять некоторое время</div></div>';
                startDotsAnim();
                openModal('add-step2-modal');
                try {{
                    const r = await fetch('/api/trial/grant', {{ method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{token: CABINET_TOKEN, os: os}}) }});
                    const j = await r.json();
                    stopDotsAnim();
                    if (j.status === 'ok') {{
                        if (APP_PICKER_ENABLED) {{
                            closeModalById('add-step2-modal');
                            openAppPicker(j.device_id, os, true);
                            return;
                        }}
                        document.getElementById('add-step2-modal').querySelector('h3').innerText = 'Ваш ключ готов!';
                        document.getElementById('generated-key-display').innerText = j.key;
                    }} else {{
                        closeModalById('add-step2-modal');
                        alert(j.msg || 'Не удалось выдать пробный доступ');
                        window.location.reload();
                    }}
                }} catch(e) {{
                    stopDotsAnim();
                    closeModalById('add-step2-modal');
                    alert('Ошибка сети');
                }}
            }}

            function _renderQR(container, text) {{
                container.innerHTML = '';
                if (typeof QRCode === 'undefined') {{
                    container.innerHTML = '<div class="text-xs text-red-500">QR-библиотека не загрузилась</div>';
                    return;
                }}
                new QRCode(container, {{ text: text, width: 240, height: 240,
                                          colorDark: '#000000', colorLight: '#ffffff' }});
            }}

            // ── Экран выбора приложения (app-picker) ──
            // Наборы/бейджи — из APP_OS_LAYOUT (core/apps.json). По клику на
            // приложение дёргаем /api/applink → QR (qr_payload) + Скачать/Добавить.
            let currentAppPicker = {{ deviceId: null, os: null, fromAdd: false }};
            // Отложенное создание устройства: {{os,name,planId,userCount}} запоминается
            // при выборе платформы, устройство создаётся ПОСЛЕ выбора приложения +
            // подтверждения (selectApp → _confirmAndCreateDevice). null = нет отложенного.
            let _pendingAdd = null;
            let _addInFlight = false;   // гард от двойного создания (двойной тап по приложению)
            function appLayoutForOs(os) {{
                return APP_OS_LAYOUT[os] || APP_OS_LAYOUT['iOS'] || [];
            }}
            function openAppPicker(deviceId, os, fromAdd) {{
                currentAppPicker = {{ deviceId: deviceId, os: os, fromAdd: !!fromAdd }};
                const wrap = document.getElementById('app-picker-buttons');
                wrap.innerHTML = appLayoutForOs(os).map(a => {{
                    const badge = a.badge
                        ? `<span class="ml-2 text-[10px] bg-green-500/20 text-green-300 px-2 py-0.5 rounded-full uppercase tracking-wide">${{esc(a.badge)}}</span>`
                        : '';
                    return `<button onclick="selectApp('${{esc(a.app_id)}}')" class="w-full flex items-center justify-between bg-gray-900/60 hover:bg-gray-900 border border-gray-700 rounded-xl px-4 py-3 text-left transition"><span class="font-semibold">${{esc(a.title)}}</span>${{badge}}</button>`;
                }}).join('');
                document.getElementById('app-screen').classList.add('hidden');
                wrap.classList.remove('hidden');
                openModal('app-picker-modal');
            }}
            // Отложенное создание: подтверждение (тариф + сумма списания) → POST
            // /api/device/add. Возвращает device_id при успехе, иначе null (отмена /
            // нет баланса / ошибка). Квота — с сервера (pro-rata по времени сервера).
            async function _confirmAndCreateDevice() {{
                const p = _pendingAdd;
                if (!p || _addInFlight) return null;   // гард от двойного создания
                _addInFlight = true;
                try {{
                    let msg = 'Вы действительно хотите добавить новую подписку?';
                    try {{
                        const qr = await fetch('/api/device/add_quote?token=' + encodeURIComponent(CABINET_TOKEN)
                            + '&plan_id=' + encodeURIComponent(p.planId)
                            + '&user_count=' + encodeURIComponent(p.userCount || 1));
                        const q = await qr.json();
                        if (q && q.status === 'ok') {{
                            msg = 'Добавить новую подписку?\\n\\nТариф: ' + (q.plan_name || '—');
                            if (q.period === 'month') {{
                                const pr = (q.charge_now != null) ? (q.charge_now + '₽') : '—';
                                msg += '\\nЦена: ' + pr + ' за месяц'
                                    + (q.user_count ? ' (' + _devLabel(q.user_count) + ')' : '');
                                msg += q.deferred
                                    ? '\\nПодписка активируется при первом подключении (добавлении ссылки в приложение) — тогда и спишется.'
                                    : '\\nСейчас спишется: ' + pr;
                            }} else {{
                                msg += '\\nСписание: ' + (q.daily_cost != null ? q.daily_cost + '₽/день' : '—');
                                msg += q.deferred
                                    ? '\\nПодписка активируется при первом подключении (добавлении ссылки в приложение) — тогда спишется за остаток текущих суток.'
                                    : '\\nСейчас спишется за остаток суток: ' + (q.charge_now != null ? q.charge_now + '₽' : '0₽');
                            }}
                        }}
                    }} catch (e) {{}}
                    const ok = await uiConfirm(msg, {{okText: 'Добавить', okColor: 'bg-green-600 hover:bg-green-500'}});
                    if (!ok) return null;
                    // «Создаём…» на экране приложения, пока идёт создание.
                    document.getElementById('app-picker-buttons').classList.add('hidden');
                    document.getElementById('app-qr').innerHTML = '';
                    document.getElementById('app-link').innerText = 'Создаём устройство…';
                    document.getElementById('app-screen-actions').innerHTML = '';
                    document.getElementById('app-screen').classList.remove('hidden');
                    _resetAppDone();
                    try {{
                        const response = await fetch('/api/device/add', {{ method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{token: CABINET_TOKEN, os: p.os, name: p.name, plan_id: p.planId, user_count: p.userCount}}) }});
                        const result = await response.json();
                        if (result.status === 'ok') {{
                            currentAppPicker.deviceId = result.key.split('/').filter(Boolean).pop();
                            _pendingAdd = null;
                            return currentAppPicker.deviceId;
                        }} else if (result.status === 'insufficient_balance') {{
                            _pendingAdd = null;
                            closeModalById('app-picker-modal');
                            openTopupModal(result.needed);
                            return null;
                        }}
                        document.getElementById('app-link').innerText = result.msg || 'Не удалось создать устройство.';
                        return null;
                    }} catch (e) {{
                        document.getElementById('app-link').innerText = 'Ошибка сети';
                        return null;
                    }}
                }} finally {{
                    _addInFlight = false;
                }}
            }}
            async function selectApp(appId) {{
                const dev = currentAppPicker;
                // Отложенный режим (добавление нового устройства): устройства ещё нет —
                // подтверждаем (тариф + сумма списания) и создаём ПОД выбранное приложение.
                if (!dev.deviceId) {{
                    if (!_pendingAdd) return;
                    const created = await _confirmAndCreateDevice();
                    if (!created) return;    // отменили / нет баланса / ошибка — остаёмся
                    // dev === currentAppPicker (один объект) → dev.deviceId уже проставлен.
                }}
                document.getElementById('app-picker-buttons').classList.add('hidden');
                document.getElementById('app-qr').innerHTML = '';
                document.getElementById('app-link').innerText = 'Готовим ссылку…';
                document.getElementById('app-screen-actions').innerHTML = '';
                document.getElementById('app-screen').classList.remove('hidden');
                _resetAppDone();
                try {{
                    const r = await fetch('/api/applink?device_id=' + encodeURIComponent(dev.deviceId)
                        + '&app_id=' + encodeURIComponent(appId)
                        + '&token=' + encodeURIComponent(CABINET_TOKEN));
                    const j = await r.json();
                    if (j.status !== 'ok') {{ document.getElementById('app-link').innerText = j.msg || 'Ошибка'; return; }}
                    // Серверный QR высокого разрешения (~2K, планка коррекции по приложению),
                    // как на /connect. Fallback на клиентский qrcodejs, если сервер не отдал.
                    if (j.qr_data_uri) {{
                        document.getElementById('app-qr').innerHTML =
                            '<img src="' + j.qr_data_uri + '" alt="QR" onload="_scrollAppToActions()" class="mx-auto rounded-xl bg-white p-3 w-full max-w-[440px] h-auto">';
                    }} else {{
                        _renderQR(document.getElementById('app-qr'), j.qr_payload);
                    }}
                    document.getElementById('app-link').innerText = j.qr_payload;
                    // Скачать — кнопка «Скачать» раскрывает СПИСОК (как раньше).
                    // Пункт с 1 вариантом → прямая ссылка с подписью/иконкой ВАРИАНТА
                    // (App Store / dmg (Mac) / Google Play / Android (apk) / Windows);
                    // с 2+ (iOS/Mac, Android) → модалка выбора по центру ЭКРАНА.
                    const groups = Array.isArray(j.groups) ? j.groups : [];
                    _DL_GROUPS = groups;
                    let html = '';
                    if (groups.length) {{
                        const rowcls = 'w-full flex items-center gap-2.5 bg-gray-900/80 hover:bg-gray-900 border border-gray-700 rounded-xl px-4 py-2.5 text-sm text-white no-underline';
                        const list = groups.map((g, gi) => {{
                            const opts = g.options || [];
                            if (opts.length === 1) {{
                                const o = opts[0];
                                return `<a href="${{esc(o.url)}}" target="_blank" rel="noopener" class="${{rowcls}}"><i class="${{esc(o.icon || 'fa-solid fa-download')}} w-5 text-center text-gray-300"></i><span>${{esc(o.label)}}</span></a>`;
                            }}
                            return `<button type="button" onclick="openDlChoice(${{gi}})" class="${{rowcls}}"><i class="${{esc(g.icon || 'fa-solid fa-download')}} w-5 text-center text-gray-300"></i><span class="flex-1 text-left">${{esc(g.label)}}</span><i class="fa-solid fa-chevron-right text-xs text-gray-500"></i></button>`;
                        }}).join('');
                        html += `<button type="button" onclick="toggleAppStores()" class="w-full bg-gray-700 hover:bg-gray-600 text-white font-semibold py-2.5 rounded-xl text-sm flex items-center justify-center gap-1.5"><i class="fa-solid fa-download"></i><span>Скачать</span><i id="app-stores-chev" class="fa-solid fa-chevron-down text-xs opacity-70 transition-transform"></i></button>`;
                        html += `<div id="app-stores-list" class="hidden flex flex-col gap-1.5 mt-1.5">${{list}}</div>`;
                    }} else if (j.store_url) {{
                        html += `<a href="${{esc(j.store_url)}}" target="_blank" rel="noopener" class="block text-center bg-gray-700 hover:bg-gray-600 text-white font-semibold py-2.5 rounded-xl text-sm"><i class="fa-solid fa-download mr-1"></i> Скачать</a>`;
                    }}
                    if (j.deeplink) {{
                        // target=_blank — чтобы вкладка кабинета не уходила на кастомную
                        // схему; onclick делает «Готово» кликабельным.
                        html += `<a href="${{esc(j.add_url)}}" target="_blank" rel="noopener" onclick="_enableAppDone()" class="block text-center bg-blue-600 hover:bg-blue-500 text-white font-semibold py-2.5 rounded-xl text-sm"><i class="fa-solid fa-plus mr-1"></i> Добавить в приложение</a>`;
                    }}
                    // «Скопировать ссылку» — всегда; копирует и активирует «Готово».
                    html += `<button onclick="copyAppLink()" class="w-full bg-gray-700 hover:bg-gray-600 text-white font-semibold py-2.5 rounded-xl text-sm"><i class="fa-regular fa-copy mr-1"></i> <span id="app-copy-label">Скопировать ссылку</span></button>`;
                    document.getElementById('app-screen-actions').innerHTML = html;
                    _scrollAppToActions();   // по умолчанию показываем кнопки (QR — скроллом вверх)
                }} catch (e) {{
                    document.getElementById('app-link').innerText = 'Ошибка сети';
                }}
            }}
            // Экран приложения по умолчанию показывает кнопки действий
            // («Скачать»/«Добавить в приложение»/«Готово»), а объёмный QR
            // остаётся выше и доступен прокруткой вверх. Скроллим контейнер
            // модалки к низу (кнопки — внизу, QR — сверху). Повторяется на
            // onload QR-картинки (её высота известна только после декода).
            function _scrollAppToActions() {{
                const sc = document.getElementById('app-screen');
                const box = sc ? sc.closest('.overflow-y-auto') : null;
                if (box) box.scrollTop = box.scrollHeight;
            }}
            // Кнопка «Скачать» раскрывает список приложений под ней.
            function toggleAppStores() {{
                const box = document.getElementById('app-stores-list');
                const chev = document.getElementById('app-stores-chev');
                if (!box) return;
                const opened = !box.classList.toggle('hidden');
                if (chev) chev.classList.toggle('rotate-180', opened);
                if (opened) _scrollAppToActions();
            }}
            // Скачивание: группа с 2+ вариантами (iOS/Mac → App Store|dmg, Android →
            // Google Play|APK) → ОТДЕЛЬНАЯ модалка по центру ЭКРАНА, поверх экрана
            // приложения (своя, НЕ openModal — иначе прячется под app-модалкой).
            let _DL_GROUPS = [];
            function openDlChoice(gi) {{
                const g = _DL_GROUPS[gi];
                if (!g || !(g.options || []).length) return;
                const title = document.getElementById('dl-choice-title');
                const body = document.getElementById('dl-choice-body');
                if (title) title.innerText = g.label || 'Скачать';
                if (body) body.innerHTML = (g.options || []).map(o =>
                    `<a href="${{esc(o.url)}}" target="_blank" rel="noopener" class="flex items-center gap-2.5 bg-gray-900/80 hover:bg-gray-900 border border-gray-700 rounded-xl px-4 py-3 text-sm text-white no-underline"><i class="${{esc(o.icon || 'fa-solid fa-download')}} w-5 text-center text-gray-300"></i><span>${{esc(o.label)}}</span></a>`
                ).join('');
                const m = document.getElementById('dl-choice-modal');
                if (m) m.classList.remove('hidden');
            }}
            function closeDlChoice() {{
                const m = document.getElementById('dl-choice-modal');
                if (m) m.classList.add('hidden');
            }}
            function appPickerBack() {{
                document.getElementById('app-screen').classList.add('hidden');
                document.getElementById('app-picker-buttons').classList.remove('hidden');
                const box = document.getElementById('app-picker-buttons').closest('.overflow-y-auto');
                if (box) box.scrollTop = 0;   // список приложений — с начала
                _resetAppDone();
            }}
            function copyAppLink() {{
                const t = document.getElementById('app-link').innerText;
                try {{ navigator.clipboard.writeText(t); }} catch (e) {{}}
                const lbl = document.getElementById('app-copy-label');
                if (lbl) lbl.innerText = '✓ Скопировано';
                _enableAppDone();
            }}
            // «Готово» на экране приложения: disabled до тех пор пока юзер не
            // нажал «Добавить» или «Скопировать»; затем активна и закрывает модалку.
            function _resetAppDone() {{
                const b = document.getElementById('app-done-btn');
                if (!b) return;
                b.disabled = true;
                b.className = 'w-full bg-gray-600 text-gray-400 font-semibold py-2.5 rounded-xl text-sm cursor-not-allowed mb-2';
            }}
            function _enableAppDone() {{
                const b = document.getElementById('app-done-btn');
                if (!b) return;
                b.disabled = false;
                b.className = 'w-full bg-green-600 hover:bg-green-500 text-white font-semibold py-2.5 rounded-xl text-sm mb-2';
            }}
            function closeAppPicker() {{
                const fromAdd = currentAppPicker && currentAppPicker.fromAdd;
                // closeModals() прячет и backdrop, и модалку (closeModalById
                // оставил бы висеть тёмный оверлей).
                closeModals();
                // После добавления устройства список ЛК ещё не содержит новое —
                // обновляем страницу при закрытии picker'а из add-флоу.
                if (fromAdd) window.location.reload();
            }}
            // ── «Подключение устройств»: экран подключённых приложений/устройств ──
            // Храним устройство, по которому открыт экран (для «Добавить ещё» и действий).
            let _connDevice = null;
            function openConnectionsModal() {{
                if (currentManageId === null) return;
                const d = devices[currentManageId];
                _connDevice = {{ id: d.id, os: d.os }};
                closeModalById('manage-device-modal');
                switchConnTab('devices');
                openModal('connections-modal');
                loadConnections();
            }}
            // Счётчик слотов на кнопке «Получить ссылку и QR-код» в карточке подписки.
            async function _loadManageConnCount(deviceId) {{
                const el = document.getElementById('manage-conn-count');
                if (!el) return;
                el.textContent = '';
                el.classList.remove('text-green-400');
                el.classList.add('text-gray-500');
                try {{
                    const r = await fetch('/api/device/connections?token=' + encodeURIComponent(CABINET_TOKEN)
                        + '&device_id=' + encodeURIComponent(deviceId));
                    const j = await r.json();
                    if (j.status === 'ok' && currentManageId !== null
                        && devices[currentManageId] && devices[currentManageId].id === deviceId) {{
                        el.textContent = 'Подключено ' + j.used + ' из ' + j.cap
                            + (j.free > 0 ? ' · свободно ' + j.free : '')
                            + ((j.blocks && j.blocks.length) ? ' · заблокировано ' + j.blocks.length : '');
                        // Есть куда подключить → цвет заголовка кнопки; мест нет → тускло.
                        el.classList.toggle('text-green-400', j.free > 0);
                        el.classList.toggle('text-gray-500', !(j.free > 0));
                    }}
                }} catch (e) {{ /* оставляем дефолтный текст */ }}
            }}
            function switchConnTab(tab) {{
                const dOn = tab !== 'blocks';
                document.getElementById('conn-pane-devices').classList.toggle('hidden', !dOn);
                document.getElementById('conn-pane-blocks').classList.toggle('hidden', dOn);
                const base = 'flex-1 py-2 px-3 rounded-lg text-sm font-semibold transition ';
                document.getElementById('conn-tab-devices').className = base + (dOn ? 'bg-gray-700 text-white' : 'text-gray-400 hover:text-white');
                document.getElementById('conn-tab-blocks').className = base + (!dOn ? 'bg-gray-700 text-white' : 'text-gray-400 hover:text-white');
            }}
            function _connDate(iso) {{
                return ImperiaTime.format(iso);
            }}
            function _ruPlural(n, forms) {{
                n = Math.abs(n) % 100; const n1 = n % 10;
                if (n >= 11 && n <= 14) return forms[2];
                if (n1 === 1) return forms[0];
                if (n1 >= 2 && n1 <= 4) return forms[1];
                return forms[2];
            }}
            // «Активность»: относительное время (та же логика, что hwid_connections.humanize_since).
            function _connRelative(iso) {{
                if (!iso) return '—';
                let secs;
                try {{ secs = (Date.now() - new Date(iso).getTime()) / 1000; }} catch (e) {{ return '—'; }}
                if (isNaN(secs)) return '—';
                secs = Math.max(0, secs);
                if (secs < 60) return 'меньше минуты назад';
                const mins = Math.floor(secs / 60);
                if (mins < 60) return mins + ' ' + _ruPlural(mins, ['минуту', 'минуты', 'минут']) + ' назад';
                const hours = Math.floor(secs / 3600);
                if (hours < 24) return hours + ' ' + _ruPlural(hours, ['час', 'часа', 'часов']) + ' назад';
                const days = Math.floor(secs / 86400);
                if (days < 30) return days + ' ' + _ruPlural(days, ['день', 'дня', 'дней']) + ' назад';
                return _connDate(iso);
            }}
            // Заголовок = модель (или имя приложения). HWID юзеру НЕ показываем.
            function _connTitle(it) {{
                return it.device_model || it.app_name || 'Устройство';
            }}
            // Подзаголовок: «приложение версия · ОС версия-ОС». Если модели нет —
            // заголовок уже показывает приложение, поэтому дублируем только версию.
            function _connSubtitle(it) {{
                const parts = [];
                if (it.device_model) {{
                    const app = [it.app_name, it.app_version].filter(Boolean).join(' ');
                    if (app) parts.push(app);
                }} else if (it.app_version) {{
                    parts.push('v' + it.app_version);
                }}
                const os = [it.device_os, it.os_version].filter(Boolean).join(' ');
                if (os) parts.push(os);
                return parts.join(' · ');
            }}
            function _connCardHtml(it, i, cooldownH) {{
                const sub = _connSubtitle(it);
                const coolTxt = (cooldownH && cooldownH !== 1)
                    ? ('блок на ' + cooldownH + ' ч') : 'блок на час';
                return `<div class="bg-gray-900/60 border border-gray-700 rounded-xl p-3">
                    <div class="flex justify-between items-start gap-2">
                        <div class="min-w-0">
                            <div class="font-semibold text-sm break-words">${{esc(_connTitle(it))}}</div>
                            ${{sub ? `<div class="text-[11px] text-gray-400 mt-0.5 break-words">${{esc(sub)}}</div>` : ''}}
                        </div>
                        <button onclick="toggleConnMenu(${{i}})" class="text-gray-400 hover:text-white flex-shrink-0 px-2 -mr-1 -mt-0.5"><i class="fa-solid fa-ellipsis-vertical"></i></button>
                    </div>
                    <div class="mt-2 space-y-0.5 text-[11px] text-gray-400">
                        <div><i class="fa-solid fa-plus w-3.5 mr-1"></i>Добавлено: ${{esc(_connDate(it.added_at))}}</div>
                        <div><i class="fa-solid fa-bolt w-3.5 mr-1"></i>Активность: ${{esc(_connRelative(it.last_seen))}}</div>
                    </div>
                    <div id="conn-menu-${{i}}" class="hidden mt-2 grid gap-2">
                        <button onclick="connAction('${{esc(it.hwid)}}', false, ${{i}})" class="w-full bg-amber-500/15 border border-amber-500/40 text-amber-300 hover:bg-amber-500/25 font-semibold py-2 px-3 rounded-xl text-sm text-left"><i class="fa-solid fa-trash-can mr-2"></i>Удалить <span class="text-xs text-amber-200/70 font-normal">— освободить слот (${{coolTxt}})</span></button>
                        <button onclick="connAction('${{esc(it.hwid)}}', true, ${{i}})" class="w-full bg-red-600/20 border border-red-500/40 text-red-400 hover:bg-red-600/30 font-semibold py-2 px-3 rounded-xl text-sm text-left"><i class="fa-solid fa-ban mr-2"></i>Заблокировать <span class="text-xs text-red-300/70 font-normal">— навсегда для этого устройства</span></button>
                    </div>
                </div>`;
            }}
            function _blockCardHtml(b) {{
                const sub = _connSubtitle(b);
                const isPerm = b.kind === 'permanent';
                const badge = isPerm
                    ? '<span class="text-[11px] text-red-300"><i class="fa-solid fa-ban mr-1"></i>Заблокировано навсегда</span>'
                    : `<span class="text-[11px] text-amber-300"><i class="fa-regular fa-clock mr-1"></i>Временно · до ${{esc(_connDate(b.blocked_until))}}</span>`;
                const btnLabel = isPerm ? 'Разблокировать' : 'Разрешить сейчас';
                return `<div class="bg-gray-900/60 border border-gray-700 rounded-xl p-3">
                    <div class="font-semibold text-sm break-words">${{esc(_connTitle(b))}}</div>
                    ${{sub ? `<div class="text-[11px] text-gray-400 mt-0.5 break-words">${{esc(sub)}}</div>` : ''}}
                    <div class="mt-1">${{badge}}</div>
                    <button onclick="unblockConn('${{esc(b.hwid)}}')" class="w-full mt-2 bg-gray-700 hover:bg-gray-600 text-white font-semibold py-2 px-3 rounded-xl text-sm"><i class="fa-solid fa-unlock mr-2"></i>${{btnLabel}}</button>
                </div>`;
            }}
            function toggleConnMenu(i) {{
                const el = document.getElementById('conn-menu-' + i);
                if (!el) return;
                const wasHidden = el.classList.contains('hidden');
                // одно меню за раз
                document.querySelectorAll('[id^="conn-menu-"]').forEach(m => m.classList.add('hidden'));
                if (wasHidden) el.classList.remove('hidden');
            }}
            async function loadConnections() {{
                if (!_connDevice) return;
                const list = document.getElementById('connections-list');
                const blist = document.getElementById('blocks-list');
                const slots = document.getElementById('conn-slots');
                const addBtn = document.getElementById('btn-add-another');
                const addLbl = document.getElementById('btn-add-another-label');
                const fullNote = document.getElementById('conn-full-note');
                const notEnf = document.getElementById('conn-not-enforced');
                list.innerHTML = '<div class="text-sm text-gray-500 text-center py-4">Загрузка…</div>';
                addBtn.classList.add('hidden');
                fullNote.classList.add('hidden');
                notEnf.classList.add('hidden');
                slots.textContent = '';
                try {{
                    const r = await fetch('/api/device/connections?token=' + encodeURIComponent(CABINET_TOKEN)
                        + '&device_id=' + encodeURIComponent(_connDevice.id));
                    const j = await r.json();
                    if (j.status !== 'ok') {{
                        list.innerHTML = `<div class="text-sm text-red-400 text-center py-4">${{esc(j.msg || 'Ошибка')}}</div>`;
                        return;
                    }}
                    const blocks = j.blocks || [];
                    document.getElementById('conn-tab-devices-n').textContent = j.cap ? (j.used + '/' + j.cap) : '';
                    document.getElementById('conn-tab-blocks-n').textContent = blocks.length ? blocks.length : '';
                    // Вкладка «Устройства»
                    slots.textContent = 'Подключено: ' + j.used + ' из ' + j.cap
                        + (j.free > 0 ? ' · свободно ' + j.free : '');
                    if (!j.hwid_enforced) notEnf.classList.remove('hidden');
                    list.innerHTML = j.items.length
                        ? j.items.map((it, i) => _connCardHtml(it, i, j.cooldown_h)).join('')
                        : '<div class="text-sm text-gray-500 text-center py-4">Пока нет подключённых приложений. Нажмите кнопку ниже, чтобы получить ссылку и QR-код.</div>';
                    if (j.free > 0) {{
                        addLbl.textContent = j.used > 0
                            ? 'Подключить ещё одно устройство'
                            : 'Получить ссылку и QR-код';
                        addBtn.classList.remove('hidden');
                    }} else {{
                        fullNote.classList.remove('hidden');
                    }}
                    // Вкладка «Блокировки»
                    blist.innerHTML = blocks.length
                        ? blocks.map(b => _blockCardHtml(b)).join('')
                        : '<div class="text-sm text-gray-500 text-center py-6"><i class="fa-solid fa-ban text-2xl block mb-2 opacity-40"></i>Нет заблокированных устройств.<br>Если заблокировать устройство, оно появится здесь.</div>';
                }} catch (e) {{
                    list.innerHTML = '<div class="text-sm text-red-400 text-center py-4">Ошибка сети</div>';
                }}
            }}
            async function connAction(hwid, permanent, i) {{
                const menu = document.getElementById('conn-menu-' + i);
                if (menu) menu.classList.add('hidden');
                const what = permanent
                    ? 'Заблокировать это подключение навсегда? Этот ключ больше никогда не сможет подключить это устройство.'
                    : 'Удалить это подключение? Слот освободится, а это приложение не сможет переподключиться какое-то время — чтобы вы успели привязать другое.';
                const ok = await uiConfirm(what, permanent
                    ? {{okText: 'Заблокировать', okColor: 'bg-red-600 hover:bg-red-500', danger: true}}
                    : {{okText: 'Удалить', okColor: 'bg-amber-600 hover:bg-amber-500'}});
                if (!ok) return;
                try {{
                    const r = await fetch('/api/device/connection/' + (permanent ? 'block' : 'delete'), {{
                        method: 'POST', headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{token: CABINET_TOKEN, device_id: _connDevice.id, hwid: hwid}}),
                    }});
                    const j = await r.json();
                    if (j.status !== 'ok') {{ alert(j.msg || 'Не удалось выполнить действие.'); return; }}
                    loadConnections();   // обновляем обе вкладки
                }} catch (e) {{
                    alert('Ошибка сети');
                }}
            }}
            async function unblockConn(hwid) {{
                const ok = await uiConfirm('Разблокировать это устройство? Оно снова сможет подключиться по этому ключу.',
                    {{okText: 'Разблокировать', okColor: 'bg-green-600 hover:bg-green-500'}});
                if (!ok) return;
                try {{
                    const r = await fetch('/api/device/connection/unblock', {{
                        method: 'POST', headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{token: CABINET_TOKEN, device_id: _connDevice.id, hwid: hwid}}),
                    }});
                    const j = await r.json();
                    if (j.status !== 'ok') {{ alert(j.msg || 'Не удалось.'); return; }}
                    loadConnections();
                }} catch (e) {{
                    alert('Ошибка сети');
                }}
            }}
            function addAnotherApp() {{
                if (!_connDevice) return;
                closeModalById('connections-modal');
                openAppPicker(_connDevice.id, _connDevice.os, false);
            }}

            // Sprint 3.B.fix6: dropdown в шапке
            function toggleSettingsMenu(e) {{
                e.stopPropagation();
                document.getElementById('settings-menu').classList.toggle('hidden');
            }}
            document.addEventListener('click', function(e) {{
                const menu = document.getElementById('settings-menu');
                const btn = document.getElementById('settings-btn');
                if (menu && !menu.contains(e.target) && !btn.contains(e.target)) {{
                    menu.classList.add('hidden');
                }}
                const dd = document.getElementById('notif-dropdown');
                const nbtn = document.getElementById('notif-btn');
                if (dd && !dd.contains(e.target) && nbtn && !nbtn.contains(e.target)) {{
                    dd.classList.add('hidden');
                }}
            }});

            // ── П.6-5: публичные ads-баннеры (тот же скрипт что в _DOC_PAGE_BASE).
            // Тут мы не можем импортировать код из landing'а, поэтому дублирую
            // логику — небольшая цена за то что HTML-темплейты живут раздельно. ──
            (function() {{
              function _esc(s) {{
                return (s || '').replace(/[&<>"']/g, function(c) {{
                  return {{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c];
                }});
              }}
              function _dismissedSet() {{
                try {{
                  var raw = localStorage.getItem('siha_dismissed_ads');
                  var arr = raw ? JSON.parse(raw) : [];
                  return new Set(Array.isArray(arr) ? arr.map(function(x){{return +x;}}) : []);
                }} catch (e) {{ return new Set(); }}
              }}
              function _persistDismiss(id) {{
                try {{
                  var s = _dismissedSet(); s.add(+id);
                  localStorage.setItem('siha_dismissed_ads', JSON.stringify(Array.from(s)));
                }} catch (e) {{}}
              }}
              function _renderAds(items) {{
                var strip = document.getElementById('siha-ads-strip');
                if (!strip) return;
                if (!items.length) {{ strip.classList.add('hidden'); strip.innerHTML=''; return; }}
                strip.classList.remove('hidden');
                strip.innerHTML = items.map(function(it) {{
                  return '<div data-ad="' + it.id + '" class="bg-gradient-to-r from-purple-600/95 to-pink-600/95 border-b border-purple-400/40 text-white">'
                       + '<div class="max-w-md mx-auto px-4 py-2 flex items-start gap-3">'
                       +   '<i class="fa-solid fa-bullhorn mt-0.5 text-white/90 text-sm"></i>'
                       +   '<div class="flex-1 min-w-0">'
                       +     '<div class="font-semibold text-xs">' + _esc(it.title) + '</div>'
                       +     (it.body ? '<div class="text-[11px] text-white/90 mt-0.5 whitespace-pre-wrap break-words">' + _esc(it.body) + '</div>' : '')
                       +   '</div>'
                       +   '<button data-close="' + it.id + '" class="text-white/80 hover:text-white flex-shrink-0" title="Закрыть"><i class="fa-solid fa-xmark"></i></button>'
                       + '</div></div>';
                }}).join('');
                strip.querySelectorAll('[data-close]').forEach(function(btn) {{
                  btn.addEventListener('click', function() {{
                    var id = btn.getAttribute('data-close');
                    _persistDismiss(id);
                    var card = btn.closest('[data-ad]');
                    if (card) card.remove();
                    if (!strip.querySelector('[data-ad]')) strip.classList.add('hidden');
                  }});
                }});
              }}
              async function loadAds() {{
                try {{
                  var r = await fetch('/api/notifications/public_ads');
                  var j = await r.json();
                  if (j.status !== 'ok') return;
                  var dismissed = _dismissedSet();
                  _renderAds((j.items || []).filter(function(it) {{ return !dismissed.has(+it.id); }}));
                }} catch (e) {{}}
              }}
              document.addEventListener('DOMContentLoaded', loadAds);
            }})();

            // ── П.6: in-app уведомления в ЛК ──
            let _notifInboxCache = [];
            let _notifSeenIds = new Set();  // П.6-5: ID'ы что мы уже показали
                                             // как Web Push (чтобы не спамить)
            function _notifKindStyle(kind) {{
                if (kind === 'ad')       return 'border-l-purple-500 bg-purple-500/5';
                if (kind === 'personal') return 'border-l-yellow-500 bg-yellow-500/5';
                return 'border-l-blue-500 bg-blue-500/5';  // info
            }}
            function _notifKindIcon(kind) {{
                if (kind === 'ad')       return '<i class="fa-solid fa-gift text-purple-400"></i>';
                if (kind === 'personal') return '<i class="fa-solid fa-user text-yellow-400"></i>';
                return '<i class="fa-solid fa-circle-info text-blue-400"></i>';
            }}
            function _escHtml(s) {{
                return (s || '').replace(/[&<>"']/g, function(c) {{
                    return {{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c];
                }});
            }}
            // П.6-5: Web Push API. Показываем системный toast когда в inbox
            // приходит новое (ранее невиданное) непрочитанное уведомление.
            // Requires HTTPS + user gesture для request; permission просим
            // «мягко» после первого клика (permission=default). Если юзер
            // отказал — просто больше не спрашиваем в этой сессии.
            function _canPush() {{
                return ('Notification' in window) &&
                        Notification.permission === 'granted';
            }}
            let _pushAskedThisSession = false;
            function _maybeAskPushPermission() {{
                if (!('Notification' in window)) return;
                if (Notification.permission !== 'default') return;  // granted | denied
                if (_pushAskedThisSession) return;
                _pushAskedThisSession = true;
                // Chrome требует чтобы request был в ответ на user gesture —
                // вешаемся на первый клик по body.
                const once = function() {{
                    document.removeEventListener('click', once);
                    try {{ Notification.requestPermission(); }} catch (e) {{}}
                }};
                document.addEventListener('click', once);
            }}
            function _firePush(item) {{
                if (!_canPush()) return;
                try {{
                    const n = new Notification(item.title || 'SihaVPN', {{
                        body: item.body || '',
                        tag:  'siha-notif-' + item.id,  // одинаковый tag не дублируется
                        icon: '{_brand.asset_url("favicon-64.png")}',
                    }});
                    // Клик по системному тосту — открывает вкладку и подсветит уведомление.
                    n.onclick = function() {{
                        window.focus();
                        n.close();
                        // Помечаем как прочитанное.
                        fetch('/api/notifications/' + item.id + '/read', {{method:'POST'}})
                          .catch(function(){{}})
                          .finally(loadNotifications);
                    }};
                }} catch (e) {{ /* ignore */ }}
            }}

            async function loadNotifications() {{
                try {{
                    const r = await fetch('/api/notifications/inbox');
                    const j = await r.json();
                    if (j.status !== 'ok') return;
                    // П.6-5: диффим по прошлому тику. Первый вызов после загрузки
                    // страницы — считаем items «уже виденными» (не спамим Web Push
                    // старыми уведомлениями), для этого используем _firstLoadDone.
                    const items = j.items || [];
                    if (window._firstNotifLoad !== false) {{
                        window._firstNotifLoad = false;
                        items.forEach(function(it) {{ _notifSeenIds.add(it.id); }});
                    }} else {{
                        items.forEach(function(it) {{
                            if (!it.is_read && !_notifSeenIds.has(it.id)) {{
                                _firePush(it);
                            }}
                            _notifSeenIds.add(it.id);
                        }});
                    }}
                    _notifInboxCache = items;
                    const bell = document.getElementById('notif-btn');
                    const badge = document.getElementById('notif-badge');
                    if (_notifInboxCache.length === 0) {{
                        bell.classList.add('hidden');
                        badge.classList.add('hidden');
                        return;
                    }}
                    bell.classList.remove('hidden');
                    if (j.unread > 0) {{
                        badge.classList.remove('hidden');
                        badge.textContent = j.unread > 9 ? '9+' : String(j.unread);
                    }} else {{
                        badge.classList.add('hidden');
                    }}
                    const list = document.getElementById('notif-list');
                    list.innerHTML = _notifInboxCache.map(function(n) {{
                        const unreadDot = n.is_read ? '' :
                            '<span class="inline-block w-2 h-2 rounded-full bg-red-400 mr-2 flex-shrink-0"></span>';
                        return '<div data-nid="' + n.id + '" class="notif-item cursor-pointer border-l-4 ' + _notifKindStyle(n.kind) +
                               ' px-3 py-3 border-b border-gray-700 hover:bg-gray-700/40">'
                             + '<div class="flex items-start justify-between gap-2">'
                             +   '<div class="flex items-start gap-2 min-w-0 flex-1">' + _notifKindIcon(n.kind)
                             +     '<div class="min-w-0 flex-1">'
                             +       '<div class="flex items-center text-sm font-semibold text-white truncate">' + unreadDot + _escHtml(n.title) + '</div>'
                             +       (n.body ? '<div class="text-xs text-gray-300 mt-1 whitespace-pre-wrap break-words">' + _escHtml(n.body) + '</div>' : '')
                             +     '</div>'
                             +   '</div>'
                             +   '<button data-dismiss="' + n.id + '" class="text-gray-500 hover:text-gray-300 text-xs flex-shrink-0" title="Закрыть"><i class="fa-solid fa-xmark"></i></button>'
                             + '</div>'
                             + '</div>';
                    }}).join('');
                    // Delegated handlers.
                    list.querySelectorAll('.notif-item').forEach(function(el) {{
                        el.addEventListener('click', function(ev) {{
                            if (ev.target.closest('[data-dismiss]')) return;  // xmark handled ниже
                            const nid = el.getAttribute('data-nid');
                            fetch('/api/notifications/' + nid + '/read', {{method: 'POST'}})
                              .catch(function(){{}})
                              .finally(function() {{
                                el.querySelectorAll('.bg-red-400').forEach(function(d) {{ d.remove(); }});
                                loadNotifications();
                              }});
                        }});
                    }});
                    list.querySelectorAll('[data-dismiss]').forEach(function(el) {{
                        el.addEventListener('click', function(ev) {{
                            ev.stopPropagation();
                            const nid = el.getAttribute('data-dismiss');
                            fetch('/api/notifications/' + nid + '/dismiss', {{method: 'POST'}})
                              .finally(loadNotifications);
                        }});
                    }});
                }} catch (e) {{
                    console.error('loadNotifications', e);
                }}
            }}
            function toggleNotifDropdown(e) {{
                e.stopPropagation();
                document.getElementById('notif-dropdown').classList.toggle('hidden');
            }}
            async function notifDismissAll(e) {{
                e.stopPropagation();
                try {{ await fetch('/api/notifications/dismiss_all', {{method: 'POST'}}); }} catch (err) {{}}
                loadNotifications();
                document.getElementById('notif-dropdown').classList.add('hidden');
            }}
            document.addEventListener('DOMContentLoaded', function() {{
                _maybeAskPushPermission();
                loadNotifications();
                // Polling каждые 60с — свежие personal-уведомления от П.2 всплывают
                // без перезагрузки страницы.
                setInterval(loadNotifications, 60000);
            }});

            // Web Share API для «Отправить»; fallback на copy если не поддержано.
            async function shareRef() {{
                const url = document.getElementById('ref-link-input').value;
                const text = 'Заходи в SihaVPN — VPN без ограничений. Регистрируйся по ссылке:';
                if (navigator.share) {{
                    try {{
                        await navigator.share({{title: 'SihaVPN', text: text, url: url}});
                        return;
                    }} catch (e) {{ /* user cancelled — fallback */ }}
                }}
                copyRefFromInput();
            }}

            async function cabinetLogout() {{
                try {{ await fetch('/api/auth/logout', {{method: 'POST'}}); }} catch (e) {{}}
                window.location.href = '/';
            }}

            // Промокод → НОВОЕ устройство: выбор ОС (promo-os-modal) → создание через
            // partner_confirm(action='new', os) → app-picker (OS→приложение→QR), как trial/add.
            // Раньше без бонус-устройства промокод молча создавал устройство без выбора.
            let promoPendingCode = '';
            // Отмена промо-флоу (X на выборе ОС) — как будто ничего не вводили:
            // сбрасываем pending-код, чистим поле ввода и статус, закрываем модалку.
            function cancelPromoFlow() {{
                promoPendingCode = '';
                const inp = document.getElementById('promo-input'); if (inp) inp.value = '';
                const m = document.getElementById('promo-msg');
                if (m) {{ m.textContent = ''; m.className = 'text-xs mt-1.5 min-h-[16px]'; }}
                closeModals();
            }}
            async function grantPromoNew(os) {{
                closeModalById('promo-os-modal');
                if (!promoPendingCode) return;
                document.getElementById('add-step2-modal').querySelector('h3').innerText = 'Генерируем ключи';
                document.getElementById('generated-key-display').innerHTML =
                    '<div class="py-4 text-blue-400"><span>Подключаемся к серверам</span>'
                    +'<span id="dots-anim" class="inline-block text-left align-top" style="width:9ch">.</span>'
                    +'<div class="text-xs text-gray-500 mt-1">Может занять некоторое время</div></div>';
                startDotsAnim();
                openModal('add-step2-modal');
                try {{
                    const r = await fetch('/api/promo/partner_confirm', {{ method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{code: promoPendingCode, action: 'new', os: os}}) }});
                    const j = await r.json();
                    stopDotsAnim();
                    promoPendingCode = '';
                    if (j.status === 'ok') {{
                        if (APP_PICKER_ENABLED) {{
                            closeModalById('add-step2-modal');
                            openAppPicker(j.device_id, os, true);
                            return;
                        }}
                        closeModalById('add-step2-modal');
                        window.location.reload();
                    }} else {{
                        closeModalById('add-step2-modal');
                        alert(j.msg || 'Не удалось активировать промокод');
                        window.location.reload();
                    }}
                }} catch(e) {{
                    stopDotsAnim();
                    promoPendingCode = '';
                    closeModalById('add-step2-modal');
                    alert('Сбой сети, попробуйте позже');
                }}
            }}

            // П.13: активация промокода. Успех → зелёный текст + reload
            // (баланс сверху обновится); ошибка → красный текст, инпут
            // сохраняется чтобы юзер мог поправить.
            async function activatePromo() {{
                const input = document.getElementById('promo-input');
                const msg = document.getElementById('promo-msg');
                const code = (input.value || '').trim().toUpperCase();
                if (!code) {{
                    msg.className = 'text-xs mt-1.5 min-h-[16px] text-yellow-400';
                    msg.textContent = 'Введи промокод';
                    return;
                }}
                msg.className = 'text-xs mt-1.5 min-h-[16px] text-gray-400';
                msg.textContent = 'Активирую…';
                try {{
                    const r = await fetch('/api/promo/activate', {{
                        method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{code}}),
                    }});
                    const j = await r.json();
                    if (j.status === 'choose_partner') {{
                        if (j.expires_at) msg.textContent = 'Подарок действует по ' + ImperiaTime.format(new Date(Date.parse(j.expires_at)-1), 'date');
                        // Защита от дурака: 0 активных бонус-подписок → сразу новая (выбор ОС);
                        // ≥1 → вопрос «Создать новую / Продлить существующую». Продлить → 1:
                        // подтверждение той одной; 2+: выбор какую + подтверждение. Паузные/
                        // истёкшие в devs не приходят (отфильтрованы бэкендом).
                        const devs = (j.devices || []);
                        const resetPromo = function() {{ input.value = ''; msg.textContent = ''; msg.className = 'text-xs mt-1.5 min-h-[16px]'; }};
                        const goNew = function() {{ promoPendingCode = j.code; msg.textContent = ''; input.value = ''; if (!OS_PICKER_ENABLED) {{ grantPromoNew('any'); return; }} openModal('promo-os-modal'); }};
                        async function extendChosen(devId) {{
                            msg.className = 'text-xs mt-1.5 min-h-[16px] text-gray-400';
                            msg.textContent = 'Активирую…';
                            const r2 = await fetch('/api/promo/partner_confirm', {{
                                method: 'POST', headers: {{'Content-Type': 'application/json'}},
                                body: JSON.stringify({{code: j.code, action: 'extend', device_id: devId}}),
                            }});
                            const j2 = await r2.json();
                            if (j2.status === 'ok') {{
                                msg.className = 'text-xs mt-1.5 min-h-[16px] text-green-400';
                                msg.textContent = j2.msg || 'Готово';
                                input.value = '';
                                setTimeout(function() {{ window.location.reload(); }}, 1500);
                            }} else {{
                                msg.className = 'text-xs mt-1.5 min-h-[16px] text-red-400';
                                msg.textContent = j2.msg || 'Ошибка активации';
                            }}
                        }}
                        async function extendExisting() {{
                            if (devs.length === 1) {{
                                const d = devs[0];
                                const label = (d.name || d.short || 'подписка') + (d.until ? (' (до ' + ImperiaTime.format(d.until,'date') + ')') : '');
                                const ok = await uiConfirm('Точно продлить подписку «' + label + '» на ' + j.days + ' дн.?', {{okText: 'Да, продлить', cancelText: 'Отмена', okColor: 'bg-green-600 hover:bg-green-500'}});
                                if (ok === true) {{ await extendChosen(d.id); }} else {{ resetPromo(); }}
                                return;
                            }}
                            // 2+ → перебор: «Да, продлить эту» = эта (подтверждение); «Другую» →
                            // следующая; на последней «Отмена»; X → отмена всего.
                            for (let i = 0; i < devs.length; i++) {{
                                const d = devs[i];
                                const isLast = (i === devs.length - 1);
                                const label = (d.name || d.short || 'подписка') + (d.until ? (' (до ' + ImperiaTime.format(d.until,'date') + ')') : '');
                                const ans = await uiConfirm('Продлить подписку «' + label + '» на ' + j.days + ' дн.?', {{okText: 'Да, продлить эту', cancelText: isLast ? 'Отмена' : 'Другую', okColor: 'bg-green-600 hover:bg-green-500'}});
                                if (ans === null) {{ resetPromo(); return; }}
                                if (ans === true) {{ await extendChosen(d.id); return; }}
                                if (isLast) {{ resetPromo(); return; }}
                                // ans === false и не последняя → показываем следующую подписку
                            }}
                        }}
                        if (devs.length === 0) {{ goNew(); return; }}
                        // ≥1 → верхний вопрос: продлить существующую ИЛИ создать новую.
                        const topMsg = (devs.length === 1 ? 'У вас есть активная бонусная подписка. Продлить её' : 'У вас есть активные бонусные подписки. Продлить одну из них') + ' или создать новую на ' + j.days + ' дн.?';
                        const top = await uiConfirm(topMsg, {{okText: 'Продлить существующую', cancelText: 'Создать новую', okColor: 'bg-green-600 hover:bg-green-500'}});
                        if (top === null) {{ resetPromo(); return; }}   // X → отмена промо-флоу
                        if (top === false) {{ goNew(); return; }}        // «Создать новую»
                        await extendExisting();                         // «Продлить существующую»
                        return;
                    }}
                    if (j.status === 'ok') {{
                        msg.className = 'text-xs mt-1.5 min-h-[16px] text-green-400';
                        msg.textContent = j.msg || ('Начислено +' + j.bonus_credited + '₽');
                        input.value = '';
                        // Обновляем страницу через 1.5 сек — юзер увидит новый
                        // balance + запись в History (или новую подписку для партнёрского кода).
                        setTimeout(function() {{ window.location.reload(); }}, 1500);
                    }} else {{
                        msg.className = 'text-xs mt-1.5 min-h-[16px] text-red-400';
                        msg.textContent = j.msg || 'Ошибка активации';
                    }}
                }} catch (e) {{
                    msg.className = 'text-xs mt-1.5 min-h-[16px] text-red-400';
                    msg.textContent = 'Сбой сети, попробуй ещё раз';
                }}
            }}

            // Sprint 3.B.fix3: «Выйти со всех устройств» — bumps user epoch,
            // все остальные открытые сессии становятся невалидными.
            // Sprint 3.B.fix5: текущая сессия остаётся залогинен — не редиректим
            // на лендинг, просто перерисуем страницу для свежего состояния.
            async function cabinetLogoutAll() {{
                if (!(await uiConfirm('Выйти со всех ОСТАЛЬНЫХ устройств?\\n\\nТекущая сессия останется активной.', {{okText: 'Выйти'}}))) return;
                try {{
                    const r = await fetch('/api/auth/logout_all', {{method: 'POST'}});
                    const j = await r.json();
                    if (j.status === 'ok') {{
                        alert(j.msg || 'Готово');
                        window.location.reload();
                    }} else {{
                        alert(j.msg || 'Ошибка');
                    }}
                }} catch (e) {{
                    alert('Сбой сети, попробуйте позже');
                }}
            }}

            function _enableDoneBtn() {{
                const btnDone = document.getElementById('btn-done');
                if (!btnDone) return;
                btnDone.disabled = false;
                btnDone.className = "w-full bg-green-600 hover:bg-green-500 text-white font-bold py-3 px-4 rounded-xl transition";
                btnDone.innerHTML = "Готово <i class='fa-solid fa-check ml-1'></i>";
            }}

            function toggleGeneratedQR() {{
                const container = document.getElementById('generated-qr');
                if (!container.classList.contains('hidden')) {{
                    container.classList.add('hidden');
                    return;
                }}
                const text = document.getElementById('generated-key-display').innerText.trim();
                if (!text || text === 'Подключение к серверам...') return;
                _renderQR(container, text);
                container.classList.remove('hidden');
                _enableDoneBtn();
            }}

            function renderUI() {{
                const list = document.getElementById('device-list');
                const empty = document.getElementById('empty-state');
                // «Активно X из Y»: активно = не глобальный стоп и не на паузе.
                // При subscription_stopped активных 0 (все «Нехватка средств»).
                const activeCount = SUBSCRIPTION_STOPPED
                    ? 0
                    : devices.filter(d => !d.is_paused).length;
                document.getElementById('device-count').innerText =
                    activeCount + ' из ' + devices.length;

                if (devices.length === 0) {{
                    empty.classList.remove('hidden'); list.classList.add('hidden');
                    document.getElementById('days-left').innerHTML = '<span class="text-gray-400 text-xl">Добавьте подписку</span>';
                }} else {{
                    empty.classList.add('hidden'); list.classList.remove('hidden');
                    list.innerHTML = devices.map((d, index) => {{
                        let icon = d.os === "Android" ? "fa-brands fa-android text-green-400" : d.os === "iOS" ? "fa-brands fa-apple text-gray-200" : d.os === "Windows" ? "fa-brands fa-windows text-blue-400": "fa-solid fa-shield-halved text-green-400";
                        let statusHtml = '';
                        if (SUBSCRIPTION_STOPPED) {{
                            // Sprint 4: бейдж рядом с датой (не с названием) —
                            // иначе при длинных именах его обрезает truncate.
                            statusHtml = '<span class="text-[9px] bg-red-500/20 text-red-400 px-2 py-0.5 rounded border border-red-500/30 ml-2 uppercase font-bold tracking-wider whitespace-nowrap">Нехватка средств</span>';
                            icon = icon.replace('text-green-400', 'text-gray-500').replace('text-blue-400', 'text-gray-500').replace('text-gray-200', 'text-gray-500');
                        }} else if (d.is_paused) {{
                            // Partial billing: только это устройство на паузе
                            // (баланса не хватило на все). Старые работают —
                            // поэтому не красный «стоп», а янтарная «пауза».
                            statusHtml = '<span class="text-[9px] bg-amber-500/20 text-amber-400 px-2 py-0.5 rounded border border-amber-500/30 ml-2 uppercase font-bold tracking-wider whitespace-nowrap">На паузе</span>';
                            icon = icon.replace('text-green-400', 'text-gray-500').replace('text-blue-400', 'text-gray-500').replace('text-gray-200', 'text-gray-500');
                        }}
                        // Phase 5: бейдж месячной/обход-подписки (БС) — общий
                        // список, отдельной вкладки нет (решение UX).
                        let bypassHtml = '';
                        if (d.is_bonus) {{
                            // Бонусное устройство (пробный/промо/подарок) — бадж «🎁 Бонус».
                            // После истечения срока и конверсии is_bonus=FALSE → бадж сам
                            // станет Сутки/Месяц по тарифу-приёмнику (без спец-логики).
                            bypassHtml = '<span class="text-[9px] bg-fuchsia-500/20 text-fuchsia-300 px-2 py-0.5 rounded border border-fuchsia-500/30 ml-2 uppercase font-bold tracking-wider whitespace-nowrap">🎁 Бонус</span>';
                        }} else if (d.is_bypass || d.billing_period === 'month') {{
                            bypassHtml = '<span class="text-[9px] bg-emerald-500/20 text-emerald-300 px-2 py-0.5 rounded border border-emerald-500/30 ml-2 uppercase font-bold tracking-wider whitespace-nowrap">🏳️ Месяц</span>';
                        }} else {{
                            bypassHtml = '<span class="text-[9px] bg-gray-500/20 text-gray-300 px-2 py-0.5 rounded border border-gray-500/30 ml-2 uppercase font-bold tracking-wider whitespace-nowrap">Сутки</span>';
                        }}
                        // Справа — ЦЕНА подписки (вместо остатка ГБ: трафик теперь виден
                        // в карточке устройства). Серверный d.price_label (ед. источник с
                        // ботом): «X.XX₽/сутки» / «N₽/мес» / «🎁 бонус». Короче ГБ-строки →
                        // имя устройства меньше обрезается.
                        const priceHtml = d.price_label
                            ? `<div class="text-xs text-gray-300 mt-0.5 whitespace-nowrap">${{esc(d.price_label)}}</div>`
                            : '';
                        // Остаток ПЕР-ПОДПИСКИ для месячной (оплачено до истечения) —
                        // server-side d.sub_left_label («12 дней»). Только у месячных.
                        const subLeftHtml = d.sub_left_label
                            ? `<div class="text-[11px] text-emerald-300/90 mt-0.5 whitespace-nowrap">⏳ осталось ${{esc(d.sub_left_label)}}</div>`
                            : '';
                        // Отложенное удаление: подписка помечена «Удалить» — доживёт
                        // оплаченный период и удалится автоматически (server d.delete_on_expiry).
                        const delPendingHtml = d.delete_on_expiry
                            ? `<div class="text-[11px] text-red-300/90 mt-0.5 whitespace-nowrap">🗑 удалится после оплаченного периода</div>`
                            : '';
                        let shortId = d.device_short || d.short_id || d.id.substring(0, 4).toUpperCase();
                        // titleText содержит user-controlled d.name → собираем уже из esc()-частей.
                        let titleText = d.name
                            ? `${{esc(shortId)}} ${{esc(d.name)}}`
                            : (d.os && d.os !== 'any' ? `${{esc(shortId)}} (${{esc(d.os)}})` : `${{esc(shortId)}}`);

                        return `<div onclick="openManageModal(${{index}})" class="bg-gray-900/60 hover:bg-gray-900 cursor-pointer rounded-2xl p-3 flex items-center justify-between border border-gray-700/60 transition">
                                    <div class="flex items-center gap-3 truncate min-w-0">
                                        <div class="w-11 h-11 bg-gray-900 rounded-full flex items-center justify-center text-xl flex-shrink-0"><i class="${{icon}}"></i></div>
                                        <div class="truncate min-w-0">
                                            <div class="font-bold text-sm truncate">${{titleText}}</div>
                                            <div class="text-xs text-gray-400 mt-0.5 flex items-center">${{esc(ImperiaTime.format(d.created_at,'date'))}}${{statusHtml}}${{bypassHtml}}</div>
                                            ${{priceHtml}}
                                            ${{subLeftHtml}}
                                            ${{delPendingHtml}}
                                        </div>
                                    </div>
                                    <div class="flex items-center ml-2 flex-shrink-0"><i class="fa-solid fa-chevron-right text-gray-500 ml-2"></i></div>
                                </div>`;
                    }}).join('');
                }}
            }}

            function copyRefFromInput() {{
                const link = document.getElementById('ref-link-input').value;
                try {{ navigator.clipboard.writeText(link); }} catch(e) {{}}
                alert("Реферальная ссылка скопирована!");
            }}

            async function openLinkTgModal() {{
                const menu = document.getElementById('settings-menu');
                if (menu) menu.classList.add('hidden');
                try {{
                    const r = await fetch('/api/auth/tg_link', {{
                        method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                    }});
                    const j = await r.json();
                    if (j.status !== 'ok') {{
                        alert(j.msg || 'Ошибка при создании токена');
                        return;
                    }}
                    document.getElementById('tg-link-app').href = j.tg_app_url;
                    document.getElementById('tg-link-web').href = j.tg_url;
                    document.getElementById('tg-link-attach').value = j.attach_cmd;
                    const t = document.getElementById('tg-link-copy-text');
                    if (t) t.innerText = 'Скопировать команду /attach';
                    openModal('tg-link-modal');
                }} catch (e) {{
                    alert('Ошибка сети. Попробуйте позже.');
                }}
            }}

            async function copyAttachCmd() {{
                const v = document.getElementById('tg-link-attach').value;
                if (!v) return;
                try {{
                    await navigator.clipboard.writeText(v);
                }} catch (e) {{
                    prompt('Скопируйте команду:', v);
                    return;
                }}
                const t = document.getElementById('tg-link-copy-text');
                if (t) {{
                    t.innerText = 'Скопировано ✓';
                    setTimeout(() => {{ t.innerText = 'Скопировать команду /attach'; }}, 2000);
                }}
            }}

            // REG-013: smart password change. Поле «Текущий пароль» скрыто
            // если у юзера password_hash IS NULL (свежая reactivation /
            // TG-only). Источник истины — data-has-password на кнопке меню
            // (рендерится из has_password в Python).
            function openPasswordModal() {{
                const menu = document.getElementById('settings-menu');
                if (menu) menu.classList.add('hidden');
                const trigger = document.querySelector('[data-has-password]');
                const hasPwd = trigger && trigger.dataset.hasPassword === 'true';
                const title = document.getElementById('password-modal-title');
                const hint = document.getElementById('password-modal-hint');
                const wrap = document.getElementById('password-current-wrap');
                const btn = document.getElementById('password-submit');
                if (hasPwd) {{
                    title.innerHTML = '<i class="fa-solid fa-key text-yellow-400 mr-2"></i>Сменить пароль';
                    hint.textContent = 'Введите текущий пароль, затем новый — он заменит старый при входе на сайт.';
                    wrap.classList.remove('hidden');
                    btn.textContent = 'Сохранить';
                }} else {{
                    title.innerHTML = '<i class="fa-solid fa-key text-yellow-400 mr-2"></i>Установить пароль';
                    hint.textContent = 'Придумайте пароль для входа на сайт по email/логину. Минимум 8 символов.';
                    wrap.classList.add('hidden');
                    btn.textContent = 'Установить';
                }}
                document.getElementById('password-current').value = '';
                document.getElementById('password-new').value = '';
                document.getElementById('password-new-confirm').value = '';
                document.getElementById('password-msg').textContent = '';
                openModal('password-modal');
            }}

            // REG-023: смена Telegram — отвязываем старый tg_id (требует
            // 7-дневное окно), потом открываем обычную модалку привязки.
            async function changeTelegram() {{
                const menu = document.getElementById('settings-menu');
                if (menu) menu.classList.add('hidden');
                if (!(await uiConfirm('Текущий Telegram-аккаунт будет отвязан. Затем сможете привязать другой через /attach. Продолжить?', {{okText: 'Отвязать'}}))) {{
                    return;
                }}
                try {{
                    const r = await fetch('/api/auth/unlink_tg', {{method: 'POST'}});
                    const j = await r.json();
                    if (j.status !== 'ok') {{
                        alert(j.msg || 'Не удалось отвязать Telegram.');
                        return;
                    }}
                    // После unlink сразу запускаем стандартный flow привязки.
                    if (typeof openLinkTgModal === 'function') {{
                        await openLinkTgModal();
                    }} else {{
                        // Если функция не подгружена — просто перезагружаем
                        // ЛК, юзер увидит обновлённый интерфейс для привязки.
                        window.location.reload();
                    }}
                }} catch (e) {{
                    alert('Ошибка сети. Попробуйте позже.');
                }}
            }}

            // REG-019: привязка email для TG-only юзера. Двухшаговая —
            // request отправляет код, confirm меняет email + переносит bonus-флаги.
            let _linkEmailPending = "";
            function openLinkEmailModal() {{
                const menu = document.getElementById('settings-menu');
                if (menu) menu.classList.add('hidden');
                document.getElementById('link-email-step1').classList.remove('hidden');
                document.getElementById('link-email-step2').classList.add('hidden');
                document.getElementById('link-email-input').value = '';
                document.getElementById('link-email-pwd').value = '';
                document.getElementById('link-email-pwd2').value = '';
                document.getElementById('link-email-code').value = '';
                document.getElementById('link-email-msg1').textContent = '';
                document.getElementById('link-email-msg2').textContent = '';
                _linkEmailPending = '';
                openModal('link-email-modal');
            }}

            async function linkEmailRequest() {{
                const msg = document.getElementById('link-email-msg1');
                const btn = document.getElementById('link-email-btn1');
                const email = document.getElementById('link-email-input').value.trim().toLowerCase();
                const pwd = document.getElementById('link-email-pwd').value;
                const pwd2 = document.getElementById('link-email-pwd2').value;
                msg.classList.remove('text-green-400');
                msg.classList.add('text-red-400');
                if (!email || email.indexOf('@') < 0) {{
                    msg.textContent = 'Введите корректный email.';
                    return;
                }}
                if (pwd.length < 8) {{
                    msg.textContent = 'Пароль должен быть не короче 8 символов.';
                    return;
                }}
                if (pwd !== pwd2) {{
                    msg.textContent = 'Пароли не совпадают.';
                    return;
                }}
                const orig = btn.textContent;
                btn.disabled = true;
                btn.textContent = 'Отправка…';
                try {{
                    const r = await fetch('/api/auth/link_email_request', {{
                        method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{email: email, password: pwd, password_confirm: pwd2}}),
                    }});
                    const j = await r.json();
                    if (j.status === 'ok') {{
                        _linkEmailPending = email;
                        document.getElementById('link-email-step1').classList.add('hidden');
                        document.getElementById('link-email-step2').classList.remove('hidden');
                        document.getElementById('link-email-step2-hint').textContent =
                            'Код отправлен на ' + email + '. Введите 6-значный код:';
                        document.getElementById('link-email-code').focus();
                        return;
                    }}
                    msg.textContent = j.msg || 'Не удалось отправить код.';
                }} catch (e) {{
                    msg.textContent = 'Ошибка сети. Попробуйте позже.';
                }} finally {{
                    btn.disabled = false;
                    btn.textContent = orig;
                }}
            }}

            async function linkEmailConfirm() {{
                const msg = document.getElementById('link-email-msg2');
                const btn = document.getElementById('link-email-btn2');
                const code = document.getElementById('link-email-code').value.trim();
                msg.classList.remove('text-green-400');
                msg.classList.add('text-red-400');
                if (!_linkEmailPending) {{
                    msg.textContent = 'Сначала запросите код.';
                    return;
                }}
                if (!/^[0-9]{{4,8}}$/.test(code)) {{
                    msg.textContent = 'Введите код из письма.';
                    return;
                }}
                const orig = btn.textContent;
                btn.disabled = true;
                btn.textContent = 'Проверка…';
                try {{
                    const r = await fetch('/api/auth/link_email_confirm', {{
                        method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{email: _linkEmailPending, code: code}}),
                    }});
                    const j = await r.json();
                    if (j.status === 'ok') {{
                        msg.classList.remove('text-red-400');
                        msg.classList.add('text-green-400');
                        msg.textContent = j.msg || 'Email привязан.';
                        setTimeout(() => window.location.reload(), 1500);
                        return;
                    }}
                    msg.textContent = j.msg || 'Не удалось подтвердить код.';
                }} catch (e) {{
                    msg.textContent = 'Ошибка сети. Попробуйте позже.';
                }} finally {{
                    btn.disabled = false;
                    btn.textContent = orig;
                }}
            }}

            async function savePassword() {{
                const msg = document.getElementById('password-msg');
                const btn = document.getElementById('password-submit');
                const current = document.getElementById('password-current').value;
                const newPwd = document.getElementById('password-new').value;
                const confirm = document.getElementById('password-new-confirm').value;
                msg.classList.remove('text-green-400');
                msg.classList.add('text-red-400');
                if (newPwd.length < 8) {{
                    msg.textContent = 'Пароль должен быть не короче 8 символов.';
                    return;
                }}
                if (newPwd !== confirm) {{
                    msg.textContent = 'Пароли не совпадают.';
                    return;
                }}
                const origText = btn.textContent;
                btn.disabled = true;
                btn.textContent = 'Сохранение…';
                try {{
                    const r = await fetch('/api/auth/change_password', {{
                        method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{
                            current_password: current,
                            new_password: newPwd,
                            new_password_confirm: confirm,
                        }}),
                    }});
                    const j = await r.json();
                    if (j.status === 'ok') {{
                        msg.classList.remove('text-red-400');
                        msg.classList.add('text-green-400');
                        msg.textContent = j.msg || 'Пароль сохранён.';
                        // Перезагружаем ЛК через 1.5с — на следующем рендере
                        // data-has-password станет 'true' и поле «текущий» появится.
                        setTimeout(() => window.location.reload(), 1500);
                        return;
                    }}
                    msg.textContent = j.msg || 'Не удалось сохранить пароль.';
                }} catch (e) {{
                    msg.textContent = 'Ошибка сети. Попробуйте позже.';
                }} finally {{
                    btn.disabled = false;
                    btn.textContent = origText;
                }}
            }}

            // Sprint 4 (sticky-balance): когда сама цифра баланса уходит
            // под шапку, показываем компактный «Баланс N₽» в шапке справа
            // (впритык к кнопке ⋯). font-size value подгоняется JS чтобы
            // не выходить за ширину label-слова «Баланс».
            (function() {{
                const target = document.getElementById('balance-value');
                const sticky = document.getElementById('sticky-balance');
                const label = document.getElementById('sticky-balance-label');
                const value = document.getElementById('sticky-balance-value');
                if (!target || !sticky || !value || !label) return;
                function fit() {{
                    // Целевая ширина — ширина label + небольшой запас.
                    // Стартуем с 14px, уменьшаем пока не поместится.
                    let size = 14;
                    value.style.fontSize = size + 'px';
                    const maxW = Math.max(label.offsetWidth + 8, 48);
                    while (value.scrollWidth > maxW && size > 9) {{
                        size -= 0.5;
                        value.style.fontSize = size + 'px';
                    }}
                }}
                function updateSticky() {{
                    // Триггер — сама цифра баланса (не вся карточка). Когда
                    // её нижний край выше шапки (~64px) → перенесли в шапку.
                    const r = target.getBoundingClientRect();
                    if (r.bottom < 64) {{
                        sticky.classList.remove('hidden');
                        sticky.classList.add('flex');
                        fit();
                    }} else {{
                        sticky.classList.add('hidden');
                        sticky.classList.remove('flex');
                    }}
                }}
                window.addEventListener('scroll', updateSticky, {{passive: true}});
                window.addEventListener('resize', updateSticky);
                updateSticky();
            }})();

            function openManageModal(index) {{
                currentManageId = index;
                const device = devices[index];
                document.getElementById('manage-name-input').value = device.name;
                // Название тарифа в шапке карточки (видно для всех — и месячных,
                // где блок «Тариф» скрыт). textContent → XSS-safe.
                document.getElementById('manage-plan-name').textContent = device.plan_name || '—';
                // Счётчик подключённых устройств («N из M») на кнопке «Подписка и
                // приложение» — подгружаем асинхронно (один лёгкий запрос на открытие).
                _loadManageConnCount(device.id);

                // 24-часовой блок удаления убран (сменили механизм — теперь это
                // подписка с управлением подключёнными устройствами).
                const btnDelete = document.getElementById('btn-delete-device');
                btnDelete.disabled = false;
                btnDelete.classList.remove('opacity-50', 'cursor-not-allowed');
                btnDelete.innerHTML = '<i class="fa-solid fa-trash-can mr-2"></i> Удалить подписку';

                const meta = planMetaFor(device.id);
                const currentPlanId = meta ? meta.plan_id : null;
                const currentPlan = currentPlanId ? planById(currentPlanId) : null;
                // Месячный (обход) тариф: вместо смены тарифа — изменение числа
                // пользователей (доплата разницы по сетке). Смена тарифа между
                // дневным и месячным не поддерживается (разный биллинг).
                const isMonthly = meta && meta.billing_period === 'month';
                const isBypass = !!device.is_bypass;
                const planBlock = document.getElementById('manage-plan-block');
                const usersBlock = document.getElementById('manage-users-block');
                if (isMonthly) {{
                    planBlock.classList.add('hidden');
                    usersBlock.classList.remove('hidden');
                    document.getElementById('current-users-label').innerText =
                        _devLabel(meta.user_count || 1);
                    _manageTiers = currentPlan
                        ? Object.keys(currentPlan.price_tiers || {{}}).map(Number)
                            .filter(n => !isNaN(n)).sort((a, b) => a - b)
                        : [];
                    // Старт ползунка — на ТЕКУЩЕМ тире (кнопка выключена, пока его
                    // не сдвинули). Текущего нет в сетке → слева.
                    const _rng = document.getElementById('manage-users-range');
                    const _curIdx = Math.max(0, _manageTiers.indexOf(meta.user_count || 1));
                    _rng.min = 0;
                    _rng.max = Math.max(0, _manageTiers.length - 1);
                    _rng.value = _curIdx;
                    _rng.disabled = _manageTiers.length < 2;
                    document.getElementById('manage-users-ticks').innerHTML =
                        _manageTiers.length > 1
                            ? _manageTiers.map(n => `<span>${{n}}</span>`).join('')
                            : '';
                    onManageUsersChange();
                    // Надпись «N ГБ бесплатно каждый месяц, далее X₽/ГБ…» — реальные
                    // значения: квота по текущему тиру (_tierGb) + цена ₽/ГБ (GB_PRICE).
                    const _qnote = document.getElementById('buygb-quota-note');
                    const _qgb = currentPlan ? _tierGb(currentPlan, meta.user_count || 1) : 0;
                    if (_qnote && _qgb > 0) {{
                        _qnote.textContent = _qgb + ' ГБ бесплатно каждый месяц, далее '
                            + GB_PRICE + '₽/ГБ. Неизрасходованные пакеты переносятся на следующий месяц.';
                        _qnote.classList.remove('hidden');
                    }} else if (_qnote) {{
                        _qnote.classList.add('hidden');
                    }}
                }} else {{
                    usersBlock.classList.add('hidden');
                    planBlock.classList.remove('hidden');
                    // Показываем только активный тариф; список — по кнопке
                    // «Другие тарифы» (openChangePlanModal → отдельная модалка).
                    document.getElementById('current-plan-label').innerText =
                        currentPlan ? `${{currentPlan.name}} · ${{currentPlan.price.toFixed(2)}}₽/день` : '—';
                }}
                // Квота трафика — для ЛЮБОГО обход-устройства (месячного ИЛИ
                // бонусного дневного с квотой). loadQuota сам покажет/скроет бар
                // по total_gb (>0 → показ). Бонусный тариф с квотой раньше не
                // показывал остаток, т.к. блок был привязан к isMonthly/isBypass —
                // у бонус-устройства is_bypass может быть не выставлен, поэтому
                // учитываем и is_bonus.
                if (isBypass || device.is_bonus || device.billing_period === 'term') {{
                    loadQuota(device.id);
                }} else {{
                    document.getElementById('quota-wrap').classList.add('hidden');
                }}

                // Автопродление
                const arToggle = document.getElementById('autorenew-toggle');
                const arNote = document.getElementById('autorenew-note');
                const arOn = meta ? (meta.auto_renew !== false) : true;
                arToggle.checked = arOn;
                arNote.innerText = arOn
                    ? 'Устройство продлевается каждый день.'
                    : 'Выключено — устройство отключится в следующее списание.';

                // «Возобновить»: видимость считает бэкенд (meta.show_resume, то же
                // правило device_service.show_resume_button, что и в боте). Подневные —
                // partial-billing пауза (✓автопродление); месячные — только при
                // ✗автопродлении (с галочкой возвращаются сами при пополнении).
                const btnResume = document.getElementById('btn-resume-device');
                if (meta && meta.show_resume) {{
                    // Месячные списываются за МЕСЯЦ по сетке, подневные — pro-rata за день.
                    const rNote = document.getElementById('resume-note');
                    if (rNote) rNote.innerText = isMonthly
                        ? 'Спишется плата за месяц'
                        : 'Спишется плата за остаток дня';
                    btnResume.classList.remove('hidden');
                }} else {{
                    btnResume.classList.add('hidden');
                }}

                openModal('manage-device-modal');
            }}

            async function changeDevicePlan() {{
                if (currentManageId === null) return;
                const device = devices[currentManageId];
                const newPlanId = parseInt(document.getElementById('manage-plan-select').value, 10);
                if (!newPlanId) return;
                const meta = planMetaFor(device.id);
                if (meta && meta.plan_id === newPlanId) {{
                    alert('Этот тариф уже выбран'); return;
                }}
                try {{
                    const r = await fetch('/api/device/change_plan', {{
                        method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{token: CABINET_TOKEN, device_id: device.id, new_plan_id: newPlanId}}),
                    }});
                    const j = await r.json();
                    if (j.status === 'ok') {{
                        alert(j.msg || 'Тариф изменён');
                        window.location.reload();
                    }} else {{
                        alert(j.msg || 'Ошибка');
                    }}
                }} catch (e) {{ alert('Ошибка сети'); }}
            }}

            // Ползунок «Устройства»: сколько выбрано, сколько это стоит и что
            // делает кнопка. Пока значение равно текущему — кнопка выключена
            // (нечего менять), сдвинули вправо — «Докупить … · +X₽».
            function onManageUsersChange() {{
                if (currentManageId === null) return;
                const device = devices[currentManageId];
                const meta = planMetaFor(device.id);
                const plan = meta ? planById(meta.plan_id) : null;
                const rng = document.getElementById('manage-users-range');
                const hint = document.getElementById('manage-users-hint');
                const btn = document.getElementById('btn-change-users');
                if (!plan || !rng || !hint || !btn) return;
                const cur = meta.user_count || 1;
                const n = _manageTiers[parseInt(rng.value, 10)] || cur;
                const price = (plan.price_tiers || {{}})[String(n)];
                const curPrice = (plan.price_tiers || {{}})[String(cur)];
                const gb = _tierGb(plan, n);
                document.getElementById('manage-users-value').textContent = _devLabel(n);
                document.getElementById('manage-users-tier').textContent =
                    (price != null ? Number(price).toFixed(0) + '₽/мес' : '')
                    + (gb > 0 ? ' · ' + gb + ' ГБ' : '');
                let label = 'Изменить число устройств';
                if (price == null) {{
                    hint.textContent = '';
                }} else if (n > cur && curPrice != null) {{
                    const up = Number(price) - Number(curPrice);
                    label = 'Докупить ' + _devLabel(n - cur) + ' · ' + up.toFixed(0) + '₽';
                    hint.textContent = 'Доплата ' + up.toFixed(0) + '₽ — до конца оплаченного месяца.';
                }} else if (n < cur) {{
                    label = 'Оставить ' + _devLabel(n);
                    hint.textContent = 'Уменьшение без возврата денег, вступает сразу.';
                }} else {{
                    hint.textContent = 'Потяните ползунок вправо, чтобы увеличить количество устройств.';
                }}
                btn.textContent = label;
                const same = (n === cur) || price == null;
                btn.disabled = same;
                btn.classList.toggle('opacity-40', same);
                btn.classList.toggle('cursor-not-allowed', same);
            }}

            async function changeDeviceUsers() {{
                if (currentManageId === null) return;
                const device = devices[currentManageId];
                const meta = planMetaFor(device.id);
                const rng = document.getElementById('manage-users-range');
                const n = _manageTiers[parseInt(rng.value, 10)];
                if (!n) return;
                if (meta && (meta.user_count || 1) === n) {{
                    alert('Это количество уже выбрано'); return;
                }}
                try {{
                    const r = await fetch('/api/device/change_users', {{
                        method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{token: CABINET_TOKEN, device_id: device.id, user_count: n}}),
                    }});
                    const j = await r.json();
                    if (j.status === 'ok') {{
                        alert(j.msg || 'Готово');
                        window.location.reload();
                    }} else {{
                        alert(j.msg || 'Ошибка');
                    }}
                }} catch (e) {{ alert('Ошибка сети'); }}
            }}

            // Докупка трафика — свой in-page модал (в Telegram-webview нельзя
            // confirm()/prompt() — они сворачивают приложение).
            function _gbPackRows(packs) {{
                const ps = (packs || []).map(Number).filter(n => Number.isInteger(n) && n > 0);
                const n = ps.length;
                if (n <= 3) return n ? [ps] : [];
                if (n === 4) return [ps.slice(0, 2), ps.slice(2)];
                const rows = [];
                for (let i = 0; i < n; i += 3) rows.push(ps.slice(i, i + 3));
                return rows;
            }}
            function openBuyGb() {{
                if (currentManageId === null) return;
                const box = document.getElementById('buygb-presets');
                const btnCls = 'flex-1 bg-emerald-600/20 border border-emerald-500/30 text-emerald-300 hover:bg-emerald-600/30 font-semibold py-2 px-2 rounded-xl transition text-sm';
                box.innerHTML = _gbPackRows(GB_PACKS).map(row =>
                    `<div class="flex gap-2">` + row.map(nn =>
                        `<button onclick="pickBuyGb(${{nn}})" class="${{btnCls}}">${{nn}} ГБ · ${{Math.round(nn*GB_PRICE)}}₽</button>`
                    ).join('') + `</div>`
                ).join('');
                document.getElementById('buygb-amount').value = '';
                document.getElementById('buygb-total').textContent = '';
                document.getElementById('buygb-status').textContent = '';
                closeModalById('manage-device-modal');
                openModal('buygb-modal');
            }}
            function pickBuyGb(n) {{
                document.getElementById('buygb-amount').value = n;
                updateBuyGbTotal();
            }}
            function updateBuyGbTotal() {{
                const gb = parseInt(document.getElementById('buygb-amount').value, 10);
                const el = document.getElementById('buygb-total');
                el.textContent = (Number.isInteger(gb) && gb > 0)
                    ? ('Итого: ' + gb + ' ГБ · ' + Math.round(gb * GB_PRICE) + '₽') : '';
            }}
            async function confirmBuyGb() {{
                if (currentManageId === null) return;
                const device = devices[currentManageId];
                const gb = parseInt(document.getElementById('buygb-amount').value, 10);
                const status = document.getElementById('buygb-status');
                if (!Number.isInteger(gb) || gb <= 0) {{
                    status.className = 'text-xs mb-2 text-red-400';
                    status.textContent = 'Введите целое число ГБ больше 0.';
                    return;
                }}
                const btn = document.getElementById('buygb-submit');
                btn.disabled = true; const orig = btn.textContent; btn.textContent = 'Покупаем…';
                try {{
                    const r = await fetch('/api/device/buy_gb', {{
                        method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{token: CABINET_TOKEN, device_id: device.id, gb: gb}}),
                    }});
                    const j = await r.json();
                    if (j.status === 'ok') {{
                        status.className = 'text-xs mb-2 text-green-400';
                        status.textContent = j.msg || 'Готово';
                        setTimeout(() => window.location.reload(), 1200);
                        return;
                    }}
                    status.className = 'text-xs mb-2 text-red-400';
                    status.textContent = j.msg || 'Ошибка';
                }} catch (e) {{
                    status.className = 'text-xs mb-2 text-red-400';
                    status.textContent = 'Ошибка сети';
                }} finally {{
                    btn.disabled = false; btn.textContent = orig;
                }}
            }}

            // Прогресс-бар квоты трафика месячного (обход) устройства. Данные с
            // origin кэшируются на бэке (5 мин) — запрос лёгкий. Fail-soft: при
            // ошибке/не-обход-тарифе бар просто скрыт.
            async function loadQuota(deviceId) {{
                const wrap = document.getElementById('quota-wrap');
                wrap.classList.add('hidden');
                try {{
                    const r = await fetch('/api/device/quota', {{
                        method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{token: CABINET_TOKEN, device_id: deviceId}}),
                    }});
                    const j = await r.json();
                    if (j.status !== 'ok') return;
                    if (!(j.total_gb > 0)) return;  // лимит не задан → бар не показываем
                    const pct = Math.max(0, Math.min(100, j.percent || 0));
                    const bar = document.getElementById('quota-bar');
                    bar.style.width = pct + '%';
                    bar.className = 'h-full rounded-full transition-all duration-500 '
                        + (pct >= 100 ? 'bg-red-500' : pct >= 80 ? 'bg-yellow-400' : 'bg-emerald-500');
                    document.getElementById('quota-label').textContent =
                        'использовано ' + j.used_gb + ' из ' + j.total_gb + ' ГБ';
                    wrap.classList.remove('hidden');
                }} catch (e) {{ /* fail-soft: бар скрыт */ }}
            }}

            async function toggleAutoRenew() {{
                if (currentManageId === null) return;
                const device = devices[currentManageId];
                const enabled = document.getElementById('autorenew-toggle').checked;
                try {{
                    const r = await fetch('/api/device/autorenew', {{
                        method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{token: CABINET_TOKEN, device_id: device.id, enabled: enabled}}),
                    }});
                    const j = await r.json();
                    if (j.status === 'ok') {{
                        alert(j.msg || 'Готово');
                        window.location.reload();
                    }} else {{
                        document.getElementById('autorenew-toggle').checked = !enabled;
                        alert(j.msg || 'Ошибка');
                    }}
                }} catch (e) {{
                    document.getElementById('autorenew-toggle').checked = !enabled;
                    alert('Ошибка сети');
                }}
            }}

            async function resumeCurrentDevice() {{
                if (currentManageId === null) return;
                const device = devices[currentManageId];
                const btn = document.getElementById('btn-resume-device');
                btn.disabled = true;
                try {{
                    const r = await fetch('/api/device/resume', {{
                        method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{token: CABINET_TOKEN, device_id: device.id}}),
                    }});
                    const j = await r.json();
                    if (j.status === 'ok') {{
                        alert(j.msg || 'Устройство возобновлено');
                        window.location.reload();
                    }} else {{
                        btn.disabled = false;
                        alert(j.msg || 'Ошибка');
                    }}
                }} catch (e) {{
                    btn.disabled = false;
                    alert('Ошибка сети');
                }}
            }}

            // Клик по табу — обновить active-стиль и перерисовать список для
            // выбранного фильтра. Если ещё ничего не загружено (например
            // первый батч не содержал пополнений) — стрельнуть fetch.
            function setHistoryFilter(filter) {{
                currentHistoryFilter = filter;
                ['transactions', 'topups', 'actions'].forEach(f => {{
                    const btn = document.getElementById('filter-' + f);
                    btn.className = (f === filter)
                        ? "flex-1 py-2 rounded-lg bg-gray-700 text-white font-semibold transition"
                        : "flex-1 py-2 rounded-lg text-gray-400 transition";
                }});
                renderHistory(filter);
                const st = historyState[filter];
                if (!st.loaded && st.hasMore) {{
                    fetchMoreHistory(filter);
                }}
            }}

            // Рендер накопленных items для фильтра. Стиль карточек не изменился.
            // Добавляется индикатор в конце: спиннер при loading, «Больше нет»
            // когда hasMore=false и пусто с иконкой при 0 items и !loaded.
            // Строка детализации транзакции: ID · имя · тариф · часы · цена/сумма.
            function _txItemLine(it) {{
                const idp = it.device_short ? `<span class="font-mono text-gray-400">${{esc(it.device_short)}}</span>` : '';
                const nm = it.device_name ? ' · ' + esc(it.device_name) : '';
                const right = [];
                if (it.plan_name) right.push(esc(it.plan_name));
                if (it.hours != null) right.push(it.hours + ' ч');
                if (it.price_per_day != null) right.push(Number(it.price_per_day).toFixed(2) + '₽/д');
                if (it.amount != null && Number(it.amount) !== 0)
                    right.push((Number(it.amount) > 0 ? '+' : '') + Number(it.amount).toFixed(2) + '₽');
                return `<div class="flex justify-between items-center text-[11px] py-0.5 gap-2">
                            <span class="text-gray-300 min-w-0 truncate">${{idp}}${{nm}}</span>
                            <span class="text-gray-500 whitespace-nowrap">${{right.join(' · ')}}</span>
                        </div>`;
            }}
            // Раскрыть/свернуть уже отрендеренную (инлайн) детализацию — без fetch.
            function toggleInlineDetails(txnId) {{
                const panel = document.getElementById('txn-details-' + txnId);
                const caret = document.getElementById('txn-caret-' + txnId);
                if (!panel) return;
                const hidden = panel.classList.toggle('hidden');
                if (caret) {{
                    caret.classList.toggle('fa-caret-right', hidden);
                    caret.classList.toggle('fa-caret-down', !hidden);
                }}
            }}

            function renderHistory(filter) {{
                const container = document.getElementById('history-list-container');
                const st = historyState[filter];
                const items = st.items;

                if (items.length === 0) {{
                    // Спиннер — ТОЛЬКО пока реально ждём данные (есть что грузить и
                    // ещё не загрузили/грузим). Иначе (загрузка завершена ИЛИ грузить
                    // нечего — hasMore=false) — «Нет записей». Раньше пустая история
                    // (loaded=false, hasMore=false) крутилась вечно.
                    const stillLoading = (st.loading || (st.hasMore && !st.loaded));
                    if (stillLoading) {{
                        container.innerHTML = `<div class="text-center py-10 text-gray-500">
                            <i class="fa-solid fa-spinner fa-spin text-2xl"></i>
                        </div>`;
                    }} else {{
                        container.innerHTML = `<div class="text-center py-10">
                            <i class="fa-solid fa-inbox text-4xl text-gray-600 mb-3"></i>
                            <p class="text-gray-500">Нет записей</p>
                        </div>`;
                    }}
                    return;
                }}

                let html = ''; let currentDate = '';
                items.forEach(item => {{
                    const localDay = ImperiaTime.day(item.created_at);
                    if (localDay !== currentDate) {{
                        html += `<div class="text-xs font-bold text-gray-500 uppercase tracking-wider mb-2 mt-4">${{esc(localDay)}}</div>`;
                        currentDate = localDay;
                    }}
                    const iconHtml = item.type === 'income'
                        ? '<div class="text-green-400"><i class="fa-solid fa-arrow-down"></i></div>'
                        : item.type === 'expense'
                            ? '<div class="text-red-400"><i class="fa-solid fa-arrow-up"></i></div>'
                            : '<div class="text-blue-400"><i class="fa-solid fa-microchip"></i></div>';
                    // item.title / item.desc приходят из transactions — могут содержать имена устройств юзера → обязательное esc().
                    // item.items (transaction_items) приходят уже в payload: одно
                    // устройство → детали сразу инлайн; несколько → под «Детали (N)».
                    const its = Array.isArray(item.items) ? item.items : [];
                    let detailsBtn = '';
                    if (its.length === 1) {{
                        detailsBtn = `<div class="mt-2 pl-4 border-l border-gray-700 space-y-0.5">${{_txItemLine(its[0])}}</div>`;
                    }} else if (its.length > 1) {{
                        detailsBtn = `<button type="button" onclick="toggleInlineDetails('${{item.id}}')" class="text-[10px] text-blue-400 hover:text-blue-300 mt-1 flex items-center gap-1">
                              <i class="fa-solid fa-caret-right" id="txn-caret-${{item.id}}"></i>
                              <span>Детали (${{its.length}})</span>
                           </button>
                           <div id="txn-details-${{item.id}}" class="hidden mt-2 pl-4 border-l border-gray-700 space-y-0.5">${{its.map(_txItemLine).join('')}}</div>`;
                    }}
                    html += `<div class="bg-gray-800 p-3 rounded-2xl border border-gray-700 mb-2">
                                <div class="flex items-center justify-between">
                                    <div class="flex items-center gap-3">${{iconHtml}}
                                        <div>
                                            <div class="font-bold text-sm">${{esc(item.title)}}</div>
                                            ${{item.desc ? `<div class="text-xs text-gray-400">${{esc(item.desc)}}</div>` : ''}}
                                            <div class="text-[10px] text-gray-500 mt-1">${{esc(ImperiaTime.format(item.created_at,'time'))}}</div>
                                        </div>
                                    </div>
                                    <div class="font-bold text-sm">${{esc(item.amount || '')}}</div>
                                </div>
                                ${{detailsBtn}}
                            </div>`;
                }});
                // Footer: индикатор загрузки/конца списка.
                if (st.hasMore) {{
                    html += `<div id="history-loader-${{filter}}" class="text-center py-4 text-gray-500 text-sm">
                        <i class="fa-solid fa-spinner fa-spin mr-2"></i>Загружаю…
                    </div>`;
                }} else if (items.length > 20) {{
                    html += `<div class="text-center py-4 text-gray-600 text-xs">— конец списка —</div>`;
                }}
                container.innerHTML = html;
            }}

            // Догрузка следующего батча текущего фильтра. Защита от гонки:
            // st.loading блокирует параллельные вызовы (например если скролл
            // и переключение таба стрельнули одновременно). После fetch —
            // append к st.items и полный re-render (проще чем append DOM'ом,
            // и группировка по датам всё равно требует пересборки хвоста).
            async function fetchMoreHistory(filter) {{
                const st = historyState[filter];
                if (st.loading || !st.hasMore) return;
                st.loading = true;
                try {{
                    const url = `/api/history?filter=${{encodeURIComponent(filter)}}&offset=${{st.offset}}&limit=100`;
                    const r = await fetch(url, {{credentials: 'same-origin'}});
                    const j = await r.json();
                    // Ошибка/не-ok — тоже завершение загрузки: снимаем hasMore И
                    // ставим loaded, иначе спиннер пустого списка крутился бы вечно.
                    if (j.status !== 'ok') {{
                        st.hasMore = false; st.loaded = true;
                        if (currentHistoryFilter === filter) {{ renderHistory(filter); }}
                        return;
                    }}
                    // Append только новые (в редких случаях offset/новые записи
                    // могут пересечься — дедупим по ID операции
                    // как приблизительный ключ; повторные записи от сервера
                    // маловероятны при infinite scroll в течение минуты).
                    const seen = new Set(st.items.map(it => it.id));
                    j.items.forEach(it => {{
                        const key = it.id;
                        if (!seen.has(key)) {{ st.items.push(it); seen.add(key); }}
                    }});
                    st.offset += j.items.length;
                    st.hasMore = !!j.has_more;
                    st.loaded = true;
                    if (currentHistoryFilter === filter) {{ renderHistory(filter); }}
                }} catch (e) {{
                    st.hasMore = false;
                    st.loaded = true;
                    if (currentHistoryFilter === filter) {{ renderHistory(filter); }}
                }} finally {{
                    st.loading = false;
                }}
            }}

            // Обработчик скролла контейнера истории — догружаем следующую
            // пачку когда пользователь ~200 пикселей от низа. Регистрация
            // один раз в DOMContentLoaded, чтобы не плодить дубликаты.
            document.addEventListener('DOMContentLoaded', function () {{
                const container = document.getElementById('history-list-container');
                if (!container) return;
                container.addEventListener('scroll', function () {{
                    if (container.scrollTop + container.clientHeight
                        >= container.scrollHeight - 200) {{
                        fetchMoreHistory(currentHistoryFilter);
                    }}
                }});
            }});

            // Кэш деталей списания: {{ txnId: [{{device_short, device_name,
            // plan_name, price_per_day}}] }}. Заполняется при первом клике
            // на «▸ Детали» карточки «Списание за день», дальше повторные
            // клики просто показывают/прячут панель без fetch.
            const txnDetailsCache = {{}};

            async function toggleTxnDetails(txnId) {{
                const panel = document.getElementById('txn-details-' + txnId);
                const caret = document.getElementById('txn-caret-' + txnId);
                if (!panel) return;
                // Если уже развернута — просто прячем.
                if (!panel.classList.contains('hidden')) {{
                    panel.classList.add('hidden');
                    if (caret) {{
                        caret.classList.remove('fa-caret-down');
                        caret.classList.add('fa-caret-right');
                    }}
                    return;
                }}
                // Первый клик — грузим детали (если ещё не в кэше).
                if (!txnDetailsCache[txnId]) {{
                    panel.classList.remove('hidden');
                    panel.innerHTML = '<div class="text-[10px] text-gray-500 py-1"><i class="fa-solid fa-spinner fa-spin mr-1"></i>Загружаю…</div>';
                    if (caret) {{
                        caret.classList.remove('fa-caret-right');
                        caret.classList.add('fa-caret-down');
                    }}
                    try {{
                        const r = await fetch('/api/transaction/' + txnId + '/items', {{credentials: 'same-origin'}});
                        const j = await r.json();
                        if (j.status !== 'ok') {{
                            panel.innerHTML = '<div class="text-[10px] text-red-400">Не удалось загрузить</div>';
                            return;
                        }}
                        txnDetailsCache[txnId] = j.items || [];
                    }} catch (e) {{
                        panel.innerHTML = '<div class="text-[10px] text-red-400">Ошибка сети</div>';
                        return;
                    }}
                }} else {{
                    panel.classList.remove('hidden');
                    if (caret) {{
                        caret.classList.remove('fa-caret-right');
                        caret.classList.add('fa-caret-down');
                    }}
                }}
                // Рендер. Показываем: ID устройства (device_short), имя,
                // тариф с ценой. Если device_name пуст — только ID+тариф.
                const items = txnDetailsCache[txnId];
                if (!items.length) {{
                    panel.innerHTML = '<div class="text-[10px] text-gray-500 py-1">Устройств не было</div>';
                    return;
                }}
                panel.innerHTML = items.map(it => {{
                    const sid = it.device_short || '——';
                    const nm = it.device_name ? ' · ' + esc(it.device_name) : '';
                    const plan = it.plan_name ? esc(it.plan_name) : '—';
                    const price = (typeof it.price_per_day === 'number')
                        ? it.price_per_day.toFixed(2) + '₽' : '';
                    return `<div class="flex justify-between items-center text-[11px] py-0.5">
                                <span class="text-gray-300"><span class="font-mono text-gray-400">${{esc(sid)}}</span>${{nm}}</span>
                                <span class="text-gray-500">${{plan}} · ${{price}}</span>
                            </div>`;
                }}).join('');
            }}

            async function generateDevice(os) {{
                const name = document.getElementById('new-device-name').value.trim();
                const planSelect = document.getElementById('new-device-plan');
                const planId = planSelect && planSelect.value ? parseInt(planSelect.value, 10) : null;
                if (!planId) {{
                    // Тариф обязателен (по умолчанию не выбран) — показываем красное
                    // предупреждение и НЕ идём на step2/бэкенд (иначе взялся бы дефолт).
                    const _e = document.getElementById('add-plan-error');
                    if (_e) _e.classList.remove('hidden');
                    return;
                }}
                // Месячный обход-тариф: число пользователей (тир) → цена из сетки.
                const _selPlan = planId ? planById(planId) : null;
                let userCount = null;
                if (_selPlan && _selPlan.billing_period === 'month') {{
                    const usersSel = document.getElementById('new-device-users');
                    userCount = usersSel && usersSel.value ? parseInt(usersSel.value, 10) : 1;
                }}
                document.getElementById('add-step1-modal').classList.remove('modal-active');

                if (APP_PICKER_ENABLED) {{
                    // НОВОЕ: устройство создаём НЕ сейчас, а после выбора приложения и
                    // подтверждения (uiConfirm с тарифом и суммой списания). Пока только
                    // запоминаем выбор и открываем экран выбора приложения (device_id=null,
                    // отложенный режим — реальное создание в selectApp после подтверждения).
                    _pendingAdd = {{ os: os, name: name, planId: planId, userCount: userCount }};
                    openAppPicker(null, os, true);
                    return;
                }}

                // APP_PICKER_ENABLED=False — старый путь: создаём сразу и показываем ключ.
                document.getElementById('add-step2-modal').querySelector('h3').innerText = 'Генерируем ключи';
                document.getElementById('generated-key-display').innerHTML =
                    '<div class="py-4 text-blue-400">'
                    +'<span>Подключаемся к серверам</span>'
                    +'<span id="dots-anim" class="inline-block text-left align-top" style="width:9ch">.</span>'
                    +'<div class="text-xs text-gray-500 mt-1">Может занять некоторое время</div>'
                    +'</div>';
                startDotsAnim();
                openModal('add-step2-modal');

                try {{
                    const response = await fetch('/api/device/add', {{ method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{token: CABINET_TOKEN, os: os, name: name, plan_id: planId, user_count: userCount}}) }});
                    const result = await response.json();

                    if (result.status === 'ok') {{
                        stopDotsAnim();
                        document.getElementById('add-step2-modal').querySelector('h3').innerText = 'Ваш ключ готов!';
                        document.getElementById('generated-key-display').innerText = result.key;
                        document.getElementById('btn-done').disabled = true;
                        document.getElementById('btn-done').className = "w-full bg-gray-600 text-gray-400 font-bold py-3 px-4 rounded-xl cursor-not-allowed";
                        document.getElementById('btn-done').innerText = "Сначала скопируйте ключ";
                    }} else if (result.status === 'insufficient_balance') {{
                        // Нехватка баланса → сразу открываем пополнение с
                        // подставленной нужной суммой (можно отредактировать).
                        stopDotsAnim();
                        closeModalById('add-step2-modal');
                        closeModalById('add-step1-modal');
                        openTopupModal(result.needed);
                    }} else {{
                        stopDotsAnim();
                        alert("Внимание: " + result.msg);
                        window.location.reload();
                    }}
                }} catch(e) {{
                    stopDotsAnim();
                    alert("Ошибка сети");
                    window.location.reload();
                }}
            }}

            // Sprint 4.A.3: анимация «Подключаемся к серверам...» во время
            // долгих xray-операций. Точки бегут 1 → 9 → 1. Контейнер фикс.
            // ширины (style="width:9ch") — текст слева не двигается.
            let dotsAnimTimer = null;
            function startDotsAnim() {{
                stopDotsAnim();
                let n = 1;
                dotsAnimTimer = setInterval(function(){{
                    const el = document.getElementById('dots-anim');
                    if (!el) {{ stopDotsAnim(); return; }}
                    el.innerText = '.'.repeat(n);
                    n = n >= 9 ? 1 : n + 1;
                }}, 300);
            }}
            function stopDotsAnim() {{
                if (dotsAnimTimer) {{ clearInterval(dotsAnimTimer); dotsAnimTimer = null; }}
            }}

            async function saveDeviceName() {{
                const newName = document.getElementById('manage-name-input').value.trim();
                await fetch('/api/device/rename', {{ method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{token: CABINET_TOKEN, device_id: devices[currentManageId].id, new_name: newName}}) }});
                window.location.reload();
            }}

            async function updateDeviceKey() {{
                if (!(await uiConfirm('Старый ключ перестанет работать у ВСЕХ, кто пользуется этой подпиской.\\n\\nЧтобы просто добавить человека — это не нужно: закройте окно и нажмите «Получить ссылку и QR-код».', {{okText: 'Обновить', okColor: 'bg-red-600 hover:bg-red-500', cancelColor: 'bg-purple-600 hover:bg-purple-500', danger: true}}))) return;

                document.getElementById('manage-device-modal').classList.remove('modal-active');
                document.getElementById('add-step2-modal').querySelector('h3').innerText = 'Обновляем ключи';
                document.getElementById('generated-key-display').innerHTML =
                    '<div class="py-4 text-blue-400">'
                    +'<span>Подключаемся к серверам</span>'
                    +'<span id="dots-anim" class="inline-block text-left align-top" style="width:9ch">.</span>'
                    +'<div class="text-xs text-gray-500 mt-1">Может занять некоторое время</div>'
                    +'</div>';
                startDotsAnim();
                openModal('add-step2-modal');

                try {{
                    const response = await fetch('/api/device/update_key', {{ method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{token: CABINET_TOKEN, device_id: devices[currentManageId].id}}) }});
                    const result = await response.json();

                    if (result.status === 'ok') {{
                        stopDotsAnim();
                        if (APP_PICKER_ENABLED) {{
                            // Ключ ротирован → device_id новый (из new_key). Показываем
                            // экран выбора приложения, а не открытый ключ.
                            const os = devices[currentManageId] ? devices[currentManageId].os : 'iOS';
                            const newDevId = result.new_key.split('/').filter(Boolean).pop();
                            closeModalById('add-step2-modal');
                            openAppPicker(newDevId, os, true);
                            return;
                        }}
                        document.getElementById('add-step2-modal').querySelector('h3').innerText = 'Новый ключ готов!';
                        document.getElementById('generated-key-display').innerText = result.new_key;
                        document.getElementById('btn-done').disabled = true;
                        document.getElementById('btn-done').className = "w-full bg-gray-600 text-gray-400 font-bold py-3 px-4 rounded-xl cursor-not-allowed";
                        document.getElementById('btn-done').innerText = "Сначала скопируйте ключ";
                    }} else {{
                        stopDotsAnim();
                        alert("Ошибка: " + result.msg);
                        window.location.reload();
                    }}
                }} catch(e) {{
                    stopDotsAnim();
                    alert("Ошибка сети");
                    window.location.reload();
                }}
            }}

            function deleteConfirmText(d) {{
                // Зеркало device_service.delete_confirm_prompt (отложенное удаление):
                //  • на паузе / не активирована (pending) → удаляем сразу, короткий вопрос;
                //  • активная оплаченная → НЕ удаляем сразу: доживёт оплаченный период и
                //    удалится автоматически. Автопродление в ЛК — тумблером в этой модалке.
                if (d && (d.is_paused || d.activated === false)) {{
                    return "Вы действительно хотите удалить эту подписку?";
                }}
                var periodRu = (d && d.billing_period === 'month') ? "месяца" : "суток";
                if (d && d.auto_renew === false) {{
                    return "Удалить эту подписку?\\n\\nОна оплачена до конца " + periodRu + " и продолжит работать до конца оплаченного периода — подписка будет удалена автоматически после его истечения (автопродление уже выключено, оплаченные дни не пропадут).";
                }}
                return "Удалить эту подписку?\\n\\nОна оплачена до конца " + periodRu + " и продолжит работать до конца оплаченного периода — подписка будет удалена автоматически после его истечения (оплаченные дни не пропадут).\\n\\nЕсли подписка просто пока не нужна — лучше выключить «Автопродление» (тумблер выше): она доживёт оплаченный период и сохранится.";
            }}

            async function deleteCurrentDevice() {{
                if(await uiConfirm(deleteConfirmText(devices[currentManageId]), {{okText: 'Удалить'}})) {{
                    const r = await fetch('/api/device/delete', {{ method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{token: CABINET_TOKEN, device_id: devices[currentManageId].id}}) }});
                    let data = {{}}; try {{ data = await r.json(); }} catch(e) {{}}
                    // Отложенное удаление — подписка не исчезает сразу, поясняем пользователю.
                    if (data && data.deferred && data.msg) {{
                        try {{ await uiConfirm(data.msg, {{okText: 'Понятно'}}); }} catch(e) {{}}
                    }}
                    window.location.reload();
                }}
            }}

            function openModal(id) {{ document.getElementById('backdrop').classList.remove('hidden'); document.getElementById(id).classList.add('modal-active'); if(id === 'history-modal') setHistoryFilter(currentHistoryFilter); }}
            function closeModals() {{ document.getElementById('backdrop').classList.add('hidden'); document.querySelectorAll('.modal-active').forEach(el => el.classList.remove('modal-active')); _resetManageBottom(); }}
            function closeModalById(id) {{ document.getElementById(id).classList.remove('modal-active'); if(id === 'manage-device-modal' || id === 'add-step1-modal') _resetManageBottom(); }}
            // Сбрасываем смещение ВСЕХ нижних модалок (bottom:0), которые поднимались
            // над клавиатурой, иначе после закрытия остался бы висеть зазор.
            function _resetManageBottom() {{ ['manage-device-modal','add-step1-modal'].forEach(function(id){{ var m=document.getElementById(id); if(m) m.style.bottom=''; }}); }}
            // iOS/Telegram: при открытии клавиатуры нижняя модалка (bottom:0) уезжала
            // за клавиатуру и поле ввода имени пропадало. Поднимаем модалку над
            // клавиатурой через VisualViewport (высота клавиатуры = innerHeight −
            // vv.height − vv.offsetTop). Карточка со скроллом (max-h dvh) — если не
            // влезает, прокручивается. Покрываем ОБЕ нижние модалки с полем ввода:
            // «Управление устройством» (переименование) и «Новое устройство» (имя) —
            // раньше лифт был только у manage, из-за чего в add-флоу поле снова пряталось.
            (function(){{
                if (!window.visualViewport) return;
                var SHEETS = ['manage-device-modal', 'add-step1-modal'];
                function adjust(){{
                    var vv = window.visualViewport;
                    var kb = Math.max(0, window.innerHeight - vv.height - vv.offsetTop);
                    SHEETS.forEach(function(id){{
                        var m = document.getElementById(id);
                        if (!m) return;
                        m.style.bottom = m.classList.contains('modal-active') ? (kb + 'px') : '';
                    }});
                }}
                window.visualViewport.addEventListener('resize', adjust);
                window.visualViewport.addEventListener('scroll', adjust);
                ['manage-name-input', 'new-device-name'].forEach(function(iid){{
                    var inp = document.getElementById(iid);
                    if (inp) inp.addEventListener('focus', function(){{ setTimeout(adjust, 300); }});
                }});
            }})();

            // Кастомная модалка подтверждения вместо нативного confirm() (тот сворачивает
            // Telegram-webview). Возвращает Promise<bool>. message — plain-text (textContent
            // + white-space:pre-line, \\n = перенос; без HTML-инъекции из имён устройств/кодов).
            // Возвращает Promise: true (OK), false (Отмена), null (X — передумал, крестик).
            // X-дисмисс безопасен для всех вызовов: деструктивные (`if(ok){{…}}` /
            // `if(!ok)return`) трактуют null как «не подтвердил» → ничего не делают.
            function uiConfirm(message, opts) {{
                opts = opts || {{}};
                const okBtn = document.getElementById('ui-confirm-ok');
                const cancelBtn = document.getElementById('ui-confirm-cancel');
                const xBtn = document.getElementById('ui-confirm-x');
                document.getElementById('ui-confirm-text').textContent = message || '';
                okBtn.textContent = opts.okText || 'Да';
                cancelBtn.textContent = opts.cancelText || 'Отмена';
                // Цвета кнопок настраиваются (opts.okColor/opts.cancelColor), дефолт — фиолетовый
                // OK + серая Отмена. Сбрасываем классы на каждый вызов — иначе остался бы цвет
                // прошлого диалога.
                okBtn.className = 'flex-1 ' + (opts.okColor || 'bg-purple-600 hover:bg-purple-500') + ' text-white font-bold py-2.5 rounded-xl transition';
                cancelBtn.className = 'flex-1 ' + (opts.cancelColor || 'bg-gray-700 hover:bg-gray-600') + ' text-white font-semibold py-2.5 rounded-xl transition';
                // danger: текст предупреждения контрастнее (крупнее + белым), чтобы точно прочли.
                var _txt = document.getElementById('ui-confirm-text');
                _txt.className = (opts.danger ? 'text-base text-white font-semibold' : 'text-sm text-gray-200') + ' mb-5';
                return new Promise(function(resolve) {{
                    function done(val) {{
                        closeModalById('ui-confirm-modal');
                        okBtn.onclick = null; cancelBtn.onclick = null;
                        if (xBtn) xBtn.onclick = null;
                        resolve(val);
                    }}
                    okBtn.onclick = function() {{ done(true); }};
                    cancelBtn.onclick = function() {{ done(false); }};
                    if (xBtn) xBtn.onclick = function() {{ done(null); }};
                    openModal('ui-confirm-modal');
                }});
            }}

            function setTopupAmount(v) {{ document.getElementById('topup-amount').value = v; }}

            // ── PAY_SITE_ONLY_ENABLED: оплата только на сайте (комплаенс ToS §6.2) ──
            // Mini App детектим по sessionStorage siha_ctx_tg (ставит /tgapp-лоадер);
            // на САЙТЕ (браузер / in-app browser) флага нет → пополнение как раньше.
            const PAY_SITE_ONLY = {pay_site_only_js};
            let IS_MINIAPP = false;
            try {{ IS_MINIAPP = sessionStorage.getItem('siha_ctx_tg') === '1'; }} catch (e) {{}}
            const PAY_HIDE = PAY_SITE_ONLY && IS_MINIAPP;
            function showPaySiteNote() {{ openModal('paysite-modal'); }}
            try {{
                if (PAY_HIDE) {{
                    var _tb = document.getElementById('topup-btn');
                    if (_tb) _tb.innerHTML = '<i class="fa-solid fa-up-right-from-square mr-2"></i> На сайте';
                }}
            }} catch (e) {{}}

            function openTopupModal(prefill) {{
                // Mini App + флаг → не открываем платёжную модалку, уводим на сайт.
                if (PAY_HIDE) {{ showPaySiteNote(); return; }}
                const note = document.getElementById('topup-limit-note');
                const presetsBox = document.getElementById('topup-presets');
                const input = document.getElementById('topup-amount');
                const submit = document.getElementById('topup-submit');

                // Лимит отключён (MAX_MAIN <= 0)? Рендерим как раньше.
                if (MAX_MAIN <= 0) {{
                    note.innerHTML = '';
                }} else if (MAX_TOPUP_NOW < MIN_TOPUP) {{
                    note.innerHTML = '<span class="text-red-400">Основной баланс ' + BALANCE_MAIN.toFixed(2) + '₽ близко к лимиту ' + MAX_MAIN.toFixed(0) + '₽ — пополнение пока недоступно. Потратьте текущий баланс и попробуйте снова.</span>';
                    presetsBox.innerHTML = '';
                    input.disabled = true;
                    submit.disabled = true;
                    submit.className = 'w-full bg-gray-600 text-gray-400 font-bold py-3 rounded-xl cursor-not-allowed';
                    renderPayMethods();
                    openModal('topup-modal');
                    return;
                }} else {{
                    note.innerHTML = '<span class="text-gray-400">Доступно для пополнения: до <span class="text-white font-semibold">' + MAX_TOPUP_NOW.toFixed(2) + '₽</span> (лимит основного баланса ' + MAX_MAIN.toFixed(0) + '₽).</span>';
                }}

                // Пресеты пришли с сервера — payments.topup_presets()
                presetsBox.innerHTML = TOPUP_PRESETS.map(v =>
                    `<button onclick="setTopupAmount(${{v}})" class="bg-gray-700 hover:bg-gray-600 py-2 rounded-lg text-sm">${{v}}₽</button>`
                ).join('');

                input.disabled = false;
                input.max = MAX_MAIN > 0 ? MAX_TOPUP_NOW : '';
                input.placeholder = MAX_MAIN > 0 ? ('до ' + MAX_TOPUP_NOW.toFixed(0)) : '500';
                submit.disabled = false;
                submit.className = 'w-full bg-green-600 hover:bg-green-500 font-bold py-3 rounded-xl';
                submit.innerHTML = '<i class="fa-solid fa-arrow-right mr-1"></i> Перейти к оплате';
                // Нехватка баланса → подставляем нужную сумму (клампим к лимиту),
                // юзер может отредактировать.
                if (prefill && prefill > 0) {{
                    let v = prefill;
                    if (MAX_MAIN > 0 && MAX_TOPUP_NOW > 0) v = Math.min(v, Math.floor(MAX_TOPUP_NOW));
                    input.value = v;
                }}
                // Кнопки способов оплаты. Раньше renderPayMethods() звали ТОЛЬКО
                // в ветке «баланс у лимита» (она делает return), поэтому в обычном
                // случае выбор СБП/карта/крипта не рисовался вовсе: уходил первый
                // способ списка, и юзер не мог выбрать провайдера (дек-2026).
                renderPayMethods();
                openModal('topup-modal');
            }}

            // Оплата из ЛК внутри десктопного Telegram Web: Mini App грузится в
            // iframe, а pay.platega.io отдаёт X-Frame-Options/frame-ancestors и
            // НЕ открывается внутри iframe (ERR_BLOCKED_BY_RESPONSE). Просим
            // родителя-Telegram открыть ссылку во внешнем браузере штатным
            // событием web_app_open_link (то же делает Telegram WebApp SDK).
            // Вне iframe (нативное приложение / обычный браузер) — как раньше.
            function openPaymentUrl(url) {{
                try {{
                    if (window.self !== window.top) {{
                        let origin = 'https://web.telegram.org';
                        try {{ if (document.referrer) origin = new URL(document.referrer).origin; }} catch (e) {{}}
                        const msg = JSON.stringify({{eventType: 'web_app_open_link',
                            eventData: {{url: url, try_instant_view: false}}}});
                        window.parent.postMessage(msg, origin);
                        showManualPayFallback(url);
                        return;
                    }}
                }} catch (e) {{}}
                window.location.href = url;
            }}

            // Подстраховка на случай, если авто-открытие не сработало: видимая
            // кнопка (клик = жест юзера; в iframe Telegram с allow-popups
            // открывает внешнюю вкладку).
            function showManualPayFallback(url) {{
                const btn = document.getElementById('topup-submit');
                if (btn) {{
                    btn.disabled = false;
                    btn.className = 'w-full bg-green-600 hover:bg-green-500 font-bold py-3 rounded-xl';
                    btn.innerHTML = '<i class="fa-solid fa-arrow-up-right-from-square mr-1"></i> Открыть страницу оплаты';
                    btn.onclick = function () {{ window.open(url, '_blank'); }};
                }}
                const note = document.getElementById('topup-limit-note');
                if (note) note.innerHTML = '<span class="text-gray-400">Если окно оплаты не открылось автоматически — нажмите «Открыть страницу оплаты».</span>';
            }}

            async function createTopup() {{
                const amount = parseFloat(document.getElementById('topup-amount').value);
                if (isNaN(amount) || amount < MIN_TOPUP) {{ alert('Минимальная сумма пополнения ' + MIN_TOPUP + '₽'); return; }}
                if (MAX_MAIN > 0 && amount > MAX_TOPUP_NOW) {{
                    alert('Можно пополнить максимум ' + MAX_TOPUP_NOW.toFixed(2) + '₽ (лимит основного баланса ' + MAX_MAIN.toFixed(0) + '₽).');
                    return;
                }}
                const btn = document.getElementById('topup-submit');
                btn.disabled = true; btn.innerText = 'Создаю платёж…';
                try {{
                    const r = await fetch('/api/payment/create', {{
                        method: 'POST', headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{token: CABINET_TOKEN, amount: amount,
                                              method: PAY_METHOD}}),
                    }});
                    const j = await r.json();
                    if (j.status === 'ok') {{
                        openPaymentUrl(j.payment_url);
                    }} else {{
                        alert(j.msg || 'Ошибка платёжного сервиса');
                        btn.disabled = false; btn.innerHTML = '<i class="fa-solid fa-arrow-right mr-1"></i> Перейти к оплате';
                    }}
                }} catch (e) {{
                    alert('Ошибка сети — попробуйте позже');
                    btn.disabled = false; btn.innerHTML = '<i class="fa-solid fa-arrow-right mr-1"></i> Перейти к оплате';
                }}
            }}

            async function createRefund() {{
                const amount = parseFloat(document.getElementById('refund-amount').value);
                const reason = document.getElementById('refund-reason').value.trim();
                if (isNaN(amount) || amount < MIN_REFUND) {{ alert('Минимальная сумма возврата ' + MIN_REFUND + '₽'); return; }}
                try {{
                    const r = await fetch('/api/payment/refund_request', {{
                        method: 'POST', headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{token: CABINET_TOKEN, amount: amount, reason: reason}}),
                    }});
                    const j = await r.json();
                    alert(j.msg || (j.status === 'ok' ? 'Запрос отправлен' : 'Ошибка'));
                    if (j.status === 'ok') closeModals();
                }} catch (e) {{ alert('Ошибка сети'); }}
            }}

            function copyKey() {{
                const keyText = document.getElementById('generated-key-display').innerText;
                try {{ navigator.clipboard.writeText(keyText); }} catch(e) {{}}
                _enableDoneBtn();
            }}

            // Квота обход-устройств для строк на карточках: один запрос на всё,
            // потом перерисовка (fail-soft — без строки, если не удалось).
            async function loadQuotaMap() {{
                if (!devices.some(d => d.is_bypass || d.is_bonus || ['month','term'].includes(d.billing_period))) return;
                try {{
                    const r = await fetch('/api/devices/quota', {{
                        method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify({{token: CABINET_TOKEN}}),
                    }});
                    const j = await r.json();
                    if (j.status === 'ok' && j.quota) {{ QUOTA_MAP = j.quota; renderUI(); }}
                }} catch (e) {{ /* fail-soft */ }}
            }}

            window.onload = function () {{ renderUI(); loadQuotaMap(); }};
        </script>
        {_SUPPORT_EMAIL_JS}
        {support_widget_html}
    </body>
    </html>
    """


if __name__ == "__main__":
    uvicorn.run("api.web:app", host=config.WEB_HOST, port=config.WEB_PORT, reload=True)
