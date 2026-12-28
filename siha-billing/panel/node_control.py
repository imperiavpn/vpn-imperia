"""Control plane for operator-pinned 3x-ui transports. Never follow panel redirects."""

import asyncio
from contextlib import asynccontextmanager
import json
import secrets

import httpx

from stores import conn_templates, node_runtime as runtime


@asynccontextmanager
async def connect(server, secret=None):
    ctx = runtime.current.get()
    profile = server["profile"]
    key = server["id"]
    binding = getattr(ctx.operator, "panels", {}).get(key)
    identity = runtime.panel_identity(key, profile)
    if not binding or binding.identity != identity or binding.origin != server["origin"]:
        raise PermissionError("isolated")
    if not secret:
        data = await ctx.db.fetchval(
            "SELECT credentials FROM imperia_node_profiles WHERE node_id=$1", key
        )
        if not data:
            raise ValueError("Missing credentials")
        secret = runtime.unseal(data, identity)
    url = f'{profile["scheme"]}://{profile["host"]}:{profile["port"]}/{profile["base_path"].strip("/")}'
    proxy = await ctx.db.fetchval(
        "SELECT panel_proxy FROM imperia_node_profiles WHERE node_id=$1", key
    )
    if proxy:
        url = f'https://{profile["host"]}/' + runtime.unseal(proxy, f"proxy/{key}")
    async with httpx.AsyncClient(
        base_url=url.rstrip("/") + "/",
        trust_env=False,
        follow_redirects=False,
        timeout=5,
        transport=binding.transport(),
    ) as client:
        if profile["auth_type"] == "token":
            client.headers["Authorization"] = "Bearer " + secret
        else:
            resp = await client.post(
                "login", data={"username": profile["login"], "password": secret}
            )
            if not resp.raise_for_status().json().get("success"):
                raise ValueError("Login failed")
        yield client


async def inbounds(client):
    response = await client.get("panel/api/inbounds/list")
    payload = response.raise_for_status().json()
    if not payload.get("success") or not isinstance(payload.get("obj"), list):
        raise ValueError("Panel unavailable")
    return payload["obj"]


async def add_bridge_client(server, *, port, uuid, email="bridge-vision", flow="xtls-rprx-vision"):
    ctx = runtime.current.get()
    if ctx.simulated:
        return True, "Имитатор"
    for attempt in range(8):
        try:
            async with connect(server) as client:
                inbound = next((i for i in await inbounds(client) if int(i["port"]) == port), None)
                if inbound:
                    settings = inbound["settings"]
                    if isinstance(settings, str):
                        settings = json.loads(settings)
                    for existing in settings.get("clients", []):
                        if existing.get("email") == email:
                            return existing.get("id") == uuid, "Уже зарегистрирован"
                    payload = {
                        "id": uuid,
                        "email": email,
                        "flow": flow,
                        "enable": True,
                        "limitIp": 0,
                        "expiryTime": 0,
                        "totalGB": 0,
                        "subId": secrets.token_hex(8),
                        "auth": secrets.token_hex(16),
                        "password": secrets.token_hex(16),
                        "security": "auto",
                    }
                    response = await client.post(
                        "panel/api/clients/add",
                        json={"client": payload, "inboundIds": [int(inbound["id"])]},
                    )
                    if response.raise_for_status().json().get("success"):
                        return True, "OK"
        except (httpx.HTTPError, ValueError):
            pass
        if attempt < 7:
            await asyncio.sleep(1.5)
    return False, "Проверьте клиента моста в 3x-ui"


async def inspect_panel(row, secret=None):
    if runtime.current.get().simulated:
        entries = row["inbounds"] or [{"id": 1, "port": 443, "protocol": "vless", "remark": "Demo"}]
    else:
        async with connect(row, secret) as client:
            entries = await inbounds(client)
    result = []
    for i in entries:
        stream = i.get("streamSettings") or {}
        if isinstance(stream, str):
            stream = json.loads(stream)
        result.append(
            dict(
                id=i["id"],
                protocol=i.get("protocol") or "vless",
                remark=i.get("remark") or "",
                network=stream.get("network") or i.get("network") or "tcp",
                security=stream.get("security") or i.get("security") or "",
                port=i.get("panel_port") or i.get("port"),
                enable=i.get("enable", i.get("enabled", True)),
                up=i.get("up", 0),
                down=i.get("down", 0),
            )
        )
    return {"ok": True, "inbounds": result}


async def apply_templates(row, templates, dry):
    ctx = runtime.current.get()
    existing = (await inspect_panel(row))["inbounds"]
    ports = {t["port"] for t in existing}
    markers = set(row["state"].get("templates", [])) if ctx.simulated else set()
    added, skipped = [], []
    for name, item in sorted(
        templates.items(), key=lambda kv: (kv[1].get("sort_order", 0), int(kv[0]))
    ):
        marker = "@tpl" + name
        if (
            not item.get("enabled", True)
            or item["port"] in ports
            or name in markers
            or any(str(t["remark"]).endswith(marker) for t in existing)
        ):
            skipped.append(name)
            continue
        payload = conn_templates.panel_payload(item, name, row)
        if not dry:
            if ctx.simulated:
                row["state"].setdefault("templates", []).append(name)
                stream = json.loads(payload["streamSettings"])
                entries = row["profile"]["inbounds"]
                entries.append(
                    dict(
                        id=max([i["id"] for i in entries] + [1]) + 1,
                        remark=payload["remark"],
                        panel_port=payload["port"],
                        protocol=payload["protocol"],
                        enabled=True,
                        network=stream.get("network", "tcp"),
                        security=stream.get("security", ""),
                        template_id=int(name),
                        client_stream_mode="template",
                    )
                )
                ctx.dirty.add(row["id"])
            else:
                async with connect(row) as client:
                    result = await client.post("panel/api/inbounds/add", json=payload)
                    if not result.raise_for_status().json().get("success"):
                        return {"ok": False, "added": added, "failed": name}
        added.append(name)
        ports.add(item["port"])
    return {"ok": True, "added": added, "skipped": skipped}
