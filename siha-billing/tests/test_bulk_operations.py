"""Bounded work, isolated failures and partial results. No public network."""
import asyncio
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from api.admin import servers
from core import arq_client, node_ssh
from panel import xray_api
from stores import edge_preflight, node_orchestrator as orch, sub_cache
from workers import arq_worker as worker


def nodes(n):
    return [dict(id=i, name=f"node-{i}", host=f"192.0.2.{i}", is_active=True,
                 bek_host=f"198.51.100.{i}", bek_ssh_port=2922) for i in range(1, n+1)]


class Pool:
    @asynccontextmanager
    async def acquire(self):
        yield AsyncMock()


@pytest.mark.asyncio
async def test_chain_no_wave_barrier_failures_and_limit(monkeypatch, caplog):
    ready = asyncio.Event()
    concurrent = peak = 0
    relays = []

    async def run(server, verb, *args):
        nonlocal concurrent, peak
        concurrent += 1
        peak = max(peak, concurrent)
        try:
            if server["id"] == 1:
                await asyncio.wait_for(ready.wait(), .5)
            if server["id"] == 3:
                raise RuntimeError("PRIVATE SENTINEL")
            await asyncio.sleep(.002)
            return node_ssh.NodeResult(ok=True)
        finally:
            concurrent -= 1

    async def relay(server, verb, spec, **kw):
        relays.append(server["id"])
        if server["id"] == 2:
            ready.set()
        if server["id"] == 4:
            raise ConnectionResetError
        return {"ok":True}

    monkeypatch.setattr(node_ssh,"run",run)
    monkeypatch.setattr(orch,"_run_bek_verb_via_exit",relay)
    for verb in ("net-stabilize","update-agent"):
        ready.clear()
        exits, backs = await orch._linked_bulk(nodes(40), verb, "arg", options={})
        assert len(exits) == len(backs) == 40
        assert peak == 8 and 3 not in relays
        assert exits[0]["ok"] and not exits[2]["ok"]
        assert exits[3]["ok"] and not backs[3]["ok"]
        assert sum(b["ok"] for b in backs)==38
        assert "RuntimeError" in caplog.text and "PRIVATE SENTINEL" not in caplog.text


@pytest.mark.asyncio
async def test_timeout_keeps_completed_rows():
    async def run(i):
        if i:
            await asyncio.sleep(10)
        return "ok"

    result = await orch.run_bulk(range(20),run,operation="qa",limit=3,total=.06,
                                 failure=lambda i, reason: ("failed",i))
    assert result == ["ok"] + [("failed",i) for i in range(1,20)]


@pytest.mark.asyncio
async def test_parallel_preflight_preserves_route_and_tls_results():
    busy = peak = 0
    async def verify(t):
        nonlocal busy,peak
        busy += 1
        peak=max(busy,peak)
        try:
            if t["server_id"]==1:
                raise ValueError("route failed")
            if t["server_id"]==2:
                raise RuntimeError("SECRET")
            if t["server_id"]==3:
                await asyncio.sleep(5)
            await asyncio.sleep(.001)
        finally:
            busy -= 1

    results = await edge_preflight.run_preflight("test.invalid",
        [dict(server_id=s["id"],ip=s["host"]) for s in nodes(60)],
        purpose="site",sub_path="",verify_target=verify,timeout=.05)
    assert peak==10 and len(results)==60 and sum(r["ok"] for r in results)==57
    assert "route failed" in str(results) and "SECRET" not in str(results)


@pytest.mark.asyncio
async def test_assignment_worker_required(monkeypatch):
    redis = AsyncMock()
    monkeypatch.setattr(arq_client,"get_pool",AsyncMock(return_value=redis))
    req=SimpleNamespace(state=SimpleNamespace(owner_authenticated=True))
    for ttl in (-2,-1,0):
        redis.pttl.return_value=ttl
        for route in (servers.api_resync_run,servers.api_rebalance_run):
            result=await route(req)
            assert result["status"]=="error" and "воркер" in result["msg"].lower()
    redis.enqueue_job.assert_not_awaited()
    redis.pttl.return_value=5000
    redis.enqueue_job.return_value=None
    with pytest.raises(arq_client.AssignmentUnavailable,match="уже"):
        await arq_client.enqueue_assignment("resync_plan_assignments",plan_id=1)
    assert redis.enqueue_job.await_args.kwargs["_queue_name"]==worker.AssignmentWorkerSettings.queue_name
    assert worker.AssignmentWorkerSettings.cron_jobs==[]
    assert {fn.__name__ for fn in worker.AssignmentWorkerSettings.functions}==arq_client.ASSIGN_JOBS


