"""One sticky node per entitled pool. Caller holds the contract lock in a transaction."""

from collections import defaultdict

from core.node_selection import select_nodes

# Single ordering for concurrent topology edits and allocations. No network calls under this lock.
LOCK = "SELECT pg_advisory_xact_lock(604183, 12)"

LOAD = """
WITH usage AS (
    SELECT a.node_id, count(*) AS clients
    FROM imperia_allocations a JOIN subscription_periods p ON p.id=a.period_id
    WHERE p.starts_at <= $1 AND p.ends_at > $1
      AND NOT (a.period_id=$2 AND a.device_num IN (0,$3))
    GROUP BY a.node_id
), traffic AS (
    SELECT node_id,sum(bytes) AS total FROM imperia_traffic
    WHERE observed_at > $1 - interval '24 hours' AND observed_at <= $1 GROUP BY node_id
)
SELECT n.*,coalesce(u.clients,0) AS clients,t.total AS traffic
FROM imperia_nodes n LEFT JOIN usage u ON u.node_id=n.id LEFT JOIN traffic t ON t.node_id=n.id
ORDER BY n.id
"""


async def loads(conn, at, period_id=0, device=0):
    return {r["id"]: dict(r) for r in await conn.fetch(LOAD, at, period_id, device)}


async def record_traffic(conn, node_id, observed_at, delta):
    """Only trusted counters may report an interval. A replay never counts twice."""
    if type(delta) is not int or not 0 <= delta < 2**63 or observed_at.utcoffset() is None:
        raise ValueError("Invalid traffic sample")
    await conn.execute(
        """INSERT INTO imperia_traffic(node_id,observed_at,bytes) VALUES($1,$2,$3)
           ON CONFLICT DO NOTHING""",
        node_id,
        observed_at,
        delta,
    )


async def bind(conn, tariff_id, ids):
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate pools")
    await conn.execute(LOCK)
    if await conn.fetchval(
        "SELECT count(*) FROM imperia_pools WHERE id=ANY($1::bigint[]) AND settings->>'pool_kind' IS DISTINCT FROM 'lifeline'", ids
    ) != len(ids):
        raise ValueError("Unknown pool")
    await conn.executemany(
        "INSERT INTO imperia_tariff_pools(tariff_id,pool_id,position) VALUES($1,$2,$3)",
        [(tariff_id, pool, i) for i, pool in enumerate(ids)],
    )


