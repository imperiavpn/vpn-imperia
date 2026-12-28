"""Full-only operator actions. Admission and completion never hold a transaction across network I/O."""

import asyncio
from datetime import UTC, datetime
import json
import secrets
import httpx
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Request
from pydantic import Field, model_validator

from api.customer import PrivateRoute, error
from core import node_ssh
from core.cabinet import Input, Number, RecordID
from core.node_profile import Text, bounded, validate_host
from panel import node_control
from stores import (
    conn_templates,
    egress_key,
    fleet,
    node_orchestrator as plan,
    node_runtime as runtime,
)

router = APIRouter(prefix="/admin/api/v1/nodes", route_class=PrivateRoute)

FLEET = {
    "inbounds",
    "health",
    "harden-ssh",
    "stabilize-all",
    "update-backs",
    "panel-all",
    "flush-all",
    "realip-sync",
    "rebalance",
    "resync",
    "remove-device",
    "restart-waves",
    "issue-cert",
    "edge-preflight",
    "dns-push",
    "publish-all",
}
READS = {
    "inbounds",
    "preview-json",
    "ping",
    "status",
    "fw-status",
    "list-ips",
    "panel-test",
    "audit-ssh",
    "health",
}
SINGLE = READS | {
    "preview-json",
    "make-exit",
    "link-origin",
    "clean-exits",
    "make-lifeline",
    "migrate-sockets",
    "sync-inbounds",
    "set-sub-proxy",
    "set-panel-proxy",
    "apply-templates",
    "unhide-inbounds",
    "flush-cache",
    "egress-back",
    "set-ingress-ip",
    "set-egress-ip",
    "stabilize-net",
    "stabilize-back",
    "update-back",
    "update-agent",
    "restart-xui",
    "edge-site",
    "repoint",
}


class Operation(Input):
    id: RecordID | None = None
    revision: Number | None = None
    action: Text
    dry_run: bool = Field(default=True, strict=True)
    remove: bool = Field(default=False, strict=True)
    relink: bool = True
    force_all: bool = False
    exit_id: RecordID | None = None
    via_exit_id: RecordID | None = None
    ip: Text = ""
    template: Text = ""
    domain: Text = ""
    purpose: Literal["sub", "cdn", "site", "tg_app"] = "sub"
    accept_ra_off: bool = False
    include_beks: bool = True
    subscription_id: RecordID | None = None
    device_num: Number | None = None

    @model_validator(mode="after")
    def check(self):
        if self.purpose == "cdn":
            raise ValueError("CDN disabled")
        if self.action in FLEET:
            if self.id or self.revision:
                raise ValueError("Fleet action")
        elif self.action not in SINGLE or not self.id or not self.revision:
            raise ValueError("Node action")
        if self.action in {"set-ingress-ip", "set-egress-ip"} and not plan.valid_ipv4(self.ip):
            raise ValueError("IPv4 required")
        if self.action in {
            "edge-site",
            "issue-cert",
            "edge-preflight",
            "dns-push",
        } and not validate_host(self.domain):
            raise ValueError("Domain required")
        if self.action == "remove-device" and not (self.device_num and self.subscription_id):
            raise ValueError("Both subscription and device number required")
        if self.device_num and not self.subscription_id:
            raise ValueError("Subscription required")
        return self


