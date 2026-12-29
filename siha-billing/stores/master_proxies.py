"""Persistent 3proxy inventory. Server cards and install events are read-only."""
from core.time_utils import iso_utc
import json

SCHEMA = """
CREATE TABLE IF NOT EXISTS master_proxy_nodes (
 server_id bigint PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
 verified_ip text NOT NULL, domain text NOT NULL, port int NOT NULL DEFAULT 8888 CHECK(port=8888),
 enabled boolean NOT NULL DEFAULT true, status text NOT NULL DEFAULT 'pending',
 install_id bigint NOT NULL, credential_revision text NOT NULL,
 last_check_at timestamptz, last_success_at timestamptz, latency_ms int,
 fail_count int NOT NULL DEFAULT 0, cooldown_until timestamptz, last_error_code text,
 discovered_at timestamptz NOT NULL DEFAULT now(), checking_until timestamptz,
 reported_at timestamptz, probe_id bigint NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS master_proxy_state (
 id int PRIMARY KEY CHECK(id=1), active_server_id bigint,
 generation bigint NOT NULL DEFAULT 0, switched_at timestamptz, switch_reason text,
 exhausted_since timestamptz
);
INSERT INTO master_proxy_state(id) VALUES(1) ON CONFLICT DO NOTHING;
"""
# active_server_id is intentionally retained until election to audit a removed card.
ELIGIBLE = """n.enabled AND s.is_active AND NOT coalesce(s.is_origin,false)
    AND n.verified_ip=s.host AND lower(s.client_host)=n.domain"""
HEALTHY = ELIGIBLE + """ AND n.status='healthy'
    AND n.last_success_at > now()-interval '10 minutes'"""


async def audit(c, event, details, who="proxy-monitor"):
    await c.execute("""INSERT INTO audit_log(who,action,target,details)
        VALUES($1,$2,'master_proxy',$3::jsonb)""", who, "proxy_pool."+event, json.dumps(details))


async def lock(c):
    return await c.fetchrow("SELECT * FROM master_proxy_state WHERE id=1 FOR UPDATE")


async def elect(c, reason, manual=None, who="proxy-monitor"):
    state = await lock(c)
    old = state["active_server_id"]
    # Prefer the last selection even if a lower ID has recovered.
    chosen = await c.fetchval(f"""SELECT n.server_id FROM master_proxy_nodes n
        JOIN servers s ON s.id=n.server_id WHERE {HEALTHY}
        ORDER BY (n.server_id=$1) DESC, n.server_id LIMIT 1""", manual or old or 0)
    if manual and chosen != manual:
        raise ValueError("Прокси не прошёл проверку.")
    if chosen == old and (chosen or state["exhausted_since"]):
        return chosen
    event = ("exhausted" if not chosen else "manual_switch" if manual else "failover" if old
             else "recovered" if state["exhausted_since"] else "selected")
    await c.execute("""UPDATE master_proxy_state SET active_server_id=$1, generation=generation+1,
        switched_at=now(), switch_reason=$2, exhausted_since=CASE WHEN $1::bigint IS NULL
        THEN now() END WHERE id=1""", chosen, reason)
    await audit(c, event, {"from":old, "to":chosen, "reason":reason}, who)
    return chosen


async def discover(c, revision):
    await lock(c)
    # A password grant alone does not establish that the service was started.
    rows = await c.fetch("""SELECT s.id,s.host,lower(s.client_host) AS domain, i.id AS install_id
        FROM servers s JOIN LATERAL (
          SELECT x.id,x.proxy_used FROM node_install x WHERE host(x.ip)=s.host AND x.finished
          ORDER BY x.id DESC LIMIT 1
        ) i ON i.proxy_used JOIN node_install_stage st ON st.install_id=i.id AND st.stage='proxy'
        WHERE s.is_active AND NOT coalesce(s.is_origin,false) AND s.client_host<>''""")
    for r in rows:
        inserted = await c.fetchval("""INSERT INTO master_proxy_nodes
            (server_id,verified_ip,domain,install_id,credential_revision) VALUES($1,$2,$3,$4,$5)
            ON CONFLICT(server_id) DO NOTHING RETURNING server_id""",
            r["id"],r["host"],r["domain"],r["install_id"],revision)
        if inserted:
            await audit(c,"discovered",{"server":inserted})
        else:
            await c.execute("""UPDATE master_proxy_nodes SET verified_ip=$2,domain=$3,install_id=$4,
                status='pending',checking_until=NULL,cooldown_until=NULL,probe_id=probe_id+1,fail_count=0
                WHERE server_id=$1 AND install_id < $4""",r["id"],r["host"],r["domain"],r["install_id"])
    # Do not depend on retention of the installation journal after discovery.
    await c.execute("""UPDATE master_proxy_nodes n SET status='pending', credential_revision=$1,
          checking_until=NULL,cooldown_until=NULL,probe_id=probe_id+1,fail_count=0,last_error_code=NULL
          FROM servers s WHERE n.server_id=s.id AND (n.credential_revision<>$1 OR
            (n.status<>'pending' AND (NOT s.is_active OR coalesce(s.is_origin,false)
              OR s.host<>n.verified_ip OR lower(s.client_host) IS DISTINCT FROM n.domain)))""",revision)
    await c.execute("""UPDATE master_proxy_nodes n SET status='unavailable',last_error_code='reinstalled',
        checking_until=NULL,probe_id=probe_id+1 WHERE n.status<>'unavailable' AND EXISTS(
          SELECT 1 FROM node_install i WHERE i.id>n.install_id AND host(i.ip)=n.verified_ip
          AND i.finished AND NOT i.proxy_used)""")
    if await c.fetchval("SELECT active_server_id FROM master_proxy_state WHERE id=1"):
        await elect(c,"inventory")


async def active(c):
    return await c.fetchrow(f"""SELECT n.*,p.generation FROM master_proxy_state p
        JOIN master_proxy_nodes n ON n.server_id=p.active_server_id
        JOIN servers s ON s.id=n.server_id WHERE {HEALTHY}""")


async def overview(pool):
    rows = await pool.fetch("""SELECT n.server_id AS id,s.name,n.verified_ip AS ip,n.domain,n.port,
        n.enabled,n.status,n.latency_ms,n.last_error_code AS error,n.last_check_at AS checked,
        n.cooldown_until AS retry_at,coalesce(p.active_server_id=n.server_id,false) AS active
        FROM master_proxy_nodes n JOIN servers s ON s.id=n.server_id CROSS JOIN master_proxy_state p
        WHERE s.is_active AND NOT coalesce(s.is_origin,false) AND s.host=n.verified_ip
        AND lower(s.client_host)=n.domain ORDER BY active DESC,n.server_id""")
    return [dict(row, checked=iso_utc(row["checked"]), retry_at=iso_utc(row["retry_at"])) for row in rows]
