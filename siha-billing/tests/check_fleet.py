"""Exercise the same HTTP handlers as the admin and /sub, with real PostgreSQL and synthetic nodes."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from core import imperia
from stores import fleet, subscription_devices as devices, subscriptions
from core.billing import Payment
import httpx
from api import web
from unittest.mock import patch


async def exercise(conn, db, admin, reader):
    root = "/admin/api/v1/"

    async def post(path, data, status=200):
        response = await admin.post(root + path, json=data)
        assert response.status_code == status, (path, response.status_code)
        return response.json()

    async def get(path):
        response = await admin.get(root + path)
        assert response.status_code == 200
        return response.json()

    uid = await conn.fetchval("INSERT INTO users DEFAULT VALUES RETURNING user_id")
    pool_ids, nodes = [], []
    now = datetime.now(UTC)
    for i in range(40):
        item = {"label": f"Node {i}", "origin": f"https://node{i}.invalid", "enabled": True}
        nodes.append((await post("nodes", item))["id"])
    for i in range(10):
        pool_ids.append((await post("pools", {"label": f"Country {i}", "node_ids": nodes[i*4:i*4+4]}))["id"])
    assert len((await get("pools"))["items"]) == 10
    for i, key in enumerate(nodes):
        await fleet.record_traffic(conn, key, now, [500, 300, 100, 200][i % 4])
        await fleet.record_traffic(conn, key, now - timedelta(hours=25), 9999 if i % 4 == 2 else 0)
    await post("nodes/update-agents", {"url": "forbidden"}, 422)
    assert (await reader.post(root + "nodes/update-agents", json={})).status_code == 403
    run = await post("nodes/update-agents", {})
    assert sum(item["outcome"] == "simulated" for item in run["items"]) >= 40
    assert (await get("nodes/updates")) == run
    plan = dict(name="Ten pools", duration_days=90, base_tickets=1, is_active=True,
                tiers=[dict(device_limit=3, total_kopecks=12000)], pool_ids=pool_ids)
    tid = (await post("tariffs", plan))["id"]
    await post("pools/delete", dict(id=pool_ids[0], revision=1), 409)
    await post("tariffs", dict(plan, previous=tid, pool_ids=[pool_ids[0]]*2), 409)
    assert next(t for t in (await get("tariffs"))["items"] if t["id"] == tid)["pool_ids"] == pool_ids
    order = await subscriptions.create_order(conn, user_id=uid, order_id=uuid4(), tariff_id=tid,
                                             operation="purchase", devices=3, at=now)
    assert await subscriptions.record_payment(
        conn, order_id=order.order_id, payment=Payment(uuid4().hex, order.cash_kopecks, True), at=now,
    ) == "settled"
    sid = await conn.fetchval("SELECT id FROM subscriptions WHERE user_id=$1", uid)

    async def assigned(number):
        return await conn.fetchval(
            """SELECT ARRAY(SELECT node_id FROM imperia_allocations a JOIN subscription_periods p ON p.id=a.period_id
               WHERE p.subscription_id=$1 AND device_num=$2 ORDER BY pool_id)""", sid, number,
        )

    assert await assigned(0) == nodes[2::4]
    url = await devices.subscription_link(conn, uid)
    token = url.rsplit("/", 1)[1]

    async def fetch(hwid, at):
        return (await devices.fetch_subscription(conn, token, hwid, at=at))[0]

    with patch.object(web.app.state, "db", db, create=True):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app), base_url=imperia.SITE) as site:
            response = await site.get("/sub/" + token, headers={"X-HWID": "fixture-one"})
            assert response.status_code == 200
            first = response.json()
    assert [p["remarks"] for p in first] == ["Автовыбор"] + [f"Country {i}" for i in range(10)]
    assert first[0]["outbounds"] == [p["outbounds"][0] for p in first[1:]]
    assert await assigned(0) == [] and await assigned(1) == nodes[2::4]
    assert await conn.fetchval(
        "SELECT count(*) FROM simulated_device_clients WHERE subscription_id=$1 AND limit_ip=4", sid,
    ) == 10
    later = now + timedelta(minutes=2)
    for key in nodes[2::4]:
        await fleet.record_traffic(conn, key, later, 4000)
    assert await fetch("fixture-one", later) == first
    second = await fetch("fixture-two", later)
    assert await assigned(2) == nodes[3::4]
    await devices.manage(conn, uid, "rotate", 1, at=later)
    assert await assigned(1) == nodes[3::4]
    assert await fetch("fixture-one", later) != first and await fetch("fixture-two", later) == second
    assert (await get(f"pools/subscription?subscription_id={sid}"))["inherited"] == pool_ids
    await post("nodes/delete", dict(id=nodes[3], revision=1))
    assert len(await fetch("fixture-one", later)) == 11 and (await assigned(1))[0] == nodes[1]
    await post("pools", dict(id=pool_ids[0], revision=2, label="Country 0", node_ids=[]))
    assert len(await fetch("fixture-one", later)) == 10
    await post("pools", dict(id=pool_ids[0], revision=3, label="Country 0", node_ids=nodes[:2]))
    assert len(await fetch("fixture-one", later)) == 11
    hour = later + timedelta(hours=24)
    for i, key in enumerate(nodes[4:], 4):
        await fleet.record_traffic(conn, key, hour, i % 4)
    await fetch("fixture-one", hour)
    assert (await assigned(1))[1:] == nodes[4::4]
    assert await assigned(2) == nodes[7::4]  # The deleted node was its only missing assignment.
    await devices.maintain(conn, uid, at=later+timedelta(hours=73))
    assert len(await assigned(2)) == 10
    await post("pools/subscription", dict(subscription_id=sid, pool_ids=pool_ids[2:4]))
    assert len(await fetch("fixture-one", hour)) == 3
    await post("pools/subscription", dict(subscription_id=sid, pool_ids=[]))
    assert len(await fetch("fixture-one", hour)) == 11
    remove = dict(action="remove-device",subscription_id=sid,device_num=1)
    assert (await post("nodes/operation",remove))["result"]["ok"] and await assigned(1)
    assert (await post("nodes/operation",dict(remove,dry_run=False)))["result"]["ok"]
    assert not await assigned(1)
    from tests import check_orchestration
    await check_orchestration.exercise(conn,post,get,reader)
    print("Fleet: 40 nodes, 10 pools, checkout, two HWIDs, JSON, rotate, TTL, outage, deletion, overrides and batch passed")