async def resync(db, d):
    async with db.acquire() as conn, conn.transaction():
        await conn.execute(fleet.LOCK)
        targets = await conn.fetch(
            """SELECT d.subscription_id,d.device_num FROM subscription_devices d
               WHERE d.state='active' AND ($1::bigint IS NULL OR subscription_id=$1)
               AND ($2::int IS NULL OR d.device_num=$2)
               AND ($3::bigint IS NULL OR EXISTS (SELECT FROM imperia_allocations a
                 JOIN subscription_periods p ON p.id=a.period_id WHERE p.subscription_id=d.subscription_id
                 AND a.device_num=d.device_num AND a.node_id=$3 AND p.starts_at<=now() AND now()<p.ends_at))""",
            d.subscription_id,
            d.device_num,
            d.id,
        )
        if targets and not d.dry_run:
            subs, devices = zip(*targets, strict=True)
            if d.action == "rebalance":
                await conn.execute(
                    """DELETE FROM imperia_allocations a USING subscription_periods p,unnest($1::bigint[],$2::int[]) t(s,n)
                       WHERE p.subscription_id=t.s AND a.period_id=p.id AND a.device_num=t.n""",
                    subs,
                    devices,
                )
            await conn.execute(
                """UPDATE subscription_devices d SET sync_pending=true FROM unnest($1::bigint[],$2::int[]) t(s,n)
                   WHERE d.subscription_id=t.s AND d.device_num=t.n""",
                subs,
                devices,
            )
            await conn.execute(
                "UPDATE subscription_access SET next_check_at=now() WHERE subscription_id=ANY($1::bigint[])",
                subs,
            )
    return {"ok": True, "devices": len(targets)}


