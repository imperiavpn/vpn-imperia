"""Short-lived installation tickets. Operator auth and node callbacks never share a credential."""

import asyncio
import copy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import hmac
import json
import re
import secrets
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Request, Response
from pydantic import Field, SecretStr

from api.customer import PrivateRoute, error
from core.cabinet import Input, RecordID
from core.node_profile import Profile
from panel.subscription_json import aggregate
from stores import fleet, node_runtime as runtime, node_orchestrator as plan
from stores.provision import Operator, SITE, check_peer

router = APIRouter(route_class=PrivateRoute)
ADMIN = "/admin/api/v1/nodes/bootstrap"
CALLBACKS = {"/node/v1/" + route for route in ("claim", "archive", "finish", "receipt")}


class Issue(Input):
    action: Literal["create", "revoke"]
    name: str = Field(default="", pattern=r"^[a-f0-9]{32}$")
    label: str = Field(default="", max_length=70, pattern=r"^[^\x00-\x1f]*$")
    country: str = Field(default="", max_length=128, pattern=r"^[^\x00-\x1f]*$")
    role: Literal["exit", "origin", "back"] = "exit"
    parent: RecordID | None = None


class Join(Input):
    pin: str = Field(max_length=100)
    port: int = Field(strict=True, ge=1, le=65535)
    arch: Literal["amd64", "arm64"]
    nonce: str = Field(pattern=r"^[a-f0-9]{64}$")
    path: str = Field(default="", pattern=r"^[a-f0-9]{32}$")
    api: SecretStr | None = Field(default=None, max_length=256)
    sub: str = Field(default="", pattern=r"^[a-f0-9]{32}$")
    uuid: UUID | None = None


def command(token, checksum):
    if not re.fullmatch(r"[a-f0-9]{64}", checksum):
        raise ValueError("Invalid installer checksum")
    return (
        " bash -c 'set -eu; umask 077; f=$(mktemp /tmp/imperia.XXXXXXXXXX); trap \"rm -f -- $f\" EXIT; "
        f"curl -q -4fsS --proto =https --max-time 60 {SITE}/bootstrap.sh -o \"$f\"; "
        f'echo "{checksum}  $f" | sha256sum -c -; bash "$f"\' <<< "{token}"'
    )


def now():
    return datetime.now(UTC)


def current(row):
    data = json.loads(row["settings"])
    if data["state"] in {"new", "claimed"} and datetime.fromisoformat(data["expires"]) <= now():
        data["state"] = "expired"
    return data


@router.get(ADMIN)
async def tickets(request: Request):
    db = request.app.state.db
    op = getattr(request.app.state, "node_operator", None)
    if not isinstance(op, Operator):
        return {"items": [], "public_key": "", "parents": []}
    parents = await db.fetch("""SELECT n.id,n.label FROM imperia_nodes n
        JOIN imperia_node_profiles p ON p.node_id=n.id
        JOIN imperia_node_catalog c ON c.kind='agent-pin' AND c.name=n.id::text
        WHERE p.settings->>'is_origin'='false' AND p.settings->>'bek_host'=''
        ORDER BY n.id""")
    items = []
    for row in await db.fetch("""SELECT name,settings FROM imperia_node_catalog
        WHERE kind='bootstrap' ORDER BY settings->>'expires' DESC LIMIT 100"""):
        data = current(row)
        items.append(
            {
                "name": row["name"],
                **{
                    k: data.get(k)
                    for k in ("label", "country", "role", "state", "expires", "node", "parent")
                },
            }
        )
    return {"items": items, "public_key": op.public_key, "parents": [dict(p) for p in parents]}


