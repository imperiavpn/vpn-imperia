"""sihaadmin service entry point.

Sprint 1.A.5a: отдельный FastAPI app, экспонирующий ТОЛЬКО /admin* эндпоинты.
Запускается отдельным uvicorn (по умолчанию :8001) под systemd-юнитом
sihaadmin.service.

После 1.A.5b nginx будет роутить:
  /admin/*   → 127.0.0.1:8001 (sihaadmin)
  всё прочее → 127.0.0.1:8000 (sihaweb)

Зачем разделять:
  • Compromise веб-эндпоинтов (XSS, SSRF в /api/*, /sub/*) НЕ даёт автомата
    доступа к админ-руту через тот же процесс.
  • Nginx может применить отдельные правила на /admin: IP-whitelist,
    более жёсткий rate-limit, опционально mTLS.
  • Restart админки не задевает основной трафик юзеров.
  • Можно дать sihaadmin отдельные resource limits / privileges в systemd.

Бизнес-логика та же что в sihaweb — общие модули users_store, db, payments,
device_service. Это разделение HTTP-точек входа, не бизнес-слоёв.

Sprint 1.A.5a (текущий шаг) только поднимает сервис рядом с sihaweb.
sihaweb пока ТОЖЕ обслуживает /admin (как раньше), nginx пока не знает про
:8001 — изменений в проде нет. Тестирование sihaadmin делается локально:
    curl http://127.0.0.1:8001/admin/login
"""

import logging
import re
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path as _Path

from core import config

from core import db

from core import metrics

from core import security_headers

from api.admin import _common as common
from api.admin.provision import ADMIN, CALLBACKS, router as bootstrap_router
from api.admin.content import router as content_router
from api.admin.inventory import router as inventory_router
from api.admin.node_install import router as install_router
from api.admin.orchestration import router as operations_router
from api.admin.cabinet import router as cabinet_router
from core import imperia
from core.admin_access import FULL, READ_ONLY, Principal
from stores import admin_access

from core.utils import real_ip as _real_ip

from api.admin import router as admin_router
from prometheus_fastapi_instrumentator import Instrumentator

