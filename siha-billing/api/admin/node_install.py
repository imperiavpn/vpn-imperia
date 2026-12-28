"""Independent deployment channels and import of agent enrollment data. No implicit publication."""

import asyncio
import json
import secrets
from typing import Literal
from uuid import uuid4

import bcrypt
from fastapi import APIRouter, Request
from pydantic import Field, SecretStr

from api.admin.inventory import Node, save_node
from api.customer import PrivateRoute, error
from core.cabinet import Input, Number, RecordID
from core.node_profile import Profile, Text
from stores import conn_templates, node_enroll, node_runtime as runtime

router = APIRouter(prefix="/admin/api/v1/nodes", route_class=PrivateRoute)


class Channel(Input):
    action: Literal["create", "save", "delete", "publish", "rotate", "password", "clear-password"]
    name: Text = ""
    revision: Number | None = None
    flag: Text = ""
    label: Text = ""
    enroll_ssh: bool = True
    base_url: Text = ""
    password: SecretStr | None = Field(default=None, min_length=10, max_length=72)
    confirmation: SecretStr | None = None


async def flags(db):
    rows = await db.fetch("""SELECT name,coalesce(settings->>'label',name) AS label
        FROM imperia_node_catalog WHERE kind='flag' AND settings->'enabled' IS DISTINCT FROM 'false'::jsonb
        ORDER BY settings->'sort_order',name""")
    return dict(rows)


@router.get("/channels")
async def channels(request: Request):
    rows = await request.app.state.db.fetch(
        "SELECT * FROM imperia_node_catalog WHERE kind='install' ORDER BY name"
    )
    items = []
    for r in rows:
        options = json.loads(r["settings"])
        items.append(
            dict(
                name=r["name"],
                revision=r["revision"],
                flag=options.get('flag', ''),
                label=options["label"],
                enroll_ssh=options["enroll_ssh"],
                base_url=options["base_url"],
                protected=bool(options.get("hash")),
                published=bool(options.get("published")),
            )
        )
    return {"items": items}


@router.post("/channels")
async def channel(request: Request, data: Channel):
    db = request.app.state.db
    operator = getattr(request.app.state, "node_operator", None)
    key = uuid4().hex if data.action == "create" else data.name
    options = {}
    if data.action != "create":
        raw = await db.fetchval(
            "SELECT settings FROM imperia_node_catalog WHERE kind='install' AND name=$1 AND revision=$2",
            key,
            data.revision,
        )
        if not raw:
            return error(409, "stale")
        options = json.loads(raw)
    if data.action in {"create", "save"}:
        base = data.base_url.rstrip("/")
        if base:
            from urllib.parse import urlsplit
            import re

            if not re.fullmatch(r"https://[a-z0-9.-]+(?::[0-9]{1,5})?(/[a-zA-Z0-9_-]+)*", base):
                return error(422, "invalid_url")
            from core.node_profile import validate_host

            validate_host(urlsplit(base).hostname)
        if data.flag and data.flag not in await flags(db):
            return error(422, "invalid_flag")
        options.update(flag=data.flag, label=data.label, enroll_ssh=data.enroll_ssh, base_url=base)
    token = None
    if data.action in {"create", "rotate"}:
        token = secrets.token_urlsafe(32)
        options["token"] = runtime.seal(token, "install/" + key).hex()
    if data.action in {"password", "clear-password"}:
        confirm = getattr(operator, "confirm_channel", None)
        if not confirm or not await confirm(key, data, request.state.admin):
            return error(409, "confirmation_required")
        if data.action == "password":
            if not data.password:
                return error(422, "password_required")
            secret = data.password.get_secret_value().encode()
            if len(secret) > 72:
                return error(422, "password_length")
            options["hash"] = (
                await asyncio.to_thread(bcrypt.hashpw, secret, bcrypt.gensalt())
            ).decode()
        else:
            options.pop("hash", None)
    publisher = getattr(operator, "publish_channel", None)
    if data.action == "publish" or options.get("published"):
        if not publisher:
            return error(409, "isolated")
        decision = "publish" if data.action == "publish" else "revoke"
        saved = await db.fetchval(
            "SELECT settings FROM imperia_node_catalog WHERE kind='install' AND name=$1 AND revision=$2",
            key,
            data.revision,
        )
        if not saved:
            return error(409, "stale")
        old = json.loads(saved)
        token_value = runtime.unseal(bytes.fromhex(old["token"]), "install/" + key)
        if not await publisher(decision, key, old, token_value, data.revision):
            return error(409, "publication_failed")
        options["published"] = decision == "publish"
    if data.action == "create":
        await db.execute(
            "INSERT INTO imperia_node_catalog(kind,name,settings) VALUES('install',$1,$2)",
            key,
            json.dumps(options),
        )
    elif data.action == "delete":
        if not await db.fetchval(
            "DELETE FROM imperia_node_catalog WHERE kind='install' AND name=$1 AND revision=$2 RETURNING true",
            key,
            data.revision,
        ):
            return error(409, "stale")
    elif not await db.fetchval(
        """UPDATE imperia_node_catalog SET settings=$3,revision=revision+1
           WHERE kind='install' AND name=$1 AND revision=$2 RETURNING true""",
        key,
        data.revision,
        json.dumps(options),
    ):
        return error(409, "stale")
    return {"name": key, "token": token}