@router.post(ADMIN)
async def issue(request: Request, data: Issue):
    db = request.app.state.db
    op = getattr(request.app.state, "node_operator", None)
    if not isinstance(op, Operator):
        return error(409, "isolated")
    if data.action == "revoke":
        if not await db.fetchval(
            """DELETE FROM imperia_node_catalog
            WHERE kind='bootstrap' AND name=$1 AND settings->>'state'<>'done' RETURNING true""",
            data.name,
        ):
            return error(409, "stale")
        return {"ok": True}
    if (
        not data.country.strip()
        or not data.label.strip()
        or (data.role == "back") != bool(data.parent)
    ):
        return error(422, "invalid_request")
    if data.parent and (
        data.parent not in op.ssh
        or not await db.fetchval(
            """SELECT EXISTS(SELECT FROM imperia_node_profiles WHERE node_id=$1
           AND settings->>'is_origin'='false' AND settings->>'bek_host'='')""",
            data.parent,
        )
    ):
        return error(409, "stale")
    key = uuid4().hex
    token = key + "." + secrets.token_urlsafe(32)
    expires = (now() + timedelta(hours=1)).isoformat()
    ticket = dict(
        label=data.label.strip(),
        country=data.country.strip(),
        role=data.role,
        parent=data.parent,
        expires=expires,
        state="new",
        digest=sha256(token.encode()).hexdigest(),
    )
    line = command(token, op.checksum)
    await db.execute(
        "INSERT INTO imperia_node_catalog(kind,name,settings) VALUES('bootstrap',$1,$2)",
        key,
        json.dumps(ticket),
    )
    return {"command": line, "name": key, "expires": expires}


def authorize(ticket, token, host, data, master, action):
    if ticket["state"] not in ("new", "claimed") or not hmac.compare_digest(
        ticket["digest"], sha256(token.encode()).hexdigest()
    ):
        raise PermissionError
    check_peer(host, data.pin, master)
    peer = dict(
        host=host,
        port=data.port,
        pin=data.pin,
        arch=data.arch,
        proof=sha256(data.nonce.encode()).hexdigest(),
    )
    if ticket["state"] == "new":
        if action != "claim":
            raise PermissionError
        ticket.update(state="claimed", peer=peer)
    elif peer != ticket["peer"]:
        raise PermissionError


async def store_pin(conn, key, spec):
    encrypted = runtime.seal(json.dumps(spec), f"pin/{key}").hex()
    await conn.execute(
        """INSERT INTO imperia_node_catalog(kind,name,settings)
        VALUES('agent-pin',$1,$2) ON CONFLICT(kind,name) DO UPDATE SET settings=excluded.settings""",
        str(key),
        json.dumps({"sealed": encrypted}),
    )


async def register(conn, db, op, ticket, data):
    peer = ticket["peer"]
    host = peer["host"]
    spec = dict(host=host, port=data.port, pin=data.pin, origin=f"https://{host}:2096")
    fresh = Operator(op.master, op.public_key, op.checksum)
    if not (await fresh.bind(-1, spec).execute("ping", 10)).ok:
        raise OSError("Agent unavailable")
    await conn.execute(fleet.LOCK)
    await runtime.ensure_idle(conn)
    if await conn.fetchval(
        """SELECT EXISTS(SELECT FROM imperia_node_profiles
            WHERE settings->>'host'=$1 OR settings->>'bek_host'=$1)""",
        host,
    ):
        raise ValueError("Already registered")
    if ticket["role"] == "back":
        key = ticket["parent"]
        items = await runtime.inventory(conn)
        row = items.get(key)
        if (
            not row
            or row["profile"]["is_origin"]
            or row["profile"]["bek_host"]
            or key not in op.ssh
        ):
            raise ValueError("Invalid exit")
        p = row["profile"]
        if p["host"] != op.ssh[key].host:
            raise ValueError("Exit changed")
        p.update(bek_host=host, bek_name=ticket["label"], bek_ssh_port=data.port, via_exit=False)
        await runtime.save_profile(conn, key, row["origin"], Profile(**p), row["exit_ids"])
        fresh = copy.copy(op)
        fresh.ssh, fresh.addresses = op.ssh.copy(), op.addresses.copy()
        fresh.bind(-key, spec)
        await store_pin(conn, -key, spec)
        with runtime.session(db, items, fresh, False, key):
            result = await plan.push_egress_back(key, dry_run=False)
            if not result.get("ok"):
                await plan.push_egress_back(key, dry_run=False, remove=True)
                raise OSError("IPIP failed")
        await conn.execute("UPDATE imperia_node_profiles SET bek_up_at=now() WHERE node_id=$1", key)
        await conn.execute("UPDATE imperia_nodes SET revision=revision+1 WHERE id=$1", key)
    else:
        if not (data.path and data.api and data.uuid and data.sub):
            raise ValueError("Incomplete panel")
        profile = Profile(
            host=host,
            client_host=host,
            display_name=ticket["country"],
            base_path=data.path,
            auth_type="token",
            api_token=data.api,
            is_origin=ticket["role"] == "origin",
            ssh_host=host,
            ssh_port=data.port,
            ssh_user="root",
            agent_profile="imperia",
            via_exit=False,
        )
        key = await conn.fetchval(
            """INSERT INTO imperia_nodes(label,origin,enabled)
            VALUES($1,$2,true) RETURNING id""",
            ticket["label"],
            spec["origin"],
        )
        await runtime.save_profile(conn, key, spec["origin"], profile, [])
        spec.update(
            identity=runtime.panel_identity(key, profile.public()),
            sub=data.sub,
            uuid=str(data.uuid),
        )
        fresh.bind(key, spec)
        src, transport = fresh.probes[spec["origin"]]
        if not await aggregate([src], transport=transport()):
            raise OSError("JSON not ready")
        await store_pin(conn, key, spec)
        await conn.execute(
            "UPDATE imperia_nodes SET status='ready',checked_at=now() WHERE id=$1", key
        )
    return key