logging.basicConfig(
    level=config.LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("admin")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan — отдельный DB-пул для админки (не шарится с sihaweb).
    Через PgBouncer transaction-mode оба процесса дёргают свой пул логических
    коннектов, pgbouncer мультиплексирует в общий backend-pool."""
    log.info("Sihaadmin: подключение к БД (через pgbouncer:%s)", config.DB_PORT)
    app.state.db = await db.create_pool()
    # Hot-reload business_settings.json — админка при своих запросах
    # (например, /admin/api/dashboard) должна видеть свежие лимиты/бонусы.
    from core import business_settings as _bs_hot
    from stores import provision
    await provision.start(app)
    _bs_hot.start_subscriber()
    try:
        yield
    finally:
        # См. api/web.py — уборка multiprocess-метрик этого pid.
        metrics.mark_process_dead()
        await app.state.db.close()


# Sprint 1.D.1: multiprocess metrics (sihaadmin обычно single-worker, но
# init безопасен — пропускается если PROMETHEUS_MULTIPROC_DIR не задан).
metrics.init_multiprocess_dir()
try:
    log.info("metrics state: %s", metrics.diagnose_state())
except Exception as e:
    log.warning("metrics diagnose_state failed: %s", e)

# Схему API наружу не отдаём — см. api/web.py (аудит дек-2026).
app = FastAPI(title="VPN Imperia Admin", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
# Sprint 5.A: security headers middleware.
app.middleware("http")(security_headers.security_headers_middleware)

# Статика админ-панели: admin_dashboard.{js,css} и т.п. Раньше inline в
# admin_dashboard.html (2273 строки JS + 29 CSS в одном файле), теперь
# отдельные файлы в frontend/static/. Nginx уже роутит /admin/* →
# sihaadmin:8001, поэтому `/admin/static/*` долетит сюда автоматически.
_ADMIN_STATIC = _Path(__file__).resolve().parent.parent / "frontend" / "static"
app.mount(
    "/admin/static",
    StaticFiles(directory=str(_ADMIN_STATIC)),
    name="admin_static",
)

# Explicit method/path pairs. A new endpoint has no permissions until reviewed here.
PUBLIC = {
    ("GET", "/health"), ("GET", "/health/ready"), ("GET", "/admin/mini"),
    ("GET", "/admin/login"), ("POST", "/admin/login"),
    ("GET", "/admin/logout"), ("POST", "/admin/api/telegram"),
}
READ = {("GET", "/admin")} | {
    ("GET", "/admin/api/config/" + path)
    for path in ("trial", "device-policy", "billing", "tariff-tickets", "payments")
}
FULL_ONLY = {
    ("GET", "/admin/access"), ("GET", "/admin/api/access"), ("POST", "/admin/api/access"),
    ("GET", "/admin/api/config/files"), ("GET", "/admin/api/config/file"),
} | {
    ("POST", "/admin/api/config/" + path)
    for path in ("file/save", "trial", "device-policy", "billing", "promos", "tariff-tickets",
                 "draw-remind", "draw-export", "draw-phone")
}
LOCAL_ADMIN = f"{imperia.HOST}:{imperia.WEB_PORT + 1}"
ORIGINS = {f"http://{LOCAL_ADMIN}", f"https://{LOCAL_ADMIN}", "https://test.klac.website"}


async def principal(request: Request) -> Principal | None:
    token = request.cookies.get(common.COOKIE_NAME, "")
    if token.startswith("tg."):
        if not re.fullmatch(r"tg\.[0-9a-f]{64}", token):
            return None
        return await admin_access.identify(request.app.state.db, token)
    if common.password_session(request):
        return Principal(None, FULL)
    return None


@app.middleware("http")
async def admin_access_middleware(request: Request, call_next):
    path = request.url.path
    action = request.method, path
    if path.startswith("/admin/static/") and request.method in {"GET", "HEAD"}:
        return await call_next(request)
    if path in CALLBACKS and request.method == "POST":
        # Nginx overwrites X-Real-IP. Node callbacks require a separate installation token.
        if request.url.hostname != "test.klac.website" or request.headers.get("origin") or request.cookies:
            return Response(status_code=403)
        return await call_next(request)
    if action not in PUBLIC | READ | FULL_ONLY:
        return JSONResponse({"status": "disabled", "profile": config.PROFILE}, status_code=403)
    if request.method == "POST":
        origin = request.headers.get("origin")
        if origin not in ORIGINS or origin.split("://", 1)[1] != request.url.netloc:
            return JSONResponse({"msg": "Недопустимый источник запроса."}, status_code=403)
    if action not in PUBLIC or action == ("GET", "/admin/login"):
        actor = await principal(request)
        request.state.admin = actor
        if not actor and action not in PUBLIC:
            if path in {"/admin", "/admin/access"}:
                return RedirectResponse("/admin/login", status_code=302)
            return common._need_login_json()
        if actor and (actor.role not in (FULL, READ_ONLY) or (action in FULL_ONLY and actor.role != FULL)):
            return JSONResponse({"msg": "Нужен полный доступ."}, status_code=403)
    response = await call_next(request)
    if path.startswith("/admin"):
        response.headers["Cache-Control"] = "private, no-store"
    return response


app.include_router(admin_router)
# Reuse the exact same handlers and permission class for each existing versioned alias.
for permissions in (READ, FULL_ONLY, PUBLIC):
    for method, path in sorted(permissions):
        if not path.startswith("/admin/api/"):
            continue
        endpoint = next(route.endpoint for route in admin_router.routes
                        if route.path == path and method in route.methods)
        alias = path.replace("/admin/api/", "/admin/api/v1/", 1)
        app.add_api_route(alias, endpoint, methods=[method])
        permissions.add((method, alias))

app.include_router(bootstrap_router)
FULL_ONLY.update({("GET", ADMIN), ("POST", ADMIN)})
app.include_router(content_router)
FULL_ONLY.update({(verb,"/admin/api/v1/content") for verb in ("GET","POST")})
app.include_router(inventory_router)
app.include_router(operations_router)
app.include_router(install_router)
FULL_ONLY.update({("POST", "/admin/api/v1/nodes/" + path) for path in ("operation","catalog","test-panel","channels","enroll")})
FULL_ONLY.update({("GET", "/admin/api/v1/nodes/" + path) for path in ("operations","catalog","egress-key","channels")})
READ.update({("GET", "/admin/api/v1/tariffs"), ("GET", "/admin/api/v1/nodes"), ("GET", "/admin/api/v1/pools")})
FULL_ONLY.update({("POST", "/admin/api/v1/" + path) for path in ("tariffs", "nodes", "nodes/check")})
FULL_ONLY.update({("POST", "/admin/api/v1/" + path) for path in (
    "pools", "pools/delete", "pools/subscription", "nodes/delete", "nodes/update-agents",
)})
FULL_ONLY.update({("GET", "/admin/api/v1/pools/subscription"), ("GET", "/admin/api/v1/nodes/updates")})
app.include_router(cabinet_router)
READ.add(("GET", "/admin/api/v1/summary"))
FULL_ONLY.update({
    ("GET", "/admin/api/v1/account"), ("GET", "/admin/api/v1/support"),
    ("GET", "/admin/api/v1/support/history"), ("GET", "/admin/api/v1/support/file"),
    ("POST", "/admin/api/v1/support/reply"), ("POST", "/admin/api/v1/support/close"),
})

# Sprint 1.D.1: HTTP auto-instrumentation + /metrics endpoint.
_instrumentator = Instrumentator(
    should_group_status_codes=True,
    should_ignore_untemplated=True,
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
    """Liveness — просто 200 если процесс жив."""
    return {"status": "ok"}


@app.get("/health/ready", include_in_schema=False)
async def _health_ready():
    """Readiness: проверяем DB. Redis sihaadmin не использует напрямую
    (только sub_cache в sihaweb)."""
    try:
        async with app.state.db.acquire() as conn:
            await conn.fetchval("SELECT 1")
    except Exception as e:
        return JSONResponse(
            {"status": "degraded", "issues": [f"db: {type(e).__name__}: {e}"]},
            status_code=503,
        )
    return {"status": "ready"}


if __name__ == "__main__":
    # Локальный dev-запуск. В проде systemd запускает напрямую uvicorn.
    uvicorn.run(
        "api.admin_app:app",
        host="127.0.0.1",
        port=8001,
        log_level=config.LOG_LEVEL.lower(),
        reload=False,
    )