async def dispatch(ctx, d):
    key, verb, dry = d.id, d.action, d.dry_run
    row = ctx.nodes.get(key)
    operator = ctx.operator
    if key and not row:
        return {"ok": False, "error": "isolated"}
    if verb in {"flush-cache", "flush-all", "resync", "rebalance"}:
        return await resync(ctx.db, d)
    if verb == "remove-device":
        from stores import subscription_devices

        async with ctx.db.acquire() as conn, conn.transaction():
            owner = await conn.fetchval(
                "SELECT user_id FROM subscriptions WHERE id=$1", d.subscription_id
            )
            active = await conn.fetchval(
                "SELECT state IN ('active','paused') FROM subscription_devices WHERE subscription_id=$1 AND device_num=$2",
                d.subscription_id,
                d.device_num,
            )
            if not active or not owner:
                return {"ok": False, "error": "Нет такого устройства"}
            if not dry:
                await subscription_devices.manage(conn, owner, "remove", d.device_num)
        return {"ok": True, "subscription_id": d.subscription_id, "device_num": d.device_num}
    if verb in {"health", "inbounds"}:

        async def check(s):
            async with ctx.gate:
                try:
                    if not s["enabled"]:
                        return {"id": s["id"], "disabled": True}
                    data = await node_control.inspect_panel(s)
                    if verb == "inbounds":
                        return {"id": s["id"], "revision": s["revision"], **data}
                    return {"id": s["id"], "ok": True, "count": len(data["inbounds"])}
                except Exception:
                    return {"id": s["id"], "ok": False}

        results = await asyncio.gather(*(check(s) for s in ctx.nodes.values()))
        return {"ok": all(i.get("ok", i.get("disabled")) for i in results), "results": results}
    if verb in {
        "status",
        "ping",
        "fw-status",
        "audit-ssh",
        "migrate-sockets",
        "restart-xui",
        "update-agent",
    }:
        if dry and verb not in READS:
            return {"ok": True, "steps": [{"verb": verb}]}
        args = []
        if verb == "update-agent":
            release = runtime.config.NODE_DEPLOY_BASE_URL
            if not release and not ctx.simulated:
                return {"ok": False, "error": "isolated"}
            args = [release or "https://release.invalid"]
        r = await node_ssh.run(row, verb, *args)
        keys = {
            "ips",
            "agent",
            "version",
            "xui",
            "xray",
            "xray_sockets",
            "xray_tcp_listen",
            "has_origins",
            "nginx",
            "password_open",
            "ssh_socket_active",
            "uptime",
            "port",
            "passwordauthentication",
            "permitrootlogin",
            "restarts",
            "links",
            "vision",
            "egress",
            "nginx_ip",
            "free",
            "taken",
            "ssh_port",
        }
        return {
            "ok": r.ok,
            "error": r.error,
            "data": {k: v for k, v in r.data.items() if k in keys},
        }
    if verb == "preview-json":
        from panel.imperia_local import LocalNodes
        from panel.subscription_json import Source, aggregate

        profile = dict(row["profile"])
        profile["templates"] = await conn_templates.client_templates(ctx.db)
        profile["bridge_template"] = row["state"].get("bridge_template")
        profile["active_exits"] = [
            int(k)
            for k in row["state"].get("links", {})
            if int(k) in ctx.nodes
            and ctx.nodes[int(k)]["enabled"]
            and runtime.allowed_exit(row, int(k))
        ]
        source = Source(
            "preview",
            profile.get("display_name") or row["name"],
            "https://preview.invalid",
            "preview",
            uuid4(),
            node_id=key,
            password="preview",
            profile=profile,
        )
        payload = await aggregate([source], transport=LocalNodes().transport([source]))
        return {"ok": bool(payload), "profiles": payload, "msg": "Синтетический клиент"}
    if verb == "panel-test":
        return await node_control.inspect_panel(row)
    if verb in {"make-exit", "link-origin", "make-lifeline"}:
        return await {
            "make-exit": plan.make_exit,
            "link-origin": plan.link_origin,
            "make-lifeline": plan.make_lifeline,
        }[verb](key, dry_run=dry)
    if verb == "clean-exits":
        return await plan.clean_origin_exits(
            key,
            dry_run=dry,
            relink=d.relink,
            force_all=d.force_all,
            force_repoint={d.exit_id} if d.exit_id else None,
        )
    if verb == "repoint":
        if dry:
            return {
                "ok": True,
                "origins": [
                    i
                    for i, n in ctx.nodes.items()
                    if n["is_origin"] and runtime.allowed_exit(n, key)
                ],
            }
        return await plan.repoint_exit_on_all_origins(key)
    if verb == "apply-templates":
        return await node_control.apply_templates(row, await catalog(ctx.db, "inbound"), dry)
    if verb == "sync-inbounds":
        tpl = (await catalog(ctx.db, "inbound")).get(d.template, {})
        if (
            not row["is_origin"]
            or not tpl.get("enabled", True)
            or not isinstance(tpl.get("streamSettings", {}).get("xhttpSettings"), dict)
            or tpl["streamSettings"].get("network") not in {"xhttp", "splithttp"}
        ):
            return {"ok": False, "error": "Выберите шаблон моста xHTTP"}
        result = await plan.sync_origin_inbounds(key, tpl["streamSettings"], dry_run=dry)
        if result.get("ok") and not dry:
            row["state"]["bridge_template"] = d.template
            ctx.dirty.add(key)
        return result
    if verb == "unhide-inbounds":
        return {"ok": True, "steps": [{"verb": verb}]} if dry else await plan.unhide_inbounds(key)
    if verb == "set-sub-proxy":
        return await plan.push_sub_proxy(
            key,
            getattr(operator, "sub_path", "DemoPath" if ctx.simulated else ""),
            runtime.config.EDGE_MASTER_ADDR or ("master.invalid" if ctx.simulated else ""),
            dry_run=dry,
            remove=d.remove,
        )
    if verb in {"panel-all", "set-panel-proxy"}:

        async def panel(k):
            return await plan.push_panel_proxy(
                k,
                secrets.token_hex(24),
                getattr(operator, "allow_ip", ""),
                dry_run=dry,
                remove=d.remove,
            )

        if key:
            return await panel(key)
        results = [await panel(k) for k, n in ctx.nodes.items() if n["enabled"]]
        return {"ok": all(r["ok"] for r in results), "results": results}
    if verb == "list-ips":
        return await plan.list_node_ips(key)
    if verb in {"set-ingress-ip", "set-egress-ip"}:
        ips = await plan.list_node_ips(key)
        if not ips["ok"] or d.ip not in ips["ips"]:
            return {"ok": False, "error": "IP отсутствует на ноде"}
        fn = plan.set_node_ingress_ip if verb == "set-ingress-ip" else plan.set_node_egress_ip
        return await fn(key, d.ip, dry_run=dry)
    if verb in {"egress-back", "stabilize-back", "update-back"}:
        if row["is_origin"] or not row["bek_host"]:
            return {"ok": False, "error": "Сначала сохраните бек на exit-ноде"}
        if verb == "egress-back":
            if not ctx.simulated and row["via_exit"]:
                target = getattr(operator, "ssh", {}).get(key)
                if not target or (row["bek_host"], row["bek_ssh_port"] or 22) not in target.backs:
                    return {"ok": False, "error": "isolated"}
            return await plan.push_egress_back(key, dry_run=dry, remove=d.remove)
        via = d.via_exit_id or key
        if via not in ctx.nodes or ctx.nodes[via]["is_origin"] or not ctx.nodes[via]["enabled"]:
            return {"ok": False, "error": "Нет доступного релея"}
        args = (row["bek_host"], row["bek_ssh_port"])
        if dry:
            return {"ok": True, "via_exit_id": via, "steps": [{"verb": verb}]}
        if verb == "update-back":
            return await plan.update_agent_bek(*args, via_exit_id=via)
        return await plan.stabilize_net_bek(
            *args, via_exit_id=via, dry_run=False, accept_ra_off=d.accept_ra_off
        )
    if verb == "update-backs":
        if dry:
            return {"ok": True, "results": plan.beks_from_servers(ctx.nodes.values())}
        return await plan.update_bek_agents_all()
    if verb == "harden-ssh":
        return await plan.harden_ssh_all_nodes(dry_run=dry)
    if verb == "stabilize-net":
        return await plan.stabilize_net_node(key, dry_run=dry, accept_ra_off=d.accept_ra_off)
    if verb == "stabilize-all":
        if dry:
            return {
                "ok": True,
                "nodes": [s["id"] for s in ctx.nodes.values() if s["enabled"]],
                "backs": plan.beks_from_servers(ctx.nodes.values()) if d.include_beks else [],
            }
        return await plan.stabilize_net_all_nodes(
            dry_run=False, accept_ra_off=d.accept_ra_off, include_beks=d.include_beks
        )
    if verb == "restart-waves":
        nodes = plan.nightly_restart_plan(ctx.nodes.values())
        cfg = plan._nightly_cfg()
        size = plan.restart_wave_size(len(nodes), gap_sec=cfg["gap"], window_sec=cfg["window"])
        waves = plan.restart_waves(nodes, size)
        if dry or ctx.simulated:
            if not dry:
                for wave in waves:
                    for s in wave:
                        await node_ssh.run(s, "restart-xui")
            return {"ok": True, "groups": [[s["id"] for s in wave] for wave in waves]}
        return await plan.restart_nodes_nightly()
    if verb == "edge-site":
        certs = getattr(operator, "certificates", {}).get(d.domain)
        if not certs and not ctx.simulated and not d.remove:
            return {"ok": False, "error": "Нет сертификата"}
        cert, private = certs or ("simulation", "simulation")
        return await plan.push_edge_site(
            key,
            d.domain,
            purpose=d.purpose,
            sub_path=getattr(operator, "sub_path", "DemoPath"),
            master_addr=runtime.config.EDGE_MASTER_ADDR or "master.invalid",
            cert_pem=cert,
            key_pem=private,
            dry_run=dry,
            remove=d.remove,
        )
    if verb == "edge-preflight":
        entry = (await catalog(ctx.db, "edge")).get(d.domain, {})
        targets = entry.get("node_ids", [])
        ready = [n for n in targets if n in ctx.nodes and ctx.nodes[n]["enabled"]]
        return {
            "ok": bool(targets) and len(ready) == len(targets),
            "ready": ready,
            "missing": [n for n in targets if n not in ready],
            "domain": d.domain,
        }
    if verb in {"issue-cert", "realip-sync", "publish-all", "dns-push"}:
        handler = getattr(operator, "services", {}).get(verb)
        if not handler:
            return {"ok": False, "error": "isolated"}
        return await handler(d, ctx.nodes)
    raise ValueError("Unknown action")


