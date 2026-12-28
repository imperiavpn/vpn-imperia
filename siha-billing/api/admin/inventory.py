"""Versioned tariff publication and isolated 3x-ui node inventory."""

from datetime import UTC, datetime
import ipaddress
import json
from core.node_profile import PoolSettings, Profile
from stores import node_runtime as runtime
import re
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Query, Request
from pydantic import Field, field_validator, model_validator

from api.customer import PrivateRoute, error
from core import db
from stores import agent_updates, fleet
from core.admin_access import FULL
from core.cabinet import Input, Number, RecordID
from core.subscriptions import Tariff, Tier
from panel.imperia_local import LocalNodes
from panel.subscription_json import Source, aggregate

router = APIRouter(prefix="/admin/api/v1", route_class=PrivateRoute)


class Price(Input):
    device_limit: Number
    total_kopecks: Annotated[int, Field(strict=True, gt=0, lt=2**53)]


class Plan(Input):
    direct_ids: list[RecordID] | None = Field(default=None, max_length=100)
    previous: RecordID | None = None
    pool_ids: list[RecordID] | None = Field(default=None, max_length=100)
    name: str = Field(min_length=1, max_length=100)
    duration_days: Number = Field(le=3650)
    base_tickets: int = Field(strict=True, ge=0, lt=2**31)
    is_active: bool = Field(strict=True)
    tiers: list[Price] = Field(min_length=1, max_length=100)

    def tariff(self):
        if "\0" in self.name:
            raise ValueError("Invalid name")
        return Tariff(
            self.name,
            self.duration_days,
            tuple(Tier(t.device_limit, t.total_kopecks) for t in self.tiers),
            self.base_tickets,
        )


@router.get("/tariffs")
async def plans(request: Request):
    rows = await request.app.state.db.fetch(
        """SELECT t.id,t.name,t.duration_days,t.base_tickets,t.is_active,p.device_limit,p.total_kopecks,
            ARRAY(SELECT b.pool_id FROM imperia_tariff_pools b JOIN imperia_pools g ON g.id=b.pool_id
                  WHERE b.tariff_id=t.id AND NOT (g.settings ? 'direct_node') ORDER BY position) AS pool_ids,
            ARRAY(SELECT (g.settings->>'direct_node')::bigint FROM imperia_tariff_pools b
                  JOIN imperia_pools g ON g.id=b.pool_id WHERE b.tariff_id=t.id AND g.settings ? 'direct_node'
                  ORDER BY position) AS direct_ids
           FROM tariffs t JOIN tariff_tiers p ON t.id=p.tariff_id
           WHERE NOT t.is_trial AND NOT t.superseded
           ORDER BY t.is_active DESC,t.duration_days,t.id,p.device_limit"""
    )
    items = {}
    for row in rows:
        plan = items.setdefault(
            row["id"],
            {
                k: row[k]
                for k in (
                    "id",
                    "name",
                    "duration_days",
                    "base_tickets",
                    "is_active",
                    "pool_ids",
                    "direct_ids",
                )
            },
        )
        plan.setdefault("tiers", []).append(
            dict(device_limit=row["device_limit"], total_kopecks=row["total_kopecks"])
        )
    return {"items": list(items.values())}


@router.post("/tariffs")
async def publish(request: Request, data: Plan):
    try:
        tariff = data.tariff()
    except ValueError:
        return error(422, "invalid_tiers")
    async with request.app.state.db.acquire() as conn, conn.transaction():
        await conn.execute(fleet.LOCK)
        key = await conn.fetchval(
            "SELECT public.publish_tariff($1,$2,$3,$4,$5,$6,$7)",
            data.previous,
            tariff.name,
            tariff.duration_days,
            tariff.base_tickets,
            data.is_active,
            [t.device_limit for t in tariff.tiers],
            [t.total_kopecks for t in tariff.tiers],
        )
        if key:
            ids = data.pool_ids
            if ids is None and data.previous:
                ids = await conn.fetchval(
                    "SELECT ARRAY(SELECT pool_id FROM imperia_tariff_pools WHERE tariff_id=$1 ORDER BY position)",
                    data.previous,
                )
            if data.direct_ids is not None:
                ids = list(ids or [])
                if data.pool_ids is None:
                    ids = list(
                        await conn.fetchval(
                            "SELECT ARRAY(SELECT id FROM unnest($1::bigint[]) WITH ORDINALITY t(g,ord) JOIN imperia_pools ON id=g WHERE NOT settings ? 'direct_node' ORDER BY ord)",
                            ids,
                        )
                    )
                ids.extend(await fleet.direct(conn, data.direct_ids))
            await fleet.bind(conn, key, ids or [])
    return {"id": key} if key else error(409, "stale")