@pytest.mark.asyncio
async def test_devices_isolated_bounded_report_and_shared_plan(monkeypatch):
    devices = [dict(id=str(n),plan_id=1,assigned_server_ids=[3]) for n in range(50)]
    monkeypatch.setattr(worker.device_service,"list_devices_needing_rebalance",AsyncMock(return_value=devices))
    monkeypatch.setattr(worker.device_service,"list_plan_devices_for_resync",AsyncMock(return_value=devices))
    monkeypatch.setattr(worker.config,"SMART_ROUTING_HYSTERESIS_ENABLED",False)
    resolve=AsyncMock(return_value=[1])
    monkeypatch.setattr(worker.server_store,"resolve_servers_for_plan",resolve)
    monkeypatch.setattr(worker.server_store,"plan_routing_data",AsyncMock(return_value=([1],[])))
    monkeypatch.setattr(worker.server_store,"sticky_resolution",Mock(return_value=[1]))
    monkeypatch.setattr(worker,"_DEVICE_TIMEOUT",.1)
    busy = peak = 0
    async def apply(conn,device_id,**kw):
        nonlocal busy,peak
        busy+=1
        peak=max(peak,busy)
        try:
            if device_id=="2":
                raise ValueError("secret")
            if device_id=="3":
                await asyncio.sleep(10)
            if device_id=="4":
                xray_api.assignment_failure({"id":7},"add","auth")
            await asyncio.sleep(.002)
            return {"added":[1]}
        finally:
            busy-=1
    monkeypatch.setattr(worker.device_service,"rebalance_device",apply)
    ctx={"db":Pool()}
    for result in (await worker.nightly_rebalance(ctx,manual=True), await worker.resync_plan_assignments(ctx,1)):
        assert result["scanned"]==50 and result["failed"]==3 and not result["ok"]
        assert len(result["results"])==50 and "secret" not in str(result)
        assert result["results"][4]["nodes"][0]["server_id"]==7
    assert 1<peak<=5 and resolve.await_count==1 and xray_api._assignment.get() is None


@pytest.mark.asyncio
async def test_panel_auth_failure_does_not_cancel_other_nodes(monkeypatch):
    targets=nodes(30)
    monkeypatch.setattr(xray_api,"get_active_servers",AsyncMock(return_value=targets))
    monkeypatch.setattr(xray_api.http_client,"get_xray_client",AsyncMock(return_value=object()))
    monkeypatch.setattr(xray_api,"_base_url",lambda s:"https://test.invalid")
    calls=[]
    busy=peak=0
    async def auth(client,s):
        nonlocal busy,peak
        busy+=1
        peak=max(peak,busy)
        try:
            if s["id"]==3:
                raise RuntimeError("private token")
            await asyncio.sleep(.001)
            calls.append(s["id"])
            return {"auth":"dummy"}
        finally:
            busy-=1
    monkeypatch.setattr(xray_api,"get_auth_kwargs",auth)
    monkeypatch.setattr(xray_api,"_detect_mode",AsyncMock(return_value=xray_api.MODE_V32))
    monkeypatch.setattr(xray_api,"_v32_delete",AsyncMock(return_value=(True,"")))
    failures=[]
    with xray_api.assignment_panels(asyncio.Semaphore(6),failures):
        failed=await xray_api.remove_client_by_email("test")
    assert failed==[3] and len(calls)==29 and peak==6 and "private token" not in str(failures)
    assert failures==[dict(server_id=3,step="remove",cause="RuntimeError")]
    assert xray_api._assignment.get() is None


@pytest.mark.asyncio
async def test_cache_interrupt_is_not_success(monkeypatch):
    monkeypatch.setattr(sub_cache,"_get_redis",AsyncMock(side_effect=TimeoutError()))
    result=await sub_cache.flush_response_report()
    assert not result["complete"] and not result["marked"]

