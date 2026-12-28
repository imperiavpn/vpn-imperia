"""Request-scoped orchestration. PostgreSQL snapshots, no ambient DNS, legacy settings or key files."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core import config as application
from core.node_profile import Profile


def derive(scope):
    if not application.ADMIN_SECRET:
        raise ValueError("Missing admin secret")
    return hmac.digest(
        application.ADMIN_SECRET.encode(), b"imperia/nodes/v1/" + scope.encode(), "sha256"
    )


def seal(value, context):
    iv = os.urandom(12)
    return iv + AESGCM(derive("storage")).encrypt(iv, value.encode(), context.encode())


def unseal(data, context):
    return AESGCM(derive("storage")).decrypt(data[:12], data[12:], context.encode()).decode()


def panel_identity(key, profile):
    return json.dumps(
        [
            key,
            profile["scheme"],
            profile["host"],
            profile["port"],
            profile["base_path"],
            profile["auth_type"],
            profile["login"],
        ]
    )


async def save_profile(conn, key, origin, profile, exits):
    prev = await conn.fetchrow("SELECT * FROM imperia_node_profiles WHERE node_id=$1", key)
    old = json.loads(prev["settings"]) if prev else {}
    new = profile.public()
    new["host"] = new["host"] or urlsplit(origin).hostname
    if new["host"] == new["bek_host"]:
        raise ValueError("Back must be distinct")
    new["base_path"] = new["base_path"].strip("/")
    if (
        prev
        and prev["bek_up_at"]
        and any(old.get(k) != new[k] for k in ("host", "bek_host", "bek_ssh_port", "via_exit"))
    ):
        raise ValueError("Disconnect active back first")
    identity = panel_identity(key, new)
    cred = None
    if not profile.clear_credentials:
        secret = profile.api_token if profile.auth_type == "token" else profile.password
        if secret:
            cred = seal(secret.get_secret_value(), identity)
        elif old and panel_identity(key, old) == identity:
            cred = prev["credentials"]
    if exits and (not profile.is_origin or key in exits or len(set(exits)) != len(exits)):
        raise ValueError("Invalid origin")
    if exits and len(exits) != await conn.fetchval(
        """SELECT count(*) FROM imperia_nodes n LEFT JOIN imperia_node_profiles p ON p.node_id=n.id
           WHERE n.id=ANY($1::bigint[]) AND NOT coalesce((p.settings->>'is_origin')::bool,false)""",
        exits,
    ):
        raise ValueError("Invalid exit")
    if profile.is_origin and await conn.fetchval(
        "SELECT EXISTS(SELECT FROM imperia_exits WHERE exit_id=$1)", key
    ):
        raise ValueError("Exit still in use")
    await conn.execute(
        """INSERT INTO imperia_node_profiles AS p(node_id,settings,credentials) VALUES($1,$2,$3)
           ON CONFLICT(node_id) DO UPDATE SET settings=excluded.settings,credentials=excluded.credentials,
           state=CASE WHEN p.settings->>'host' = excluded.settings->>'host' THEN p.state ELSE '{}' END,
           panel_proxy=CASE WHEN p.settings->>'host' = excluded.settings->>'host' THEN p.panel_proxy END""",
        key,
        json.dumps(new),
        cred,
    )
    await conn.execute("DELETE FROM imperia_exits WHERE origin_id=$1", key)
    await conn.executemany("INSERT INTO imperia_exits VALUES($1,$2)", [(key, e) for e in exits])


async def inventory(db):
    rows = await db.fetch(
        """SELECT n.*,p.settings,p.credentials IS NOT NULL AS has_credentials,p.bek_up_at,
           p.panel_proxy IS NOT NULL AS panel_proxy,p.state,
           ARRAY(SELECT exit_id FROM imperia_exits WHERE origin_id=n.id ORDER BY exit_id) exit_ids,
           ARRAY(SELECT pool_id FROM imperia_pool_members JOIN imperia_pools ON id=pool_id WHERE node_id=n.id AND NOT settings ? 'direct_node' ORDER BY pool_id) pool_ids
           FROM imperia_nodes n LEFT JOIN imperia_node_profiles p ON p.node_id=n.id ORDER BY n.id"""
    )
    items = {}
    for row in rows:
        item = dict(row)
        profile = (
            json.loads(item.pop("settings") or "{}")
            or Profile(host=urlsplit(row["origin"]).hostname).public()
        )
        item["profile"] = profile
        item["state"] = json.loads(row["state"] or "{}")
        items[row["id"]] = item
    return items


def allowed_exit(origin, key):
    return origin.get("all_exits", True) or int(key) in origin["exit_ids"]


@dataclass
class Session:
    db: object
    nodes: dict
    operator: object
    simulated: bool
    settings: dict
    gate: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(10))
    dirty: set = field(default_factory=set)


current = ContextVar("node_session", default=None)


class Settings:
    NODE_SSH_PORT = 22
    NODE_SSH_TIMEOUT = 35
    NODE_NIGHTLY_RESTART_ENABLED = False
    NODE_LIFELINE_SOCKET = "/run/xray/lifeline.sock"
    NODE_LIFELINE_PORT = 10444
    NODE_LIFELINE_PATH = "/lifeline"
    LIFELINE_EMAIL = "lifeline"
    NODE_VISION_PORT = 10443
    NODE_ORIGIN_INBOUND_BASE_PORT = 8010
    SUB_CDN_PADDING_KEY = "x_padding"

    def __getattr__(self, name):
        ctx = current.get()
        if name == "NODE_SSH_ENABLED":
            return bool(ctx)
        if ctx and name in ctx.settings:
            return ctx.settings[name]
        raise AttributeError(name)

    def lifeline_allow_domains(self):
        return current.get().settings.get("allow_domains", ["geosite:telegram"])

    def lifeline_allow_ips(self):
        return current.get().settings.get("allow_ips", ["geoip:telegram"])


config = Settings()


def synthetic(row):
    return urlsplit(row["origin"]).hostname.endswith(".invalid")


@contextmanager
def session(db, items, operator, demo, key=None):
    nodes = {
        k: dict(**item, **item["profile"], name=item["label"], is_active=item["enabled"])
        for k, item in items.items()
        if synthetic(item) == demo
    }
    settings = {
        "NODE_BRIDGE_UUID": str(UUID(bytes=derive("bridge")[:16], version=4)),
        "LIFELINE_UUID": str(UUID(bytes=derive("lifeline")[:16], version=4)),
        "SERVERS_FERNET_KEY": derive("egress").hex(),
        "EGRESS_VIA_EXIT_ENABLED": nodes.get(key, {}).get("via_exit", True),
        "EDGE_MASTER_ADDR": getattr(operator, "master", ""),
        "NODE_DEPLOY_BASE_URL": getattr(operator, "release", ""),
        "NODE_BEK_DEPLOY_BASE_URL": getattr(operator, "back_release", ""),
        **getattr(operator, "settings", {}),
    }
    ctx = Session(db, nodes, operator, demo, settings)
    token = current.set(ctx)
    try:
        yield ctx
    finally:
        current.reset(token)


async def get_pool():
    return current.get().db


async def get_server(conn, key):
    return current.get().nodes.get(int(key))


async def list_servers(conn):
    return list(current.get().nodes.values())


async def origin_server_ids(conn):
    return [k for k, s in current.get().nodes.items() if s["is_origin"] and s["enabled"]]


def resolve(host):
    ctx = current.get()
    if not ctx or not host:
        return []
    if ctx.simulated:
        return ["192.0.2." + str(1 + hashlib.sha256(host.encode()).digest()[0] % 253)]
    return getattr(ctx.operator, "addresses", {}).get(host, [])


async def set_maintenance(seconds):
    await current.get().operator.maintenance(seconds)


async def save_proxy(key, path):
    await current.get().db.execute(
        "UPDATE imperia_node_profiles SET panel_proxy=$2 WHERE node_id=$1",
        key,
        seal(path, f"proxy/{key}") if path else None,
    )


async def flush(ctx):
    for key in ctx.dirty:
        row = ctx.nodes[key]
        async with ctx.db.acquire() as conn, conn.transaction():
            if ctx.simulated and await conn.fetchval(
                """UPDATE imperia_node_profiles SET settings=jsonb_set(settings,'{inbounds}',$2::jsonb)
                   WHERE node_id=$1 AND settings->'inbounds' IS DISTINCT FROM $2::jsonb RETURNING true""",
                key,
                json.dumps(row["profile"]["inbounds"]),
            ):
                await conn.execute("UPDATE imperia_nodes SET revision=revision+1 WHERE id=$1", key)
            await conn.execute(
                "UPDATE imperia_node_profiles SET state=$2 WHERE node_id=$1",
                key,
                json.dumps(row["state"]),
            )


async def ensure_idle(conn):
    await conn.execute(
        """UPDATE imperia_operations SET finished_at=clock_timestamp(),outcome='interrupted'
           WHERE finished_at IS NULL AND started_at < clock_timestamp()-interval '30 minutes'"""
    )
    if await conn.fetchval("""SELECT EXISTS(SELECT FROM imperia_operations WHERE finished_at IS NULL)
        OR EXISTS(SELECT FROM imperia_agent_runs WHERE finished_at IS NULL
            AND started_at > clock_timestamp()-interval '5 minutes')"""):
        raise ValueError("Operation in progress")


async def memberships(conn, key, ids, previous):
    old = set(
        await conn.fetchval(
            "SELECT ARRAY(SELECT pool_id FROM imperia_pool_members JOIN imperia_pools ON id=pool_id WHERE node_id=$1 AND NOT settings ? 'direct_node')",
            key,
        )
    )
    if previous is not None and set(previous) != old:
        raise ValueError("Changed pools")
    selected = set(ids)
    if len(selected) != len(ids) or len(ids) != await conn.fetchval(
        "SELECT count(*) FROM imperia_pools WHERE id=ANY($1::bigint[]) AND NOT settings ? 'direct_node'",
        ids,
    ):
        raise ValueError("Invalid pools")
    await conn.execute(
        "UPDATE imperia_pools SET revision=revision+1 WHERE id=ANY($1::bigint[])",
        list(old ^ selected),
    )
    for pool in old - selected:
        await conn.execute(
            """DELETE FROM simulated_device_clients c USING imperia_allocations a,subscription_periods p
               WHERE p.id=a.period_id AND p.subscription_id=c.subscription_id AND a.device_num=c.device_num
               AND a.pool_id=$1 AND a.node_id=$2 AND c.node='n'||a.node_id
               AND p.starts_at<=statement_timestamp() AND statement_timestamp()<p.ends_at""",
            pool,
            key,
        )
        await conn.execute(
            "DELETE FROM imperia_pool_members WHERE pool_id=$1 AND node_id=$2", pool, key
        )
        await conn.execute(
            """UPDATE imperia_pools SET settings=jsonb_set(settings,'{connections}',
               coalesce((SELECT jsonb_agg(c) FROM jsonb_array_elements(settings->'connections') c
                      WHERE (c->>'server_id')::bigint<>$2),'[]'::jsonb))
               WHERE id=$1 AND settings ? 'connections'""",
            pool,
            key,
        )
    await conn.executemany(
        "INSERT INTO imperia_pool_members VALUES($1,$2)", [(p, key) for p in selected - old]
    )