class Node(Input):
    profile: Profile | None = None
    exit_ids: list[RecordID] | None = Field(default=None, max_length=1000)
    pool_ids: list[RecordID] | None = Field(default=None, max_length=1000)
    previous_pools: list[RecordID] | None = Field(default=None, max_length=1000)
    id: RecordID | None = None
    revision: Number | None = None
    label: str = Field(min_length=1, max_length=80)
    origin: str = Field(max_length=270)
    enabled: bool = Field(strict=True)

    @model_validator(mode="after")
    def version(self):
        if (
            not self.label.strip()
            or "\0" in self.label
            or (self.id is None) != (self.revision is None)
        ):
            raise ValueError("Missing version or name")
        return self

    @field_validator("origin")
    @classmethod
    def endpoint(cls, value):
        # Parse a host and an optional port only. No path, token, userinfo, redirects or DNS.
        match = re.fullmatch(r"https://([a-z0-9.-]{1,253})(?::([1-9][0-9]{0,4}))?/?", value.lower())
        if not match:
            raise ValueError("Invalid origin")
        host, port = match[1], int(match[2] or 443)
        if port > 65535:
            raise ValueError("Invalid port")
        try:
            ip = ipaddress.IPv4Address(host)
        except ValueError:
            if not re.fullmatch(
                r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host
            ) or host.endswith((".localhost", ".local", ".internal")):
                raise ValueError("Invalid domain") from None
        else:
            if not ip.is_global or ip.is_multicast:
                raise ValueError("Expected public address")
        return "https://" + host + (f":{port}" if port != 443 else "")


class Check(Input):
    id: RecordID
    revision: Number


@router.get("/nodes")
async def nodes(request: Request):
    rows = (await fleet.loads(request.app.state.db, datetime.now(UTC))).values()
    keys = ("id", "label", "enabled", "status", "checked_at", "clients", "traffic")
    full = request.state.admin.role == FULL
    if not full:
        return {"items": [{k: row[k] for k in keys} for row in rows]}
    details = await runtime.inventory(request.app.state.db)
    return {"items": [dict(row) | details[row["id"]] for row in rows if row["id"] in details]}


@router.post("/nodes")
async def save_node(request: Request, data: Node):
    values = data.label.strip(), data.origin, data.enabled
    async with request.app.state.db.acquire() as conn, conn.transaction():
        await conn.execute(fleet.LOCK)
        await runtime.ensure_idle(conn)
        if data.id is None:
            key = await conn.fetchval(
                "INSERT INTO imperia_nodes(label,origin,enabled) VALUES($1,$2,$3) RETURNING id",
                *values,
            )
        else:
            old = await conn.fetchrow(
                "SELECT origin,enabled FROM imperia_nodes WHERE id=$1", data.id
            )
            key = await conn.fetchval(
                """UPDATE imperia_nodes SET label=$1,origin=$2,enabled=$3,revision=revision+1,
                   checked_at=NULL,status='unknown' WHERE id=$4 AND revision=$5 RETURNING id""",
                *values,
                data.id,
                data.revision,
            )
            if key and (not data.enabled or old["origin"] != data.origin):
                if old["origin"] != data.origin:
                    await conn.execute("DELETE FROM imperia_traffic WHERE node_id=$1", key)
                await conn.execute("DELETE FROM imperia_allocations WHERE node_id=$1", key)
                await conn.execute("DELETE FROM simulated_device_clients WHERE node=$1", f"n{key}")
        if not key:
            return error(409, "stale")
        if data.profile or data.id is None or old["origin"] != data.origin:
            await runtime.save_profile(
                conn, key, data.origin, data.profile or Profile(), data.exit_ids or []
            )
        elif data.exit_ids is not None:
            raise ValueError("Profile required")
        if data.pool_ids is not None:
            await runtime.memberships(conn, key, data.pool_ids, data.previous_pools)
    return {"id": key}


