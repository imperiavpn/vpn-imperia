"""Пулы v2 — DB-слой (за флагом SUB_POOL_V2_ENABLED).

Чистая логика выбора — в stores/pool_overrides.py; здесь только выборки из БД
(server_pools + pool_connections + plan_pools). Инертно, пока флаг OFF: /sub
эти функции не зовёт.
"""
from __future__ import annotations

# Колонки пер-пул overrides + kind — тянем разом (NULL → глобальный конфиг).
_POOL_COLS = (
    "sp.id, sp.name, sp.pool_kind, sp.routing_ref, sp.balancer_strategy, "
    "sp.observatory_interval, sp.observatory_interval_happ, sp.observatory_timeout, "
    "sp.policy_uplink_only, sp.policy_downlink_only, "
    "COALESCE(sp.sort_order, 0) AS sort_order, sp.inbound_protocol, sp.container_json, "
    "sp.split_primary"
)


async def _pool_connections(conn, pool_id: int) -> list[dict]:
    """Активные подключения пула (по порядку sort_order, id)."""
    rows = await conn.fetch(
        """SELECT pc.id, pc.server_id, pc.conn_type, pc.conn_type2, pc.sort_order
             FROM pool_connections pc
             JOIN servers s ON s.id = pc.server_id
            WHERE pc.pool_id = $1 AND s.is_active
            ORDER BY pc.sort_order, pc.id""",
        int(pool_id),
    )
    return [dict(r) for r in rows]


async def get_pool_for_plan(conn, plan_id: int, kind: str) -> dict | None:
    """Первый (по id) пул тарифа заданного kind ('connection'|'lifeline'|'server')
    с его pool_connections. None если такого пула у тарифа нет.
    Возвращает {"pool": {...}, "connections": [{id, server_id, conn_type,
    sort_order}, ...]}."""
    row = await conn.fetchrow(
        f"""SELECT {_POOL_COLS}
              FROM plan_pools pp
              JOIN server_pools sp ON sp.id = pp.pool_id
             WHERE pp.plan_id = $1 AND sp.pool_kind = $2
             ORDER BY sp.id
             LIMIT 1""",
        int(plan_id), kind,
    )
    if not row:
        return None
    conns = await conn.fetch(
        """SELECT pc.id, pc.server_id, pc.conn_type, pc.conn_type2, pc.sort_order
             FROM pool_connections pc
             JOIN servers s ON s.id = pc.server_id
            WHERE pc.pool_id = $1 AND s.is_active
            ORDER BY pc.sort_order, pc.id""",
        int(row["id"]),
    )
    return {"pool": dict(row), "connections": [dict(c) for c in conns]}


async def get_connection_pool_for_plan(conn, plan_id: int) -> dict | None:
    """Connection-пул тарифа (pool_kind='connection'): одно подключение
    наименее нагруженного сервера пула в /sub. None → у тарифа его нет.
    (Один пул; для НЕСКОЛЬКИХ пулов см. get_connection_pools_for_plan.)"""
    return await get_pool_for_plan(conn, plan_id, "connection")


async def get_connection_pools_for_plan(conn, plan_id: int) -> list[dict]:
    """ВСЕ connection-пулы тарифа (pool_kind='connection'), по очереди
    (sort_order, id) — каждый даёт ОДИН доп-контейнер в /sub. Пустой список →
    у тарифа их нет. Формат элемента — как у get_pool_for_plan
    ({"pool": {...}, "connections": [...]})."""
    rows = await conn.fetch(
        f"""SELECT {_POOL_COLS}
              FROM plan_pools pp
              JOIN server_pools sp ON sp.id = pp.pool_id
             WHERE pp.plan_id = $1 AND sp.pool_kind = 'connection'
             ORDER BY COALESCE(sp.sort_order, 0), sp.id""",
        int(plan_id),
    )
    out: list[dict] = []
    for row in rows:
        conns = await _pool_connections(conn, int(row["id"]))
        out.append({"pool": dict(row), "connections": conns})
    return out


async def get_split_pools_for_plan(conn, plan_id: int) -> list[dict]:
    """ВСЕ ПАРНЫЕ (split) пулы тарифа (pool_kind='split'), по очереди (sort_order, id)
    — каждый даёт ОДИН split-контейнер в /sub (tcp→одно подключение, udp→другое).
    Пустой список → у тарифа их нет. Формат элемента — как у get_connection_pools_for_plan
    ({"pool": {...}, "connections": [...]}), где у подключения есть conn_type (UDP-сторона)
    и conn_type2 (TCP-сторона). Инертно, пока SUB_POOL_SPLIT_ENABLED OFF (web не зовёт)."""
    rows = await conn.fetch(
        f"""SELECT {_POOL_COLS}
              FROM plan_pools pp
              JOIN server_pools sp ON sp.id = pp.pool_id
             WHERE pp.plan_id = $1 AND sp.pool_kind = 'split'
             ORDER BY COALESCE(sp.sort_order, 0), sp.id""",
        int(plan_id),
    )
    out: list[dict] = []
    for row in rows:
        conns = await _pool_connections(conn, int(row["id"]))
        out.append({"pool": dict(row), "connections": conns})
    return out


