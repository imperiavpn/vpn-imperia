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

from core.log_setup import configure_logging
import logging
import os
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path as _Path

from core import config, git_account

from core import db

from core import metrics

from core import security_headers

from core import security_utils

from core.utils import real_ip as _real_ip

from api.admin_panel import router as admin_router
from api.admin.auth import access as owner_access
from prometheus_fastapi_instrumentator import Instrumentator

configure_logging(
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
    if os.environ.get("IMPERIA_OWNER_DIR"):
        from core import services
        services.migrate()
    git_account.activate()
    app.state.db = await db.create_pool()
    from stores import project_settings
    settings_task = await project_settings.start(app.state.db)
    # Hot-reload business_settings.json — админка при своих запросах
    # (например, /admin/api/dashboard) должна видеть свежие лимиты/бонусы.
    from core import business_settings as _bs_hot
    _bs_hot.start_subscriber()
    import asyncio
    from stores import edge_flow
    from stores import proxy_pool
    proxy_timer = asyncio.create_task(proxy_pool.monitor(app.state.db)) if os.getenv("IMPERIA_OWNER_DIR") else None
    edge_timer = asyncio.create_task(edge_flow.monitor(app.state.db)) if os.getenv("IMPERIA_EDGE_SYNC")=="1" else None
    try:
        yield
    finally:
        # См. api/web.py — уборка multiprocess-метрик этого pid.
        settings_task.cancel()
        await asyncio.gather(settings_task,return_exceptions=True)
        if proxy_timer:
            proxy_timer.cancel()
            await asyncio.gather(proxy_timer, return_exceptions=True)
        if edge_timer:
            edge_timer.cancel()
            await asyncio.gather(edge_timer,return_exceptions=True)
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
app = FastAPI(title="Administration", lifespan=lifespan,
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

# Sprint 2.C.3: CSRF-щит на state-changing запросы к /admin/api/*.
# Браузер CSRF выставит Origin отличный от MAIN_DOMAIN. Легитимный JS из
# /admin шлёт Origin = https://<MAIN_DOMAIN>. Дополнительно — admin cookie
# уже SameSite=Strict (Sprint 2.C.2), browser cross-site запрос даже не пришлёт
# cookie — но Origin-check ловит curl-CSRF и tooling-обход SameSite.
# www/apex-сиблинги тоже разрешены: админку открывают на www.<MAIN_DOMAIN> (напр. www
# в DirectSites под VPN) → браузер шлёт Origin: https://www.example.com, а в MAIN_DOMAIN
# голый example.com → без этого наш же Origin-щит резал ЛЮБОЙ POST (откат/закрепить/…)
# как «cross-origin». www и apex — один сайт (один владелец/серт), безопасно.
_CSRF_ALLOWED = security_utils.with_www_siblings((config.MAIN_DOMAIN or "").split(","))


@app.middleware("http")
async def admin_csrf_middleware(request: Request, call_next):
    if (
        _CSRF_ALLOWED
        and request.method in ("POST", "PUT", "DELETE", "PATCH")
        and request.url.path.startswith("/admin/api/")
    ):
        origin = request.headers.get("Origin")
        referer = request.headers.get("Referer")
        valid = False
        if origin and security_utils.origin_matches(origin, _CSRF_ALLOWED):
            valid = True
        elif referer and security_utils.origin_matches(referer, _CSRF_ALLOWED):
            valid = True
        elif not origin and not referer:
            # Нет ни Origin ни Referer — legitimate curl. Cookie SameSite=Strict
            # уже отсекает cross-site браузерные запросы.
            valid = True
        if not valid:
            log.warning("CSRF reject: %s %s origin=%s referer=%s",
                        request.method, request.url.path, origin, referer)
            return JSONResponse(
                {"status": "error", "msg": "Cross-origin запрос отклонён"},
                status_code=403,
            )
    return await call_next(request)


app.middleware("http")(owner_access)
app.include_router(admin_router)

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