async def probe(row, bindings):
    """Only operator-provisioned control clients can cross the transport boundary."""
    if not row["enabled"]:
        return "disabled"
    origin = row["origin"]
    if origin == "https://demo.invalid":
        source = Source("demo", "Demo", origin, "fixture", uuid4())
        transport = LocalNodes().transport([source])
        success = "simulated"
    else:
        binding = bindings.get(origin)
        if not binding:
            return "isolated"
        source, transport_factory = binding
        if source.origin != origin or (source.node_id and source.node_id != row["id"]):
            return "isolated"
        transport = transport_factory()
        success = "ready"
    profiles = await aggregate([source], transport=transport)
    return success if profiles else "failed"


@router.post("/nodes/check")
async def check_node(request: Request, data: Check):
    db = request.app.state.db
    row = await db.fetchrow(
        "SELECT * FROM imperia_nodes WHERE id=$1 AND revision=$2", data.id, data.revision
    )
    if not row:
        return error(409, "stale")
    status = await probe(row, getattr(request.app.state, "node_probes", {}))
    updated = await db.fetchval(
        """UPDATE imperia_nodes SET status=$1,checked_at=clock_timestamp()
           WHERE id=$2 AND revision=$3 RETURNING true""",
        status,
        data.id,
        data.revision,
    )
    return {"status": status} if updated else error(409, "stale")


class Pool(Input):
    settings: PoolSettings | None = None
    id: RecordID | None = None
    revision: Number | None = None
    label: str = Field(min_length=1, max_length=80)
    node_ids: list[RecordID] = Field(max_length=1000)


class Overrides(Input):
    subscription_id: RecordID
    pool_ids: list[RecordID] = Field(max_length=100)


@router.get("/pools")
async def pools(request: Request):
    rows = await request.app.state.db.fetch(
        """SELECT p.*,ARRAY(SELECT node_id FROM imperia_pool_members m WHERE m.pool_id=p.id
                            ORDER BY node_id) AS node_ids FROM imperia_pools p WHERE NOT p.settings ? 'direct_node' ORDER BY p.id"""
    )
    full = request.state.admin.role == FULL
    items = []
    for row in rows:
        item = dict(row)
        settings = json.loads(item.pop("settings"))
        if full:
            item["settings"] = settings
        items.append(item)
    return {"items": items}


@router.post("/pools")
async def save_pool(request: Request, data: Pool):
    ids, label = data.node_ids, data.label.strip()
    if data.settings:
        for c in data.settings.connections:
            if c.server_id not in ids:
                return error(422, "invalid_pool")
    if (
        not label
        or "\0" in label
        or len(set(ids)) != len(ids)
        or (data.id is None) != (data.revision is None)
    ):
        return error(422, "invalid_pool")
    async with request.app.state.db.acquire() as conn, conn.transaction():
        await conn.execute(fleet.LOCK)
        if await conn.fetchval(
            "SELECT count(*) FROM imperia_nodes WHERE id=ANY($1::bigint[])", ids
        ) != len(ids):
            return error(409, "stale")
        if data.settings and data.settings.pool_kind == "lifeline":
            if data.id and await conn.fetchval(
                """SELECT EXISTS(SELECT FROM imperia_tariff_pools WHERE pool_id=$1)
                    OR EXISTS(SELECT FROM imperia_subscription_pools WHERE pool_id=$1)""",
                data.id,
            ):
                return error(409, "pool_in_use")
            if data.settings.lifeline_enabled and await conn.fetchval(
                """SELECT EXISTS(SELECT FROM imperia_pools WHERE settings->>'pool_kind'='lifeline'
                   AND settings->>'lifeline_enabled'='true' AND id IS DISTINCT FROM $1)""",
                data.id,
            ):
                return error(409, "lifeline_exists")
        if data.id is None:
            key = await conn.fetchval(
                "INSERT INTO imperia_pools(label) VALUES($1) RETURNING id", label
            )
        else:
            key = await conn.fetchval(
                """UPDATE imperia_pools SET label=$1,revision=revision+1
                   WHERE id=$2 AND revision=$3 AND NOT settings ? 'direct_node' RETURNING id""",
                label,
                data.id,
                data.revision,
            )
            if not key:
                return error(409, "stale")
            await conn.execute(
                """DELETE FROM simulated_device_clients c USING imperia_allocations a,subscription_periods p
                   WHERE p.id=a.period_id AND p.subscription_id=c.subscription_id AND a.device_num=c.device_num
                     AND c.node='n'||a.node_id AND a.pool_id=$1 AND NOT(a.node_id=ANY($2::bigint[]))
                     AND p.starts_at<=statement_timestamp() AND statement_timestamp()<p.ends_at""",
                key,
                ids,
            )
            await conn.execute(
                "DELETE FROM imperia_pool_members WHERE pool_id=$1 AND NOT(node_id=ANY($2::bigint[]))",
                key,
                ids,
            )
        if data.settings is not None:
            await conn.execute(
                "UPDATE imperia_pools SET settings=$2 WHERE id=$1",
                key,
                data.settings.model_dump_json(),
            )
        await conn.executemany(
            "INSERT INTO imperia_pool_members(pool_id,node_id) VALUES($1,$2) ON CONFLICT DO NOTHING",
            [(key, n) for n in ids],
        )
    return {"id": key}