async def get_server_pools_with_overrides(conn, plan_id: int) -> list[dict]:
    """РЕГУЛЯРНЫЕ (pool_kind='server' / NULL-легаси) пулы тарифа, у которых задан
    ХОТЬ ОДИН пер-пул override (balancer_strategy / observatory_* / policy_* /
    routing_ref / container_json), вместе со списком их active-серверов (pool_servers).
    Нужно для
    пер-пул стратегии балансировщика ОБЫЧНЫХ контейнеров: /sub прокидывает эти
    overrides в build_profile (build_subscription(server_overrides)). Пулы БЕЗ
    override не возвращаем — там выдача байт-в-байт глобальная, карту не засоряем.
    Порядок — (sort_order, id): при пересечении серверов первый пул выигрывает.
    [] если таких пулов нет. Инертно, пока SUB_POOL_V2_ENABLED OFF (web не зовёт).

    Формат элемента: {"pool": {...колонки...}, "members": [server_id, ...]}."""
    rows = await conn.fetch(
        f"""SELECT {_POOL_COLS}
              FROM plan_pools pp
              JOIN server_pools sp ON sp.id = pp.pool_id
             WHERE pp.plan_id = $1
               AND COALESCE(sp.pool_kind, 'server') = 'server'
               AND (sp.balancer_strategy IS NOT NULL
                    OR sp.observatory_interval IS NOT NULL
                    OR sp.observatory_interval_happ IS NOT NULL
                    OR sp.observatory_timeout IS NOT NULL
                    OR sp.policy_uplink_only IS NOT NULL
                    OR sp.policy_downlink_only IS NOT NULL
                    OR sp.routing_ref IS NOT NULL
                    OR sp.container_json IS NOT NULL)
             ORDER BY COALESCE(sp.sort_order, 0), sp.id""",
        int(plan_id),
    )
    out: list[dict] = []
    for row in rows:
        members = await conn.fetch(
            """SELECT ps.server_id
                 FROM pool_servers ps
                 JOIN servers s ON s.id = ps.server_id
                WHERE ps.pool_id = $1 AND s.is_active""",
            int(row["id"]),
        )
        out.append({"pool": dict(row),
                    "members": [int(m["server_id"]) for m in members]})
    return out


async def get_lifeline_pool(conn) -> dict | None:
    """Единственный lifeline-пул (pool_kind='lifeline') — общий для всех
    остановленных подписок. Берём первый по id. None → не настроен."""
    row = await conn.fetchrow(
        f"SELECT {_POOL_COLS} FROM server_pools sp "
        "WHERE sp.pool_kind = 'lifeline' ORDER BY sp.id LIMIT 1",
    )
    if not row:
        return None
    conns = await conn.fetch(
        """SELECT pc.id, pc.server_id, pc.conn_type, pc.conn_type2, pc.sort_order
             FROM pool_connections pc
             JOIN servers s ON s.id = pc.server_id
             JOIN lifeline_endpoints e ON e.server_id=s.id AND e.ready
             JOIN billing_settings b ON b.id=1 AND b.lifeline_domains=e.applied_domains
            WHERE pc.pool_id = $1 AND s.is_active AND e.checked_at>now()-interval '10 minutes'
            ORDER BY pc.sort_order, pc.id""",
        int(row["id"]),
    )
    return {"pool": dict(row), "connections": [dict(c) for c in conns]}


async def lifeline_record(c, sid, expected, verified=None, error=None):
    """Only maintain the dedicated pool. Never remove an endpoint on a transport error."""
    import json
    async with c.transaction():
        await c.execute("SELECT pg_advisory_xact_lock(520052)")
        current=await c.fetchval("SELECT lifeline_domains FROM billing_settings WHERE id=1 FOR SHARE")
        if expected!=current:
            return False
        active=await c.fetchval("SELECT is_active FROM servers WHERE id=$1 FOR SHARE",sid)
        if active is None:
            return False
        if not active:
            error,verified="inactive",None
        pool=await c.fetchval("SELECT id FROM server_pools WHERE pool_kind='lifeline' ORDER BY id LIMIT 1")
        if verified:
            if pool is None:
                pool=await c.fetchval("""INSERT INTO server_pools(name,pool_kind)
                  VALUES('Lifeline','lifeline') RETURNING id""")
            await c.execute("""INSERT INTO pool_connections(pool_id,server_id,conn_type)
                SELECT $1,$2,'vless-ws' WHERE NOT EXISTS(SELECT FROM pool_connections
                    WHERE pool_id=$1 AND server_id=$2)""",pool,sid)
            await c.execute("""UPDATE lifeline_endpoints SET inbound_id=$2,tag=$3,
                outbound=$4::jsonb,applied_domains=$5,checked_at=now(),ready=true,error=NULL,
                next_check=now()+interval '5 minutes' WHERE server_id=$1""",
                sid,verified[0],verified[1],json.dumps(verified[2]),expected)
        else:
            await c.execute("""UPDATE lifeline_endpoints SET ready=false,error=$2,checked_at=now(),
                next_check=now()+CASE WHEN $2='missing' THEN interval '5 minutes'
                                      ELSE interval '1 minute' END WHERE server_id=$1""",sid,error)
            if error in ('inactive','missing','ambiguous','unsafe_inbound','unexpected_path',
                         'bad_outbound','shared_tag','rules_mismatch','route_mismatch'):
                if pool:
                    await c.execute("DELETE FROM pool_connections WHERE pool_id=$1 AND server_id=$2",pool,sid)
                await c.execute("""UPDATE lifeline_clients SET retiring=true,ready=false,
                    due_at=now(),ticket=ticket+1 WHERE server_id=$1 AND NOT retiring""",sid)
    return bool(verified)
