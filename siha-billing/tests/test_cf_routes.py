"""Cloudflare routing is tested with isolated owner state and fake API responses."""
import asyncio
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from api.admin import auth, proxies
from core import cloudflare, owner, service_routes as routes, node_cloudflare
from stores import edge_dns, edge_cert, edge_renew

ACCOUNT = dict(CF_ACCOUNT_ID="a"*32,CF_INSTALL_TOKEN="mock")
ZONE = {"id":"z","name":"example.invalid","account":{"id":"a"*32},"status":"active"}
NAME = "vpn.example.invalid"


@pytest.fixture
def local(tmp_path,monkeypatch):
    tmp_path.chmod(0o700)
    monkeypatch.setenv("IMPERIA_OWNER_DIR",str(tmp_path))
    with owner.db(True) as c:
        c.execute("""CREATE TABLE service_routes(kind TEXT PRIMARY KEY, route TEXT NOT NULL,
                   CHECK(kind <> 'cloudflare' OR route='direct'))""")
        c.execute("INSERT INTO service_routes VALUES('bot','master_proxy')")
        c.execute("INSERT INTO service_routes VALUES('cloudflare','direct')")
    owner.initialize()
    owner.initialize()
    with owner.db(True) as c:
        c.execute("INSERT INTO integrations VALUES('cloudflare',1,?)",(b"{}",))
    return tmp_path


def test_migration_and_confirmation(local):
    assert routes.route("bot")=="master_proxy"
    assert routes.route("cloudflare")=="direct"
    with owner.db(True) as c:
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE service_routes SET route='master_proxy' WHERE kind='cloudflare'")
        with pytest.raises(ValueError,match="403"):
            proxies.save_route(c,"cloudflare","master_proxy")
        proxies.save_route(c,"cloudflare","master_proxy",confirmed=True)
    owner.initialize()
    assert routes.route("cloudflare")=="master_proxy"
    with owner.db(True) as c:
        proxies.save_route(c,"cloudflare","direct")
    assert routes.route("cloudflare")=="direct"


@pytest.mark.asyncio
async def test_api_requires_boolean_and_probe_does_not_save(local):
    req=SimpleNamespace(state=SimpleNamespace(owner_authenticated=True,owner_ip="127.0.0.1",owner_agent="qa"),
        cookies={},app=SimpleNamespace(state=SimpleNamespace(db=None)))
    body=dict(action="service",kind="cloudflare",route="master_proxy",values={})
    with patch.object(node_cloudflare,"profile",return_value=ACCOUNT) as model, \
         patch.object(node_cloudflare.Cloudflare,"probe",autospec=True,return_value=("ok",[])) as probe:
        for op in ("save","test"):
            for value in (False,None,"true",1):
                response=await auth.manage(req,dict(body,op=op,confirm_cf_proxy=value))
                assert response.status_code==400 and routes.CF_WARNING in json.loads(response.body)["msg"]
        assert not model.called
        response=await auth.manage(req,dict(body,op="test",confirm_cf_proxy=True))
        assert response.status_code==200 and probe.call_args.args[0].route=="master_proxy"
        assert routes.route("cloudflare")=="direct"
    with patch.object(owner,"valid_ticket",return_value=True), \
         patch.object(auth.services,"update",return_value="cloudflare"), \
         patch.object(auth.services,"prune"),patch("core.audit_log.log_action_bounded",AsyncMock()) as audit:
        response=await auth.manage(req,dict(body,op="save",confirm_cf_proxy=True))
        assert response.status_code==200 and routes.route("cloudflare")=="master_proxy"
        assert audit.await_count==1


@pytest.fixture
def api(local,monkeypatch):
    calls=[]
    real=httpx.AsyncClient
    state=SimpleNamespace(calls=calls,deny="",node=routes.Endpoint(2,1,"node.invalid","192.0.2.1","u","fake"))
    def client(**kw):
        assert kw["trust_env"] is False
        via=kw.get("proxy")
        if via:
            assert "transport" not in kw
            assert str(via.url)==state.node.url
        def handler(req):
            method=req.method
            path=req.url.path.split("/client/v4")[-1]
            data=json.loads(req.content) if req.content else {}
            calls.append((method,path,data,bool(via)))
            assert req.url.host=="api.cloudflare.com"
            if state.deny==path:
                return httpx.Response(403,text="not JSON")
            if path=="/zones":
                result=[ZONE]
            elif method=="GET":
                result=[{"id":"a","name":NAME,"type":"A","content":"8.8.8.8","comment":edge_dns.TAG+"5"}]
                if getattr(state,"tag",None):
                    result=[dict(id="txt",type="TXT",name="_acme-challenge."+NAME,comment=state.tag)]
            else:
                result={"id":"rec"}
                if data.get("type")=="TXT":
                    state.tag=data["comment"]
            return httpx.Response(200,json={"success":True,"result":result})
        return real(transport=httpx.MockTransport(handler),trust_env=False)
    monkeypatch.setattr(httpx,"AsyncClient",client)
    monkeypatch.setattr(edge_dns,"profile",lambda kind:ACCOUNT)
    monkeypatch.setattr(cloudflare.config,"CF_API_TOKEN","mock")
    monkeypatch.setattr("core.db.get_pool",AsyncMock(return_value=object()))
    monkeypatch.setattr("stores.master_proxies.active",AsyncMock(return_value={"server_id":2}))
    monkeypatch.setattr(routes,"endpoint",lambda row:state.node)
    return state


def enable():
    with owner.db(True) as c:
        proxies.save_route(c,"cloudflare","master_proxy",confirmed=True)


