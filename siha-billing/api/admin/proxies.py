"""Owner-only proxy controls, invoked from the existing /system/owner handler."""
from core import service_routes as routes
from stores import master_proxies as registry, proxy_pool


async def operate(pool, data, who):
    op = data.get("op")
    sid = data.get("id")
    if op != "check_all" and (type(sid) is not int or not 0 < sid < 2**63):
        raise ValueError("Неверный ID ноды.")
    if op in ("enable","disable"):
        async with pool.acquire() as c, c.transaction():
            await registry.lock(c)
            updated = await c.fetchval("""UPDATE master_proxy_nodes SET enabled=$2,status='pending',
                checking_until=NULL,probe_id=probe_id+1,cooldown_until=NULL,last_error_code=NULL
                WHERE server_id=$1 RETURNING server_id""",sid,op=="enable")
            if not updated:
                raise ValueError("Нода не найдена.")
            await registry.audit(c,op,{"server":sid},who)
            if op=="disable":
                await registry.elect(c,"excluded",who=who)
                return
    elif op not in ("check","check_all","select"):
        raise ValueError("Неизвестная операция.")
    await proxy_pool.run_checks(pool,None if op=="check_all" else sid,force=True,manual=op=="select",who=who)


def save_route(c,kind,value, *, confirmed=False):
    if kind not in routes.EXTRA and not c.execute("SELECT 1 FROM integrations WHERE kind=?",(kind,)).fetchone():
        raise ValueError("Сервис не найден.")
    old = routes.route(kind,c)
    routes.confirm(kind,value,confirmed)
    accepted = int(kind=="cloudflare" and value=="master_proxy")
    c.execute("""INSERT INTO service_routes(kind,route,confirmed) VALUES(?,?,?)
        ON CONFLICT(kind) DO UPDATE SET route=excluded.route,confirmed=excluded.confirmed""",
        (kind,value,accepted))
    return old


def settings(c):
    return {key:{"name":name,"route":routes.route(key,c)} for key,name in routes.EXTRA.items()}
