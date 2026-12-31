"""Owner-selected service routes. Never inherit OS proxy variables."""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import os
from dataclasses import dataclass, field
import ssl
import httpx
from core import owner, runtime_services as runtime

DEFAULT_PROXY = {"bot","support","install-log","alerts","captcha","geo"}
EXTRA = {"alerts":"Telegram · мониторинг","captcha":"Turnstile","geo":"Геоданные",
         "rapira":"Rapira","happ":"HAPP"}
LOCKED = {"install-proxy"}
CF_WARNING = "Если на токене Cloudflare включён фильтр по IP мастера, запросы через прокси-ноду вернут 403. Перед переключением снимите IP-фильтр токена или добавьте в него IP прокси-нод"


def confirm(kind, value, confirmed):
    check(kind, value)
    if kind == "cloudflare" and value == "master_proxy" and confirmed is not True:
        raise ValueError(CF_WARNING + ". Подтвердите смену маршрута.")


def default(kind):
    return "master_proxy" if kind in DEFAULT_PROXY else "direct"


def check(kind, value):
    if not isinstance(kind,str) or value not in ("master_proxy","direct"):
        raise ValueError("Неизвестный маршрут.")
    if kind in LOCKED and value != "direct":
        raise ValueError("Профиль самого прокси не поддерживает смену маршрута.")
    return value


def route(kind, conn=None):
    if kind in LOCKED:
        return "direct"
    if conn is None:
        if runtime.managed() and kind in runtime.FIELDS:
            return check(kind, runtime.profile(kind).get("route"))
        if not os.getenv("IMPERIA_OWNER_DIR"):
            return default(kind)
        with owner.db() as c:
            return route(kind,c)
    row = conn.execute("SELECT route FROM service_routes WHERE kind=?",(kind,)).fetchone()
    return check(kind,row[0]) if row else default(kind)


def revision():
    if runtime.managed():
        return runtime.profile("install-proxy").get("revision", "")
    with owner.db() as c:
        row = c.execute("SELECT * FROM integrations WHERE kind='install-proxy' AND enabled").fetchone()
        return hashlib.sha256(row["data"]).hexdigest() if row else ""


@dataclass(frozen=True)
class Endpoint:
    server_id: int
    generation: int
    domain: str
    ip: str
    user: str = field(repr=False)
    password: str = field(repr=False)

    @property
    def url(self):
        return f"https://{self.domain}:8888"

    def proxy(self):
        return httpx.Proxy(self.url, auth=(self.user,self.password),ssl_context=ssl.create_default_context())


_cached = None


def endpoint(row):
    global _cached
    rev = revision()
    if not rev or rev != row["credential_revision"]:
        _cached = None
        raise ValueError("Проверьте активный профиль 3proxy.")
    if not _cached or _cached[0]!=rev:
        from core.node_cloudflare import profile
        data = (runtime.profile("install-proxy")["values"] if runtime.managed() else profile("install-proxy"))
        if revision()!=rev:
            raise ValueError("Профиль 3proxy изменён.")
        _cached = rev, data["PROXY_LOGIN"], data["PROXY_PASSWORD"]
    return Endpoint(row["server_id"],row.get("generation",0),row["domain"],row["verified_ip"],*_cached[1:])


@asynccontextmanager
async def acquire(pool):
    # The isolated installer already holds an asyncpg connection. Opening a
    # second one can starve its small pool and would require admin settings.
    if hasattr(pool, "acquire"):
        async with pool.acquire() as conn:
            yield conn
    else:
        yield pool


async def select(kind, override=None, *, connection=None):
    if (check(kind,override) if override is not None else await asyncio.to_thread(route,kind))=="direct":
        return None
    from stores import master_proxies as registry
    try:
        pool = connection
        if pool is None:
            from core import db
            pool = await db.get_pool()
        row = await registry.active(pool)
        if not row:
            async with acquire(pool) as c, c.transaction():
                await registry.elect(c,"unavailable")
                row = await registry.active(c)
        if row:
            return await asyncio.to_thread(endpoint,row)
    except Exception:
        pass
    raise httpx.ProxyError("Нет проверенных прокси мастера. Проверьте пул в разделе «Система».")
