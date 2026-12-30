"""Restricted entry point. Never imports the legacy web or administration application."""
import asyncio
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI,Request
from fastapi.responses import JSONResponse,Response
from redis.asyncio import Redis

from api import public, customer
from core import config,db,sub_guard
from stores import project_settings as project

log=logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app):
    state=app.state
    pool=state.db=await db.get_pool()
    client=Redis(host=config.REDIS_HOST,port=config.REDIS_PORT,db=config.REDIS_DB_RATELIMIT,
                 socket_timeout=1,socket_connect_timeout=1,max_connections=24)
    if state.preview:
        await state.preview.verify(pool)
    state.catalog=(None,None)
    state.catalog_lock=asyncio.Lock()
    state.guard=sub_guard.Guard(pool,client)
    await state.guard.sync()
    tasks=[await project.start(pool),asyncio.create_task(state.guard.follow())]
    if state.preview:
        tasks.append(asyncio.create_task(state.preview.follow(pool)))
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks,*state.guard.pending.values(),return_exceptions=True)
        await client.aclose()
        await db.close_pool()


def create_app(preview=None):
    service=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None,redirect_slashes=False)
    service.state.preview=preview
    service.state.auth_budget=sub_guard.LocalBudget()
    service.include_router(public.router)
    service.include_router(customer.router)

    @service.get("/health/ready")
    async def ready(request:Request):
        guard=request.app.state.guard
        return JSONResponse({"ready":time.monotonic()-guard.last_sync<15,
                             "local_limits":time.monotonic()<guard.redis_retry,
                             "redis_failures":guard.redis_failures},
                            status_code=200 if time.monotonic()-guard.last_sync<15 else 503)

    @service.middleware("http")
    async def boundary(request:Request,call_next):
        origin=preview.base if preview else config.CABINET_BASE_URL
        if preview and (request.client.host not in ("127.0.0.1","::1") or
                        request.headers.get("host")!=origin.partition("://")[2]):
            return Response(status_code=403)
        if request.method=="POST":
            h=request.headers
            if (not origin or h.get("origin")!=origin or h.get("x-imperia")!="1" or
                h.get("content-type","").split(";")[0]!="application/json"):
                return Response(status_code=403)
            length=h.get("content-length","")
            if not length.isdigit() or len(length)>5 or int(length)>16384 or h.get("transfer-encoding"):
                return Response(status_code=413)
            if not service.state.auth_budget.take(("ip",request.client.host),180):
                return JSONResponse({"error":"Слишком много запросов. Повторите позже."},429)
        with project.pin():
            try:
                async with asyncio.timeout(35):
                    response=await call_next(request)
            except Exception as exc:
                log.error("Client request unavailable: %s",type(exc).__name__)
                response=JSONResponse({"error":"Не удалось получить ответ. Проверьте состояние в кабинете."},503)
        # Only the Mini App document may be framed by the Telegram web clients.
        frame="https://web.telegram.org https://webk.telegram.org https://webz.telegram.org" if request.url.path=="/cabinet" else "'none'"
        response.headers.update({
            "Cache-Control":"no-store","Referrer-Policy":"no-referrer","X-Content-Type-Options":"nosniff",
            "Content-Security-Policy":"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; media-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; "
                f"frame-ancestors {frame}; form-action 'self'"})
        return response

    return service


app=create_app()