@pytest.mark.asyncio
async def test_all_clients_and_live_route_change(api):
    cf=node_cloudflare.Cloudflare(ACCOUNT)
    d=dict(id=5,name=NAME,proxied=False)
    for via in (False,True):
        if via:
            enable()
        api.calls.clear()
        await cf.probe()
        await cf.dns_only("z","b"*32)
        await cf.create("z",NAME,"1.1.1.1","test")
        await edge_dns.apply(d,["1.1.1.1"],False)
        await edge_cert.issue(NAME,"test@example.invalid",dry=True)
        assert (await cloudflare.push_domain_a_records(NAME,["1.1.1.1"],dry_run=False))["ok"]
        assert len(api.calls)>=11 and all(c[3]==via for c in api.calls)
    api.node=routes.Endpoint(3,2,"next.invalid","192.0.2.2","u","fake")
    await cf.zones()
    assert api.calls[-1][3]


@pytest.mark.asyncio
async def test_403_no_followup_deletions(api):
    enable()
    api.deny="/zones/z/dns_records/batch"
    for job in (cloudflare.push_domain_a_records(NAME,["1.1.1.1"],dry_run=False),
                cloudflare.push_domain_cname(NAME,"next.invalid",dry_run=False),
                cloudflare.delete_domain_records(NAME,dry_run=False)):
        api.calls.clear()
        result=await job
        assert not result["ok"] and not result["applied"] and "403" in result["errors"][0]
        assert [c[0] for c in api.calls]==["GET","GET","POST"]
        assert api.calls[-1][2]["deletes"]==[{"id":"a"}]
    api.calls.clear()
    with pytest.raises(ValueError,match="403"):
        await edge_dns.apply(dict(id=5,name=NAME,proxied=False),["1.1.1.1"],False)
    assert [c[0] for c in api.calls]==["GET","GET","POST"]
    api.deny="/zones"
    with pytest.raises(ValueError,match="403"):
        await node_cloudflare.Cloudflare(ACCOUNT).probe()
    assert all(c[3] for c in api.calls)


@pytest.mark.asyncio
async def test_empty_pool_never_falls_back(api):
    enable()
    with patch("stores.master_proxies.active",AsyncMock(return_value=None)):
        with pytest.raises(ValueError,match="прокси"):
            await node_cloudflare.Cloudflare(ACCOUNT).zones()
        with pytest.raises(ValueError,match="прокси"):
            await edge_cert.issue(NAME,"test@example.invalid",dry=True)
        assert not (await cloudflare.delete_domain_records(NAME,dry_run=False))["ok"]
    assert not api.calls


@pytest.mark.asyncio
async def test_dns01_hooks(api,local):
    enable()
    cf=await edge_dns.provider()
    async with await asyncio.start_unix_server(edge_cert.dns_handler(local,NAME,cf,"z"),str(local/"dns.sock")):
        with patch.dict(os.environ,EDGE_WORK=str(local),CERTBOT_DOMAIN=NAME,CERTBOT_VALIDATION="x"*43), \
             patch("sys.argv",["hook","auth"]),patch.object(edge_cert.asyncio,"sleep",AsyncMock()):
            await edge_cert.hook()
        with patch.dict(os.environ,EDGE_WORK=str(local),CERTBOT_DOMAIN=NAME),patch("sys.argv",["hook","clean"]):
            await edge_cert.hook()
    assert [c[0] for c in api.calls]==["POST","GET","DELETE"]
    assert api.calls[-1][1].endswith("/txt") and all(c[3] for c in api.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("forbidden",[True,False])
async def test_renewal_uses_owner_route_outside_certbot(api,local,forbidden):
    from stores import edge_flow as flow
    from contextlib import asynccontextmanager
    enable()
    if forbidden:
        api.deny="/zones/z/dns_records"

    async def certbot(*args,env,**kwargs):
        assert "IMPERIA_OWNER_DIR" not in env and "CREDENTIALS_DIRECTORY" not in env
        assert env["EDGE_WORK"] in args
        folder=Path(env["EDGE_WORK"])
        async def run():
            for op in ("auth","clean"):
                with patch.dict(os.environ,EDGE_WORK=str(folder),CERTBOT_DOMAIN=NAME,CERTBOT_VALIDATION="x"*43), \
                     patch("sys.argv",["hook",op]),patch.object(edge_cert.asyncio,"sleep",AsyncMock()):
                    try:
                        await edge_cert.hook()
                    except ValueError:
                        assert forbidden and op=="auth"
            if not forbidden:
                live=folder/"live"/NAME
                live.mkdir(parents=True)
                for f in ("fullchain.pem","privkey.pem"):
                    (live/f).write_text("fixture")
        return SimpleNamespace(wait=run,returncode=int(forbidden))

    dbconn=AsyncMock()
    dbconn.fetch.return_value=[{"id":5}]
    dbconn.fetchval.side_effect=[True,"test@example.invalid",True]
    @asynccontextmanager
    async def acquire():
        yield dbconn
    pool=SimpleNamespace(acquire=acquire)
    with patch.object(edge_renew.db,"get_pool",AsyncMock(return_value=pool)), \
         patch.object(edge_renew.db,"close_pool",AsyncMock()), \
         patch.object(flow.ed,"get_domain",AsyncMock(return_value=dict(id=5,name=NAME,edge_live=False))), \
         patch.object(flow.inv,"sync",AsyncMock(return_value=dict(warning="",items=[]))), \
         patch.object(flow.inv,"targets",return_value=[]), \
         patch.object(edge_cert,"seal") as seal,patch.object(asyncio,"create_subprocess_exec",certbot):
        assert await edge_renew.renew_due()==int(forbidden)
        assert seal.called is not forbidden
    assert [c[0] for c in api.calls]==(["GET","POST"] if forbidden else ["GET","POST","GET","DELETE"])
    assert all(c[3] for c in api.calls)
