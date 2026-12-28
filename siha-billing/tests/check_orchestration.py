"""Exercise the full editor and the original forced-command sequence through ASGI."""

import json


async def exercise(conn, post, get, reader):
    prefix = "/admin/api/v1/nodes/"
    for method, route in (
        ("GET", "egress-key"),
        ("GET", "operations"),
        ("POST", "operation"),
        ("GET", "catalog"),
        ("POST", "catalog"),
    ):
        assert (await reader.request(method, prefix + route, json={})).status_code == 403
    for method, route in (("GET", "channels"), ("POST", "channels"), ("POST", "enroll")):
        assert (await reader.request(method, prefix + route, json={})).status_code == 403
    await post(
        "nodes/catalog",
        dict(kind="flag", name="nl", settings=dict(label="🇳🇱 Нидерланды", sort_order=1)),
    )
    await post(
        "nodes/catalog",
        dict(kind="flag", name="ru", settings=dict(label="🇷🇺 Россия", sort_order=2)),
    )
    await post("nodes/catalog", dict(kind="cdn", name="off", settings={}), 422)
    await post("nodes/channels", dict(action="create", flag="unknown"), 422)
    ticket = await post(
        "nodes/channels",
        dict(action="create", label="Demo", flag="nl", base_url="https://release.invalid/new"),
    )
    assert ticket["token"] and ticket["token"] not in json.dumps(await get("nodes/channels"))
    assert "install" not in json.dumps(await get("nodes/catalog"))
    await post("nodes/channels", dict(action="rotate", name=ticket["name"], revision=1))
    await post("nodes/channels", dict(action="delete", name=ticket["name"], revision=1), 409)
    await post(
        "nodes/catalog", dict(kind="flag", name="nl", settings={}, remove=True, revision=1), 409
    )
    enrolled = await post(
        "nodes/enroll",
        dict(
            kind="exit",
            origin="https://enroll.invalid",
            channel=ticket["name"],
            payload=dict(name="New", host="enroll.invalid", port=2053, api_token="demo-only"),
        ),
    )

    async def current_flag():
        return next(
            n["profile"]["display_name"]
            for n in (await get("nodes"))["items"]
            if n["id"] == enrolled["id"]
        )

    assert await current_flag() == "🇳🇱 Нидерланды"
    await post("nodes/channels", dict(action="delete", name=ticket["name"], revision=2))
    await post(
        "nodes/enroll",
        dict(
            kind="exit",
            card_id=enrolled["id"],
            revision=1,
            payload=dict(
                name="New", host="enroll.invalid", port=2053, api_token="demo-only", flag_choice=2
            ),
        ),
    )
    assert await current_flag() == "🇷🇺 Россия"
    await post(
        "nodes/enroll",
        dict(kind="back", card_id=enrolled["id"], revision=2, payload=dict(bek_host="gw.invalid")),
    )
    await post("nodes/delete", dict(id=enrolled["id"], revision=3))
    assert "ssh-ed25519" in (await get("nodes/egress-key"))["authorized"]
    secret = "test-only-secret"
    pool = (await post("pools", dict(label="Relay", node_ids=[])))["id"]

    async def create(name, **settings):
        return (
            await post(
                "nodes",
                dict(label=name, origin=f"https://{name}.invalid", enabled=True, **settings),
            )
        )["id"]

    profile = dict(
        display_name="🇳🇱 Нидерланды",
        host="exit.invalid",
        port=2053,
        client_host="public.invalid",
        base_path="/panel/",
        auth_type="token",
        api_token=secret,
        ssh_port=2244,
        bek_host="gateway.invalid",
        bek_ssh_port=2233,
        bek_name="GW",
        domains=[{"host": "spare.invalid"}],
        inbounds=[{"id": 1, "remark": "A", "domain": "spare.invalid"}],
    )
    exit_id = await create("exit", profile=profile, pool_ids=[pool])
    origin = await create(
        "bridge", profile=dict(is_origin=True, all_exits=False), exit_ids=[exit_id]
    )
    await post(
        "nodes",
        dict(
            label="bad",
            origin="https://bad.invalid",
            enabled=True,
            profile=dict(is_origin=True),
            exit_ids=[origin],
        ),
        409,
    )
    await post(
        "nodes",
        dict(
            label="bad",
            origin="https://bad.invalid",
            enabled=True,
            profile=dict(bek_host="127.0.0.1"),
        ),
        422,
    )
    await post("nodes/operation", {"action": "arbitrary", "id": exit_id, "revision": 1}, 422)

    async def node(key):
        items = await get("nodes")
        assert secret not in json.dumps(items)
        return next(n for n in items["items"] if n["id"] == key)

    async def op(key, verb, dry=False, **kw):
        args = {"id": key, "revision": (await node(key))["revision"]} if key else {}
        data = await post("nodes/operation", dict(action=verb, dry_run=dry, **args, **kw))
        assert data["result"]["ok"], (verb, data["outcome"], data["result"].get("error"))
        assert "args" not in json.dumps(data) and secret not in json.dumps(data)
        return data["result"]

    row = await node(exit_id)
    assert (
        row["has_credentials"]
        and row["pool_ids"] == [pool]
        and row["profile"]["base_path"] == "panel"
    )
    assert row["profile"]["ssh_port"] == 2244
    assert secret.encode() not in await conn.fetchval(
        "SELECT credentials FROM imperia_node_profiles WHERE node_id=$1", exit_id
    )
    reduced = (await reader.get(prefix[:-1])).json()
    assert "gateway.invalid" not in json.dumps(reduced) and "profile" not in json.dumps(reduced)
    assert (await op(exit_id, "make-exit", True))["steps"] and not (await node(exit_id))["state"]
    await op(exit_id, "make-exit")
    assert len((await op(exit_id, "preview-json", True))["profiles"]) == 2
    assert (await op(origin, "link-origin"))["exit_ids"] == [exit_id]
    assert (await op(origin, "link-origin"))["steps"] == []
    assert (await op(origin, "clean-exits", True, force_all=True))["repoint"] == [exit_id]
    await op(origin, "clean-exits", force_all=True)
    from datetime import UTC, datetime
    from uuid import uuid4
    from stores import subscription_devices as devices, subscriptions
    from core.billing import Payment

    now = datetime.now(UTC)
    uid = await conn.fetchval("INSERT INTO users DEFAULT VALUES RETURNING user_id")
    tariff = dict(
        name="Bridge",
        duration_days=30,
        base_tickets=0,
        is_active=True,
        tiers=[dict(device_limit=1, total_kopecks=12000)],
        pool_ids=[pool],
        direct_ids=[origin],
    )
    tid = (await post("tariffs", tariff))["id"]
    saved = next(t for t in (await get("tariffs"))["items"] if t["id"] == tid)
    assert saved["direct_ids"] == [origin] and saved["pool_ids"] == [pool]
    assert (await node(origin))["pool_ids"] == []
    order = await subscriptions.create_order(
        conn, user_id=uid, order_id=uuid4(), tariff_id=tid, operation="purchase", devices=1, at=now
    )
    assert (
        await subscriptions.record_payment(
            conn,
            order_id=order.order_id,
            payment=Payment(uuid4().hex, order.cash_kopecks, True),
            at=now,
        )
        == "settled"
    )
    token = (await devices.subscription_link(conn, uid)).rsplit("/", 1)[1]
    profiles = (await devices.fetch_subscription(conn, token, "fixture-origin", at=now))[0]
    assert len(profiles) == 3 and profiles[0]["remarks"] == "Автовыбор"
    assert profiles[1]["outbounds"][0]["settings"]["address"] == "spare.invalid"
    assert (
        profiles[2]["outbounds"][0]["streamSettings"]["xhttpSettings"]["path"] == f"/exit-{exit_id}"
    )
    assert (await op(None, "rebalance", True))["devices"] >= 1
    await op(exit_id, "egress-back", True)
    assert not (await node(exit_id))["bek_up_at"]
    await op(exit_id, "egress-back")
    assert (await node(exit_id))["bek_up_at"]
    await post("nodes/delete", dict(id=exit_id, revision=2), 409)
    for verb in (
        "status",
        "list-ips",
        "panel-test",
        "update-back",
        "stabilize-back",
        "make-lifeline",
        "migrate-sockets",
        "unhide-inbounds",
        "set-panel-proxy",
        "stabilize-net",
        "update-agent",
        "restart-xui",
    ):
        await op(exit_id, verb)
    await op(exit_id, "set-ingress-ip", ip=(await op(exit_id, "list-ips"))["ips"][0])
    await op(origin, "set-sub-proxy")
    for kind, name, obj in [
        (
            "inbound",
            "4",
            {
                "remark": "[flag-tag] xHTTP",
                "port": 8443,
                "client_stream": {
                    "network": "xhttp",
                    "security": "tls",
                    "tlsSettings": {"fingerprint": "chrome"},
                },
                "fp_rules": [
                    {"os": "android", "app": "happ", "fp": [["chrome", 2], ["firefox", 1]]}
                ],
                "protocol": "vless",
                "streamSettings": {"network": "xhttp", "xhttpSettings": {"path": "/bridge"}},
            },
        ),
    ]:
        await post("nodes/catalog", dict(kind=kind, name=name, settings=obj))
    await op(origin, "sync-inbounds", template="4")
    assert (await op(exit_id, "apply-templates"))["added"] == ["4"]
    assert (await op(exit_id, "apply-templates"))["skipped"] == ["4"]
    inventory = (await op(None, "inbounds", True))["results"]
    entry = next(r for r in inventory if r["id"] == exit_id)["inbounds"][-1]
    assert entry["remark"] == "🇳🇱 NL xHTTP | @tpl4" and entry["network"] == "xhttp"
    fps = []
    for _ in range(4):
        payload = (
            await devices.fetch_subscription(
                conn, token, "fixture-origin", at=now, user_agent="Happ Android"
            )
        )[0]
        assert len(payload) == 3 and len(payload[1]["outbounds"]) == 2
        bridge = payload[2]["outbounds"][0]["streamSettings"]
        assert bridge["xhttpSettings"]["path"] == f"/exit-{exit_id}"
        assert bridge["tlsSettings"] == payload[1]["outbounds"][1]["streamSettings"]["tlsSettings"]
        fps.append(payload[1]["outbounds"][1]["streamSettings"]["tlsSettings"]["fingerprint"])
    assert fps == ["chrome", "chrome", "firefox", "chrome"]
    assert "fp_counter" not in json.dumps(await get("nodes/catalog"))
    for verb in (
        "harden-ssh",
        "panel-all",
        "stabilize-all",
        "update-backs",
        "restart-waves",
        "flush-all",
        "resync",
    ):
        await op(None, verb, True)
    from datetime import timedelta

    expired = now + timedelta(days=31)
    rescue = dict(
        label="Service",
        node_ids=[exit_id],
        settings=dict(
            pool_kind="lifeline", connections=[dict(server_id=exit_id, conn_type="vless-ws")]
        ),
    )
    service = (await post("pools", rescue))["id"]
    assert not await devices.fetch_subscription(conn, token, "fixture-origin", at=expired)
    rescue["settings"]["lifeline_enabled"] = True
    await post("pools", dict(rescue, id=service, revision=1))
    await post("pools", rescue, 409)
    assert not await devices.fetch_subscription(conn, token, "unregistered", at=expired)
    limited = (await devices.fetch_subscription(conn, token, "fixture-origin", at=expired))[0]
    assert len(limited) == 1 and limited[0]["remarks"] == "Service"
    assert limited[0]["routing"]["rules"][-1]["outboundTag"] == "deny"
    assert limited[0]["outbounds"][0]["streamSettings"]["wsSettings"]["path"] == "/lifeline"
    await post("pools/delete", dict(id=service, revision=2))
    run = await post("nodes/update-agents", {})
    assert next(i for i in run["items"] if i["node_id"] == -exit_id)["outcome"] == "simulated"
    await op(exit_id, "egress-back", remove=True)
    assert not (await node(exit_id))["profile"]["bek_host"]
    await post("nodes/operation", dict(id=exit_id, revision=1, action="status"), 409)
    await post("nodes/delete", dict(id=exit_id, revision=(await node(exit_id))["revision"]))
    assert not (await node(origin))["exit_ids"]
    assert (await op(origin, "clean-exits", True, relink=False))["gone"] == [exit_id]
    await op(origin, "clean-exits", relink=False)
    assert (await get("nodes/operations"))["items"]
    print(
        "Orchestrator: profile, encrypted secrets, exits, back, links, simulation, pool, SSH, templates, roles passed"
    )