@pytest.mark.asyncio
async def test_real_redis_pipeline_preserves_ttl_invalid_and_concurrent_write(tmp_path, monkeypatch):
    import shutil
    from redis.asyncio import Redis

    binary = shutil.which("redis-server")
    if not binary:
        pytest.skip("local Redis binary required")
    path = str(tmp_path / "r.sock")
    server = await asyncio.create_subprocess_exec(
        binary, "--port", "0", "--unixsocket", path, "--save", "", "--appendonly", "no",
        "--dir", str(tmp_path), stdout=asyncio.subprocess.DEVNULL)
    client = Redis(unix_socket_path=path,decode_responses=True,socket_timeout=2)
    try:
        for _ in range(100):
            if (tmp_path/"r.sock").exists():
                break
            await asyncio.sleep(.01)
        monkeypatch.setattr(sub_cache, "_get_redis", AsyncMock(return_value=client))
        async with client.pipeline(transaction=False) as pipe:
            for i in range(1000):
                pipe.set(f"sub:resp:{i}",json.dumps({"body":"last","stale":False}),ex=120)
            pipe.set("sub:resp:bad","broken")
            pipe.set("other","keep")
            await pipe.execute()
        report=await sub_cache.flush_response_report()
        assert report["complete"] and report["marked"]==1000 and report["failed"]==1
        assert await client.get("other")=="keep" and await client.get("sub:resp:bad")=="broken"
        assert 0<await client.ttl("sub:resp:0")<=120
        assert json.loads(await client.get("sub:resp:0"))==dict(body="last",stale=True)
        await client.set("sub:resp:0","fresh")
        assert await client.eval(sub_cache._MARK_IF_UNCHANGED,1,"sub:resp:0","last","stale")==0
        assert await client.get("sub:resp:0")=="fresh"
    finally:
        await client.aclose()
        if server.returncode is None:
            server.terminate()
        await asyncio.wait_for(server.wait(), 5)


@pytest.mark.asyncio
async def test_bulk_ssh_and_panel_proxy_limit_with_bad_item(monkeypatch):
    busy = peak = 0

    class PanelPool:
        @asynccontextmanager
        async def acquire(self):
            yield SimpleNamespace(fetch=AsyncMock(return_value=[
                dict(s,panel_proxy_path="") for s in nodes(35)]))

    async def work(sid):
        nonlocal busy,peak
        busy+=1
        peak=max(busy,peak)
        try:
            if sid==5:
                raise RuntimeError("private marker")
            await asyncio.sleep(.002)
        finally:
            busy-=1

    async def panel(sid,*args,**kw):
        await work(sid)
        return {"ok":True}

    async def ssh(srv,verb,*args):
        await work(srv["id"])
        return node_ssh.NodeResult(ok=True)

    monkeypatch.setattr(orch.db, "get_pool", AsyncMock(return_value=Pool()))
    monkeypatch.setattr(orch.server_store,"list_servers",AsyncMock(return_value=nodes(35)))
    monkeypatch.setattr(orch,"push_panel_proxy",panel)
    monkeypatch.setattr(node_ssh,"run",ssh)
    monkeypatch.setattr(servers.audit_log,"log_action_bounded",AsyncMock())
    req=SimpleNamespace(state=SimpleNamespace(owner_authenticated=True),client=None,headers={},
        app=SimpleNamespace(state=SimpleNamespace(db=PanelPool())),json=AsyncMock(return_value={"dry_run":True}))
    for result in (await servers.api_servers_set_panel_proxy_all(req),
                   await orch.harden_ssh_all_nodes(dry_run=True),await orch.harden_ssh_all_nodes(dry_run=False)):
        assert result["ok_count"]==34 and not result["results"][4]["ok"]
        assert peak==8 and "private marker" not in str(result)