@router.post("/pools/delete")
async def delete_pool(request: Request, data: Check):
    async with request.app.state.db.acquire() as conn, conn.transaction():
        await conn.execute(fleet.LOCK)
        if await conn.fetchval(
            """SELECT EXISTS(SELECT FROM imperia_tariff_pools WHERE pool_id=$1)
               OR EXISTS(SELECT FROM imperia_subscription_pools WHERE pool_id=$1)""",
            data.id,
        ):
            return error(409, "pool_in_use")
        removed = await conn.fetchval(
            "DELETE FROM imperia_pools WHERE id=$1 AND revision=$2 RETURNING true",
            data.id,
            data.revision,
        )
    return {"ok": True} if removed else error(409, "stale")


@router.get("/pools/subscription")
async def subscription_pools(
    request: Request, subscription_id: Annotated[int, Query(gt=0, lt=2**63)]
):
    row = await request.app.state.db.fetchrow(
        """SELECT s.id,ARRAY(SELECT pool_id FROM imperia_subscription_pools
               WHERE subscription_id=s.id ORDER BY position) AS pool_ids,
               ARRAY(SELECT pool_id FROM imperia_tariff_pools b JOIN subscription_periods t
               ON b.tariff_id=t.tariff_id WHERE t.subscription_id=s.id AND t.starts_at<=statement_timestamp() AND statement_timestamp()<t.ends_at
               ORDER BY b.position) AS inherited
           FROM subscriptions s WHERE s.id=$1""",
        subscription_id,
    )
    return dict(row) if row else error(404, "not_found")


@router.post("/pools/subscription")
async def set_subscription_pools(request: Request, data: Overrides):
    sid, ids = data.subscription_id, data.pool_ids
    async with request.app.state.db.acquire() as conn, conn.transaction():
        uid = await conn.fetchval("SELECT user_id FROM subscriptions WHERE id=$1", sid)
        if uid is None:
            return error(404, "not_found")
        await db.lock_user(conn, uid)
        await conn.execute(fleet.LOCK)
        if len(set(ids)) != len(ids) or len(ids) != await conn.fetchval(
            "SELECT count(*) FROM imperia_pools WHERE id=ANY($1::bigint[]) AND settings->>'pool_kind' IS DISTINCT FROM 'lifeline'",
            ids,
        ):
            return error(422, "invalid_pool")
        await conn.execute("DELETE FROM imperia_subscription_pools WHERE subscription_id=$1", sid)
        await conn.executemany(
            "INSERT INTO imperia_subscription_pools(subscription_id,pool_id,position) VALUES($1,$2,$3)",
            [(sid, p, i) for i, p in enumerate(ids)],
        )
        await conn.execute(
            """DELETE FROM imperia_allocations WHERE period_id IN
               (SELECT id FROM subscription_periods WHERE subscription_id=$1)""",
            sid,
        )
        await conn.execute("DELETE FROM simulated_device_clients WHERE subscription_id=$1", sid)
        await conn.execute(
            """UPDATE subscription_devices SET generation=generation+1,rotated_at=NULL,sync_pending=true
               WHERE subscription_id=$1 AND state='active'""",
            sid,
        )
        await conn.execute(
            "UPDATE subscription_access SET next_check_at=now() WHERE subscription_id=$1", sid
        )
    return {"ok": True}