async def allocate(conn, period_id, tariff_id, at, number=0, generation=0, unavailable=()):
    """None means unbound studio tariff. Empty means entitled but no available members."""
    if number:
        # Ordinary /sub requests keep their assignments without serializing every subscriber
        # on the reranking lock. The caller rechecks membership after the panel fetch.
        assigned = await conn.fetch(
            """SELECT a.node_id,p.label,n.enabled,n.status,
                      coalesce(o.position,t.position) AS position,
                      coalesce(nullif((SELECT count(*) FROM imperia_subscription_pools
                          WHERE subscription_id=s.subscription_id),0),
                          (SELECT count(*) FROM imperia_tariff_pools WHERE tariff_id=$2)) AS expected
               FROM imperia_allocations a JOIN subscription_periods s ON a.period_id=s.id
               JOIN imperia_nodes n ON a.node_id=n.id JOIN imperia_pools p ON a.pool_id=p.id
               LEFT JOIN imperia_subscription_pools o ON o.subscription_id=s.subscription_id AND o.pool_id=p.id
               LEFT JOIN imperia_tariff_pools t ON t.tariff_id=$2 AND t.pool_id=p.id
               WHERE a.period_id=$1 AND a.device_num=$3 AND a.generation=$4
                 AND (coalesce(p.settings->>'pool_kind','server')='server'
                      OR EXISTS(SELECT FROM jsonb_array_elements(p.settings->'connections') c
                         WHERE (c->>'server_id')::bigint=n.id AND (c->>'enabled')::bool))
               ORDER BY coalesce((p.settings->>'sort_order')::int,0),position""",
            period_id,
            tariff_id,
            number,
            generation,
        )
        if (
            assigned
            and len(assigned) == assigned[0]["expected"]
            and all(
                r["enabled"]
                and r["status"] not in ("failed", "disabled", "isolated")
                and f'n{r["node_id"]}' not in unavailable
                for r in assigned
            )
        ):
            return {f'n{r["node_id"]}': r["label"] for r in assigned}, len(assigned)
    await conn.execute(LOCK)
    rows = await conn.fetch(
        """WITH custom AS (
            SELECT pool_id,position FROM imperia_subscription_pools WHERE subscription_id=(
                SELECT subscription_id FROM subscription_periods WHERE id=$2)
           ), selected AS (
            SELECT * FROM custom UNION ALL
            SELECT pool_id,position FROM imperia_tariff_pools WHERE tariff_id=$1 AND NOT EXISTS(SELECT FROM custom)
           )
           SELECT p.id,p.label,m.node_id FROM selected t JOIN imperia_pools p ON p.id=t.pool_id
           LEFT JOIN imperia_pool_members m ON m.pool_id=p.id
                AND (coalesce(p.settings->>'pool_kind','server')='server'
                     OR EXISTS(SELECT FROM jsonb_array_elements(p.settings->'connections') c
                        WHERE (c->>'server_id')::bigint=m.node_id AND (c->>'enabled')::bool))
           ORDER BY coalesce((p.settings->>'sort_order')::int,0),t.position,m.node_id""",
        tariff_id,
        period_id,
    )
    if not rows:
        return None
    members, labels = defaultdict(list), {}
    for row in rows:
        key, node = row["id"], row["node_id"]
        labels[key] = row["label"]
        ids = members[key]
        if node and f"n{node}" not in unavailable:
            ids.append(node)
    previous = await conn.fetch(
        """SELECT pool_id,node_id FROM imperia_allocations
           WHERE period_id=$1 AND device_num=$2 AND generation=$3""",
        period_id,
        number,
        generation,
    )
    sticky = {r["pool_id"]: r["node_id"] for r in previous}
    selected = select_nodes(members, await loads(conn, at, period_id, number), sticky)
    if not selected or sticky != selected:
        await conn.execute(
            "DELETE FROM imperia_allocations WHERE period_id=$1 AND device_num IN (0,$2)",
            period_id,
            number,
        )
        await conn.executemany(
            """INSERT INTO imperia_allocations(period_id,device_num,generation,pool_id,node_id)
               VALUES ($1,$2,$3,$4,$5)""",
            [(period_id, number, generation, p, n) for p, n in selected.items()],
        )
    return {f"n{selected[p]}": label for p, label in labels.items() if p in selected}, len(labels)


async def revoke(conn, sid, number):
    await conn.execute(
        """DELETE FROM imperia_allocations a USING subscription_periods p
           WHERE p.subscription_id=$1 AND a.period_id=p.id AND a.device_num=$2""",
        sid,
        number,
    )


async def direct(conn, node_ids):
    """Model each fixed assignment as an immutable singleton, sharing allocation and revocation."""
    if len(set(node_ids)) != len(node_ids):
        raise ValueError("Duplicate node")
    groups = []
    for node in node_ids:
        label = await conn.fetchval("SELECT label FROM imperia_nodes WHERE id=$1", node)
        if not label:
            raise ValueError("Unknown node")
        group = await conn.fetchval(
            "SELECT id FROM imperia_pools WHERE (settings->>'direct_node')::bigint=$1", node
        )
        if not group:
            group = await conn.fetchval(
                """INSERT INTO imperia_pools(label,settings)
                   VALUES($1,jsonb_build_object('direct_node',$2::bigint)) RETURNING id""",
                f"№ {node} · {label}"[:80],
                node,
            )
            await conn.execute("INSERT INTO imperia_pool_members VALUES($1,$2)", group, node)
        groups.append(group)
    return groups