@pytest.mark.asyncio
async def test_real_arq_liveness_and_queue(tmp_path, monkeypatch):
    import shutil
    from arq import create_pool
    from arq.connections import RedisSettings
    from arq.worker import Worker

    binary = shutil.which("redis-server")
    if not binary:
        pytest.skip("local Redis binary required")
    path = str(tmp_path / "worker.sock")
    server = await asyncio.create_subprocess_exec(
        binary, "--port","0","--unixsocket",path,"--save","","--appendonly","no","--dir",str(tmp_path),
        stdout=asyncio.subprocess.DEVNULL)
    redis=None
    try:
        for _ in range(100):
            if (tmp_path/"worker.sock").exists():
                break
            await asyncio.sleep(.01)
        redis=await create_pool(RedisSettings(unix_socket_path=path))
        monkeypatch.setattr(arq_client,"get_pool",AsyncMock(return_value=redis))
        settings=worker.AssignmentWorkerSettings
        with pytest.raises(arq_client.AssignmentUnavailable):
            await arq_client.enqueue_assignment("nightly_rebalance", manual=True)
        assert not await redis.zcard(settings.queue_name)
        monkeypatch.setattr(worker.device_service,"list_devices_needing_rebalance",AsyncMock(return_value=[]))
        monkeypatch.setattr(worker.device_service,"list_plan_devices_for_resync",AsyncMock(return_value=[]))
        monkeypatch.setattr(worker.server_store,"plan_routing_data",AsyncMock(return_value=([],[])))
        jobs=Worker(functions=settings.functions,redis_pool=redis,queue_name=settings.queue_name,
                    health_check_key=settings.health_check_key,health_check_interval=5,
                    keep_result=0,ctx={"db":Pool()},burst=True,handle_signals=False)
        await jobs.record_health()
        await arq_client.enqueue_assignment("nightly_rebalance",manual=True)
        await arq_client.enqueue_assignment("resync_plan_assignments",plan_id=1)
        with pytest.raises(arq_client.AssignmentUnavailable,match="уже"):
            await arq_client.enqueue_assignment("resync_plan_assignments",plan_id=1)
        assert await redis.zcard(settings.queue_name)==2
        await asyncio.wait_for(jobs.async_run(),8)
        assert jobs.jobs_complete==2 and not jobs.jobs_failed
        await jobs.close()
    finally:
        if redis:
            await redis.aclose()
        if server.returncode is None:
            server.terminate()
        await asyncio.wait_for(server.wait(),5)


@pytest.mark.asyncio
async def test_devices_serialize_by_panel_before_claiming_global_slot():
    slots = asyncio.Semaphore(2)
    locks = {}
    busy = set()
    peak = 0

    async def send(server):
        nonlocal peak
        sid = server["id"]
        assert sid not in busy
        busy.add(sid)
        peak = max(peak,len(busy))
        await asyncio.sleep(.005)
        busy.remove(sid)
        return True

    async def device(sid):
        failures = []
        with xray_api.assignment_panels(slots, failures, locks):
            results = await xray_api.assignment_gather([{"id":sid}],send,"qa",lambda s:False)
        assert results == [True] and not failures

    await asyncio.gather(device(1),device(1),device(2))
    assert peak == 2


@pytest.mark.asyncio
async def test_resync_partial_enqueue_report(monkeypatch):
    class Plans:
        @asynccontextmanager
        async def acquire(self):
            yield SimpleNamespace(fetch=AsyncMock(return_value=[dict(id=n) for n in range(10)]))

    async def enqueue(name,plan_id):
        if plan_id==3:
            raise arq_client.AssignmentUnavailable("worker offline")
        if plan_id==4:
            raise RuntimeError("PRIVATE")
        return SimpleNamespace(job_id=f"job-{plan_id}")

    monkeypatch.setattr(arq_client,"require_assignment_worker",AsyncMock())
    monkeypatch.setattr(arq_client,"enqueue_assignment",enqueue)
    monkeypatch.setattr(servers.audit_log,"log_action_bounded",AsyncMock())
    req=SimpleNamespace(state=SimpleNamespace(owner_authenticated=True),client=None,headers={},
        app=SimpleNamespace(state=SimpleNamespace(db=Plans())))
    response = await servers.api_resync_run(req)
    assert response["status"]=="error" and response["queued"]
    assert sum(result["ok"] for result in response["results"])==8
    assert "PRIVATE" not in str(response) and "#3" in response["msg"] and "#4" in response["msg"]