class Enrollment(Input):
    kind: Literal["exit", "back"]
    revision: Number | None = None
    origin: Text = ""
    card_id: RecordID | None = None
    flag: Text = ""
    channel: Text = ""
    payload: dict


@router.post("/enroll")
async def enroll(request: Request, data: Enrollment):
    """Same validation for manually pasted enroll records and the operator's authenticated adapter."""
    existing = None
    db = request.app.state.db
    if data.card_id:
        existing = (await runtime.inventory(db)).get(data.card_id)
        if not existing or existing["revision"] != data.revision:
            return error(409, "stale")
    profile = dict(existing["profile"]) if existing else {}
    if data.kind == "back":
        if not existing:
            return error(422, "missing_exit")
        ok, _, fields = node_enroll.parse_enroll_bek(dict(data.payload, card_id=data.card_id))
        if not ok:
            return error(422, "invalid_back")
        fields.pop("card_id")
        profile.update(fields)
        name = existing["label"]
    else:
        ok, _, fields = node_enroll.parse_enroll_exit(
            dict(data.payload, card_id=data.card_id, mode="edit" if existing else "new")
        )
        if not ok:
            return error(422, "invalid_panel")
        name = fields.pop("name")
        choice = fields.pop("flag_choice")
        flag = data.flag
        if data.channel:
            config = await db.fetchval(
                "SELECT settings FROM imperia_node_catalog WHERE kind='install' AND name=$1",
                data.channel,
            )
            if not config:
                return error(409, "stale")
            flag = flag or json.loads(config).get("flag", "")
        if flag or choice:
            labels = await flags(db)
            label = (
                labels.get(flag)
                if flag
                else conn_templates.pick_flag(list(labels.values()), choice)
            )
            if not label:
                return error(422, "invalid_flag")
            profile["display_name"] = label
        extra = node_enroll.public_extra_ips(
            fields.pop("extra_ips_raw"), [fields["host"], profile.get("bek_host")]
        )
        profile["domains"] = [d for d in profile.get("domains", []) if d["label"] != "auto"] + [
            {"host": h, "label": "auto"} for h in extra
        ]
        fields.pop("mode")
        fields.pop("card_id")
        profile.update(fields, auth_type="token")
    node = Node(
        id=data.card_id,
        revision=data.revision,
        label=name[:80],
        enabled=existing["enabled"] if existing else False,
        origin=data.origin or (existing["origin"] if existing else ""),
        profile=Profile(**profile),
        exit_ids=existing["exit_ids"] if existing else [],
    )
    return await save_node(request, node)