def report(result):
    if isinstance(result, dict):
        return {
            k: report(v)
            for k, v in result.items()
            if k
            not in {
                "args",
                "spec",
                "stdout",
                "raw",
                "password",
                "api_token",
                "proxy_path",
                "key",
                "cert",
                "uuid",
                "base_url",
                "url",
            }
        }
    if isinstance(result, list):
        return [report(v) for v in result]
    return result


@router.post("/operation")
async def operate(request: Request, data: Operation):
    db = request.app.state.db
    operator = getattr(request.app.state, "node_operator", None)
    job = uuid4()
    async with db.acquire() as conn, conn.transaction():
        await conn.execute(fleet.LOCK)
        await runtime.ensure_idle(conn)
        items = await runtime.inventory(conn)
        if data.id and items.get(data.id, {}).get("revision") != data.revision:
            return error(409, "stale")
        await conn.execute(
            "INSERT INTO imperia_operations(id,actor,node_id,verb,preview) VALUES($1,$2,$3,$4,$5)",
            job,
            request.state.admin.telegram_id,
            data.id,
            data.action,
            data.dry_run,
        )
    outcome = "failed"
    try:
        scopes = (
            {runtime.synthetic(items[data.id])}
            if data.id
            else {runtime.synthetic(n) for n in items.values()}
        )
        if data.action in {
            "resync",
            "rebalance",
            "remove-device",
            "flush-all",
            "realip-sync",
            "issue-cert",
            "dns-push",
            "publish-all",
        }:
            scopes = {False}
        results = []
        for demo in sorted(scopes):
            with runtime.session(db, items, operator, demo, data.id) as ctx:
                if (
                    not demo
                    and not operator
                    and data.action
                    not in {
                        "resync",
                        "rebalance",
                        "flush-all",
                        "flush-cache",
                        "remove-device",
                        "preview-json",
                        "edge-preflight",
                    }
                ):
                    result = {"ok": False, "error": "isolated"}
                else:
                    async with asyncio.timeout(1200):
                        result = await dispatch(ctx, data)
                if not data.dry_run and data.action not in READS:
                    await runtime.flush(ctx)
                    if data.action == "egress-back" and result.get("ok"):
                        settings = ctx.nodes[data.id]["profile"]
                        if data.remove:
                            settings.update(bek_name="", bek_host="", bek_ssh_port=None)
                        async with db.acquire() as conn, conn.transaction():
                            await conn.execute(
                                "UPDATE imperia_node_profiles SET bek_up_at=$1,settings=$2 WHERE node_id=$3",
                                None if data.remove else datetime.now(UTC),
                                json.dumps(settings),
                                data.id,
                            )
                            await conn.execute(
                                "UPDATE imperia_nodes SET revision=revision+1 WHERE id=$1", data.id
                            )
                results.append(dict(result, simulated=demo))
        result = (
            results[0]
            if len(results) == 1
            else {"ok": bool(results) and all(r.get("ok") for r in results), "results": results}
        )
        if result.get("ok"):
            outcome = "planned" if data.dry_run else "simulated" if True in scopes else "applied"
        elif result.get("error") == "isolated":
            outcome = "isolated"
        return {"outcome": outcome, "result": report(result)}
    except PermissionError:
        outcome = "isolated"
        return {"outcome": outcome, "result": {"ok": False, "error": "isolated"}}
    except (TimeoutError, OSError, ValueError, KeyError, httpx.HTTPError):
        return {
            "outcome": "failed",
            "result": {"ok": False, "error": "Проверьте параметры и доступность агента"},
        }
    finally:
        await db.execute(
            "UPDATE imperia_operations SET finished_at=clock_timestamp(),outcome=$2 WHERE id=$1",
            job,
            outcome,
        )


