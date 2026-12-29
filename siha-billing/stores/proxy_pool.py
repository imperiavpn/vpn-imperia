"""Bounded TLS probes, transactional sticky selection and shared failure backoff."""
import asyncio
import ipaddress
import logging
import re
import socket
import time
import httpx
from core import service_routes as routes
from stores import master_proxies as reg

log = logging.getLogger(__name__)
PROBE = "https://api.telegram.org/"
COOLDOWN = (60,300,900,1800)


async def probe(row):
    start = time.monotonic()
    try:
        async with asyncio.timeout(10):
            domain = row["domain"]
            if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+",domain):
                return "domain",None
            ip = ipaddress.IPv4Address(row["verified_ip"])
            if not ip.is_global or str(ip) in {"138.16.179.223","193.164.155.58"}:
                return "address",None
            addresses = await asyncio.get_running_loop().getaddrinfo(domain,8888,type=socket.SOCK_STREAM)
            if {r[4][0] for r in addresses}!={str(ip)}:
                return "domain",None
            node = await asyncio.to_thread(routes.endpoint,row)
            async with httpx.AsyncClient(proxy=node.proxy(),trust_env=False,follow_redirects=False,
                                         timeout=httpx.Timeout(8,connect=5)) as client:
                # Any authentic TLS response, including a rate limit, proves CONNECT works.
                async with client.stream("GET",PROBE):
                    return None,round((time.monotonic()-start)*1000)
    except httpx.ProxyError as e:
        return ("auth" if "407" in str(e) else "proxy"),None
    except (TimeoutError,httpx.TimeoutException):
        return "timeout",None
    except ValueError:
        return "profile",None
    except (OSError,httpx.HTTPError):
        return "connection",None


async def run_checks(pool, target=None, *, force=False, manual=False, who="proxy-monitor", failure=None):
    revision = await asyncio.to_thread(routes.revision)
    async with routes.acquire(pool) as c, c.transaction():
        state = await reg.lock(c)
        if failure is not None:
            if (state["generation"],state["active_server_id"]) != (failure.generation,failure.server_id):
                return
            # One verification per burst, even if a provider times out for many callers.
            changed = await c.fetchval("""UPDATE master_proxy_nodes SET reported_at=now()
                WHERE server_id=$1 AND (reported_at IS NULL OR reported_at < now()-interval '10 seconds')
                RETURNING server_id""",failure.server_id)
            if not changed:
                return
        else:
            await reg.discover(c,revision)
        candidates = await c.fetch(f"""SELECT n.server_id FROM master_proxy_nodes n
            JOIN servers s ON s.id=n.server_id WHERE {reg.ELIGIBLE}
            AND n.status<>'unavailable' AND ($1::bigint IS NULL OR n.server_id=$1)
            AND (checking_until IS NULL OR checking_until<now())
            AND ($2 OR (coalesce(cooldown_until,'-infinity')<=now() AND
              (status<>'healthy' OR last_check_at < now() -
               CASE WHEN server_id=$3 THEN interval '60 seconds' ELSE interval '300 seconds' END)))
            ORDER BY (n.server_id=$3) DESC, n.server_id""",target,force,state["active_server_id"] or 0)
    if target and not candidates and not failure:
        raise ValueError("Проверка уже идёт или нода недоступна для выбора.")

    async def verify(sid):
        row = await pool.fetchrow("""UPDATE master_proxy_nodes SET checking_until=now()+interval '20 seconds',
            probe_id=probe_id+1 WHERE server_id=$1 AND enabled AND credential_revision=$2
            AND (checking_until IS NULL OR checking_until<now()) RETURNING *""",sid,revision)
        if not row:
            return
        err,ms = await probe(row) if revision else ("profile",None)
        async with routes.acquire(pool) as c, c.transaction():
            current = await reg.lock(c)
            if failure and current["generation"] != failure.generation:
                await c.execute("UPDATE master_proxy_nodes SET checking_until=NULL WHERE server_id=$1 AND probe_id=$2",sid,row["probe_id"])
                return
            pause = COOLDOWN[min(row["fail_count"],len(COOLDOWN)-1)]
            status = "healthy" if not err else "auth_error" if err in ("auth","profile") else "cooldown"
            ok = await c.fetchval("""UPDATE master_proxy_nodes SET checking_until=NULL,status=$3,
                last_check_at=now(),latency_ms=$4,last_error_code=$5,fail_count=CASE WHEN $5::text IS NULL
                THEN 0 ELSE fail_count+1 END,last_success_at=CASE WHEN $5 IS NULL THEN now() ELSE last_success_at END,
                cooldown_until=CASE WHEN $5 IS NOT NULL THEN now()+make_interval(secs=>$6) END
                WHERE server_id=$1 AND probe_id=$2 AND enabled RETURNING server_id""",
                sid,row["probe_id"],status,ms,err,pause)
            if not ok:
                return
            if status=="auth_error" and row["status"]!=status:
                await reg.audit(c,"auth_failed",{"server":sid,"reason":err})
            if current["active_server_id"]==sid and err:
                await reg.elect(c,err)
            if manual and not err:
                await reg.elect(c,"manual",sid,who)
            return err or "ok"

    results = []
    for offset in range(0,len(candidates),3):
        results.extend(await asyncio.gather(*(verify(r["server_id"]) for r in candidates[offset:offset+3])))
    async with routes.acquire(pool) as c, c.transaction():
        await reg.elect(c,"health")
    if target and not failure and results!=["ok"]:
        raise ValueError("Прокси не прошёл проверку. Обновите список для подробностей.")


async def failed(node, *, connection=None):
    if node is None:
        return
    try:
        if connection is None:
            from core import db
            connection = await db.get_pool()
        await run_checks(connection,node.server_id,force=True,failure=node)
    except Exception as e:
        log.warning("Proxy check failed (%s)",type(e).__name__)


async def monitor(pool):
    while True:
        try:
            await run_checks(pool)
        except Exception as e:
            log.warning("Proxy monitor failed (%s)",type(e).__name__)
        await asyncio.sleep(10)