@router.post("/nodes/delete")
async def delete_node(request: Request, data: Check):
    async with request.app.state.db.acquire() as conn, conn.transaction():
        await conn.execute(fleet.LOCK)
        await runtime.ensure_idle(conn)
        if await conn.fetchval(
            "SELECT bek_up_at FROM imperia_node_profiles WHERE node_id=$1", data.id
        ):
            return error(409, "disconnect_back")
        if not await conn.fetchval(
            "SELECT true FROM imperia_nodes WHERE id=$1 AND revision=$2", data.id, data.revision
        ):
            return error(409, "stale")
        await runtime.memberships(conn, data.id, [], None)
        await conn.execute(
            "UPDATE imperia_nodes SET revision=revision+1 WHERE id IN (SELECT origin_id FROM imperia_exits WHERE exit_id=$1)",
            data.id,
        )
        removed = await conn.fetchval(
            "DELETE FROM imperia_nodes WHERE id=$1 AND revision=$2 RETURNING true",
            data.id,
            data.revision,
        )
        if removed:
            await conn.execute("DELETE FROM simulated_device_clients WHERE node=$1", f"n{data.id}")
            await conn.execute("DELETE FROM imperia_node_catalog WHERE kind='agent-pin' AND name=ANY($1::text[])",
                               [str(data.id), str(-data.id)])
    from stores.provision import Operator
    op = getattr(request.app.state, "node_operator", None)
    if removed and isinstance(op, Operator):
        await op.reload(request.app.state.db)
    return {"ok": True} if removed else error(409, "stale")


@router.get("/nodes/updates")
async def last_run(request: Request):
    return await agent_updates.latest(request.app.state.db)


@router.post("/nodes/update-agents")
async def update_agents(request: Request, data: Input):
    state = request.app.state
    return await agent_updates.update_all(
        state.db,
        request.state.admin.telegram_id,
        getattr(state, "agent_targets", {}),
        getattr(state, "node_operator", None),
    )


@router.post("/nodes/test-panel")
async def test_panel(request: Request, data: Node):
    """Test the unsaved form, without carrying stored credentials to another endpoint."""
    import httpx
    from urllib.parse import urlsplit
    from panel.node_control import inspect_panel

    db = request.app.state.db
    operator = getattr(request.app.state, "node_operator", None)
    profile = data.profile or Profile()
    settings = profile.public()
    settings["host"] = settings["host"] or urlsplit(data.origin).hostname
    settings["base_path"] = settings["base_path"].strip("/")
    key = data.id or 0
    if key:
        saved = (await runtime.inventory(db)).get(key)
        if not saved or data.revision != saved["revision"]:
            return error(409, "stale")
        if data.origin != saved["origin"] or runtime.panel_identity(
            key, saved["profile"]
        ) != runtime.panel_identity(key, settings):
            key = 0
    row = dict(id=key, profile=settings, label=data.label, origin=data.origin, enabled=True)
    demo = runtime.synthetic(row)
    credential = profile.api_token or profile.password
    with runtime.session(db, {key: row}, operator, demo, key) as ctx:
        try:
            result = await inspect_panel(
                ctx.nodes[key], credential.get_secret_value() if credential else None
            )
        except PermissionError:
            return {"outcome": "isolated", "result": {"ok": False, "error": "isolated"}}
        except (ValueError, httpx.HTTPError):
            return {"outcome": "failed", "result": {"ok": False}}
        return {"outcome": "simulated" if demo else "applied", "result": result}