@router.get("/operations")
async def recent(request: Request):
    rows = await request.app.state.db.fetch(
        "SELECT * FROM imperia_operations ORDER BY started_at DESC LIMIT 100"
    )
    return {"items": [dict(r) for r in rows]}


@router.get("/egress-key")
async def public_key():
    return {"authorized": egress_key.bek_authorized_line(runtime.derive("egress").hex())}


class Catalog(Input):
    kind: Literal["inbound", "flag", "routing", "edge", "master", "fingerprint", "domain"]
    name: Text = Field(min_length=1)
    settings: dict
    revision: Number | None = None
    remove: bool = False


async def catalog(db, kind):
    rows = await db.fetch(
        "SELECT name,settings FROM imperia_node_catalog WHERE kind=$1 ORDER BY name", kind
    )
    return {r["name"]: json.loads(r["settings"]) for r in rows}


@router.get("/catalog")
async def read_catalog(request: Request):
    rows = await request.app.state.db.fetch(
        "SELECT * FROM imperia_node_catalog WHERE kind IN ('inbound','flag','routing','edge','master','fingerprint','domain') ORDER BY kind,name"
    )
    return {"items": [dict(r, settings=json.loads(r["settings"])) for r in rows]}


@router.post("/catalog")
async def save_catalog(request: Request, data: Catalog):
    db = request.app.state.db
    args = data.kind, data.name
    if data.remove:
        if data.kind == "flag" and await db.fetchval(
            "SELECT EXISTS(SELECT FROM imperia_node_catalog WHERE kind='install' AND settings->>'flag'=$1)",
            data.name,
        ):
            return error(409, "flag_in_use")
        updated = await db.fetchval(
            "DELETE FROM imperia_node_catalog WHERE kind=$1 AND name=$2 AND revision=$3 RETURNING true",
            *args,
            data.revision,
        )
    else:
        obj = bounded(data.settings)
        if data.kind in {"inbound", "flag", "domain"} and (
            type(obj.get("enabled", True)) is not bool
            or type(obj.get("sort_order", 0)) is not int
            or abs(obj.get("sort_order", 0)) > 100000
        ):
            return error(422, "invalid_settings")
        if data.kind == "domain":
            from core.node_profile import Domain

            obj = Domain(**obj).model_dump()
        if data.kind == "flag" and (
            not isinstance(obj.get("label", data.name), str)
            or not obj.get("label", data.name).strip()
            or len(obj.get("label", data.name)) > 128
        ):
            return error(422, "invalid_flag")
        if data.kind == "edge" and obj.get("purpose") == "cdn":
            return error(422, "disabled")
        if data.kind == "fingerprint":
            if data.name != "default":
                return error(422, "invalid_name")
            obj = {"rules": conn_templates.validate_rules(obj.get("rules"))}
        if data.kind == "edge" and (
            not isinstance(obj.get("node_ids"), list)
            or not all(type(v) is int and v > 0 for v in obj["node_ids"])
        ):
            return error(422, "invalid_targets")
        if data.kind == "inbound" and (
            not data.name.isascii()
            or not data.name.isdecimal()
            or len(data.name) > 15
            or data.name.startswith("0")
            or type(obj.get("port")) is not int
            or not 0 < obj["port"] <= 65535
            or not obj.get("protocol")
        ):
            return error(422, "invalid_inbound")
        if data.kind == "inbound":
            try:
                obj = conn_templates.normalize_spec(obj)
            except (TypeError, ValueError):
                return error(422, "invalid_inbound")
        if data.kind in {"edge", "master"} and not validate_host(data.name):
            return error(422, "invalid_front")
        if data.revision:
            updated = await db.fetchval(
                """UPDATE imperia_node_catalog SET settings=$3,revision=revision+1
                   WHERE kind=$1 AND name=$2 AND revision=$4 RETURNING true""",
                *args,
                json.dumps(obj),
                data.revision,
            )
        else:
            updated = await db.fetchval(
                "INSERT INTO imperia_node_catalog(kind,name,settings) VALUES($1,$2,$3) RETURNING true",
                *args,
                json.dumps(obj),
            )
    return {"ok": True} if updated else error(409, "stale")
