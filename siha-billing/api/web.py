"""Public preview and the VPN Imperia customer API."""
import base64
from contextlib import asynccontextmanager
import hmac
import logging

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from prometheus_fastapi_instrumentator import Instrumentator

from api.public import PUBLIC_PATHS, ROOT as PUBLIC_ROOT, router as public_router
from api.draw_profile import router as draw_router
from api.customer import router as customer_router
from core import auth, brand as _brand, business_settings, config, db, metrics, security_headers
from core.device_access import TOKEN
from core.utils import real_ip as _real_ip
from stores import sub_cache, subscription_devices

log = logging.getLogger("web")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db = await db.create_pool()
    try:
        business_settings.start_subscriber()
        yield
    finally:
        metrics.mark_process_dead()
        await app.state.db.close()


metrics.init_multiprocess_dir()
app = FastAPI(title="VPN Imperia Cabinet", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
# Sprint 5.A: security headers middleware (HSTS, CSP на HTML, anti-clickjacking).
app.middleware("http")(security_headers.security_headers_middleware)


@app.middleware("http")
async def local_preview(request, call_next):
    """Allow only the private draw profile, signed subscription GET and local previews."""
    path = request.url.path
    if path.startswith("/api/v1/") and any(
        request.method in route.methods and route.path_regex.fullmatch(path)
        for route in customer_router.routes
    ):
        return await call_next(request)
    if path == "/api/draw" and request.method in {"GET", "POST"}:
        return await call_next(request)
    if request.method not in {"GET", "HEAD"} or not (
        path in PUBLIC_PATHS or path in {"/draw", "/api/csrf", "/health", "/health/ready", "/metrics", "/favicon.ico"}
        or path.startswith("/api/brand/")
        or (request.method == "GET" and path.startswith("/sub/") and TOKEN.fullmatch(path[5:]))
    ):
        return JSONResponse({"status": "disabled", "profile": config.PROFILE}, status_code=403)
    return await call_next(request)



app.include_router(public_router)
app.include_router(draw_router)
app.include_router(customer_router)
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
@app.middleware("http")
async def csrf_middleware(request: Request, call_next):
    """Require a signed double-submit token for every API mutation."""
    if (
        request.method in ("POST", "PUT", "DELETE", "PATCH")
        and request.url.path.startswith("/api/")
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
        if not header_token.isascii() or not cookie_token.isascii() or not hmac.compare_digest(header_token, cookie_token):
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
        issues.append(f"db: {type(e).__name__}")
    # Redis (sub_cache db)
    try:
        r = await sub_cache._get_redis()
        await r.ping()
    except Exception as e:
        issues.append(f"redis: {type(e).__name__}")
    if issues:
        return JSONResponse(
            {"status": "degraded", "issues": issues}, status_code=503,
        )
    return {"status": "ready"}


@app.get("/sub/{token}", include_in_schema=False)
async def imperia_subscription(request: Request, token: str):
    headers = {"Cache-Control": "private, no-store", "Vary": "X-HWID, User-Agent"}
    hwids = request.headers.getlist("x-hwid")
    try:
        async with request.app.state.db.acquire() as conn:
            result = await subscription_devices.fetch_subscription(
                conn, token, hwids[0] if len(hwids) == 1 else None,
                user_agent=request.headers.get("user-agent",""),
                nodes=getattr(request.app.state, "subscription_nodes", subscription_devices.NODES),
            )
    except Exception as exc:
        log.warning("Subscription unavailable (%s)", type(exc).__name__)
        return JSONResponse([], status_code=503, headers=headers)
    if result is None:
        return JSONResponse([], status_code=404, headers=headers)
    profiles, update_hours = result
    headers["profile-update-interval"] = str(update_hours)
    return JSONResponse(profiles, status_code=200 if profiles else 503, headers=headers)



def _qr_data_uri(text: str, max_level: str = "H") -> str:
    """Render a QR locally, with no external encoder."""
    try:
        import io as _io

        import qrcode as _qrcode
        from qrcode.exceptions import DataOverflowError as _Overflow
        _C = _qrcode.constants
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
    return FileResponse(PUBLIC_ROOT / "crown.svg", media_type="image/svg+xml")

if __name__ == "__main__":
    uvicorn.run("api.web:app", host=config.WEB_HOST, port=config.WEB_PORT, reload=False)