@router.post("/node/v1/claim")
@router.post("/node/v1/archive")
@router.post("/node/v1/receipt")
@router.post("/node/v1/finish")
async def bootstrap(request: Request, data: Join):
    db = request.app.state.db
    op = getattr(request.app.state, "node_operator", None)
    auth = request.headers.get("authorization", "")
    if not isinstance(op, Operator) or not re.fullmatch(
        r"Bearer [0-9a-f]{32}\.[\w-]{43}", auth, re.ASCII
    ):
        raise PermissionError
    token = auth[7:]
    key = token[:32]
    host = request.headers.get("x-real-ip", "")
    action = request.url.path.rsplit("/", 1)[1]
    async with db.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            """SELECT settings FROM imperia_node_catalog
            WHERE kind='bootstrap' AND name=$1 FOR UPDATE""",
            key,
        )
        if not row:
            raise PermissionError
        ticket = current(row)
        # A firewall reload can interrupt the final HTTP response. Only the original
        # installer may retrieve its acknowledgement. Never execute finish twice.
        receipt = sha256(f"{token}:{data.nonce}:{host}:{data.pin}".encode()).hexdigest()
        if action == "receipt":
            if (
                ticket["state"] != "done"
                or datetime.fromisoformat(ticket["expires"]) <= now()
                or not hmac.compare_digest(ticket.get("receipt", ""), receipt)
            ):
                raise PermissionError
            return {"ok": True, "id": ticket["node"]}
        authorize(ticket, token, host, data, op.master, action)
        if action == "archive":
            return Response(
                headers={"X-Accel-Redirect": f"/_imperia/x-ui-linux-{data.arch}.tar.gz"}
            )
        if action == "claim":
            result = dict(
                role=ticket["role"], host=host, public_key=op.public_key, master=op.master
            )
        else:
            try:
                async with conn.transaction(), asyncio.timeout(135):
                    node = await register(conn, db, op, ticket, data)
            except OSError:
                return error(502, "agent_or_ipip_unavailable")
            ticket.pop("digest")
            ticket.pop("peer")
            ticket.update(state="done", node=node, receipt=receipt)
            result = {"ok": True, "id": node}
        await conn.execute(
            """UPDATE imperia_node_catalog SET settings=$2,revision=revision+1
            WHERE kind='bootstrap' AND name=$1""",
            key,
            json.dumps(ticket),
        )
    if action == "finish":
        await op.reload(db)
    return result
