"""Local transports only. No Cloudflare, Resend or billing API calls."""
import json
from unittest.mock import AsyncMock
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest

from api.admin.payments import payment_label
from api.client_app import create_app
from core import config, owner, runtime_services as runtime, service_creds, services, turnstile
from stores import customer_auth, project_settings
from stores.pricing import Invalid
from tests.client_preview import Preview
from tests.test_client62 import pool, qa
from tests.test_telegram63 import client


@pytest.mark.parametrize("provider,code,label",[
    ("lava","auto","LAVA"),("platega","2","Platega · СБП"),("stars","xtr","Telegram Stars"),
    ("test",None,"Тестовая оплата"),("referral",None,"Реферальные средства"),
    ("admin",None,"Ручная выдача"),("balance",None,"Баланс"),("promo",None,"Промокод"),
    ("freekassa",None,"FreeKassa"),(None,None,"")])
def test_payment_label(provider,code,label):
    assert payment_label(provider,code)==label


@pytest.mark.asyncio
async def test_provision_verify_and_owner_only(monkeypatch,tmp_path):
    tmp_path.chmod(0o700)
    monkeypatch.setenv("IMPERIA_OWNER_DIR",str(tmp_path))
    monkeypatch.delenv("IMPERIA_RUNTIME_SERVICES",raising=False)
    owner.initialize()
    site,secret,api_key,account=[uuid4().hex for _ in range(4)]
    assert not turnstile.status()["enabled"]
    credentials={}
    def write(kind,key,value):
        ref=uuid4().hex
        credentials[ref]=value
        return ref
    monkeypatch.setattr(service_creds,"write",write)
    monkeypatch.setattr(service_creds,"read",lambda kind,key,ref:credentials[ref])
    monkeypatch.setattr(service_creds,"prune",lambda refs:None)
    with owner.db(True) as c:
        services.persist(c,"cloudflare",dict(CF_ACCOUNT_ID=account,CF_INSTALL_TOKEN=api_key))
        c.execute("UPDATE integrations SET enabled=1 WHERE kind='cloudflare'")
    def create(req):
        assert req.headers["authorization"]=="Bearer "+api_key
        assert req.url.path==f"/client/v4/accounts/{account}/challenges/widgets"
        if req.method=="GET":
            return httpx.Response(200,json=dict(success=True,result=[]))
        assert req.method=="POST"
        body=json.loads(req.content)
        assert body["mode"]=="managed" and body["domains"]==[config.MAIN_DOMAIN]
        return httpx.Response(200,json=dict(success=True,result=dict(sitekey=site,secret=secret)))
    with pytest.raises(Invalid,match="Turnstile → Edit"):
        await turnstile.create_widget(transport=httpx.MockTransport(lambda r:httpx.Response(403)))
    factory=turnstile.create_widget
    monkeypatch.setattr(turnstile,"create_widget",lambda:factory(transport=httpx.MockTransport(create)))
    status=await turnstile.configure(dict(action="create"))
    assert status["enabled"] and status["has_secret"] and status["sitekey"]==site
    assert secret not in json.dumps(status)
    with owner.db() as c:
        assert secret.encode() not in c.execute("SELECT data FROM integrations WHERE kind='turnstile'").fetchone()[0]
        assert "turnstile" not in str(services.public(c))
    profiles=runtime.load_profiles({})
    assert all(("turnstile" in runtime.project(profiles,u))==(u=="imperia-client.service") for u in runtime.ROLES)
    monkeypatch.setattr(runtime,"_current",runtime.project(profiles,"imperia-client.service"))
    assert turnstile.public_key()==site
    proof=uuid4().hex
    verdict=dict(success=True,hostname=config.MAIN_DOMAIN,action="mail")
    def verify(req):
        assert req.method=="POST" and str(req.url)==turnstile.VERIFY
        body=parse_qs(req.content.decode())
        assert body["response"]==[proof] and body["secret"]==[secret]
        return httpx.Response(200,json=verdict)
    async def submit():
        await turnstile.verify({"cf-turnstile-response":proof},"127.0.0.1","mail",transport=httpx.MockTransport(verify))
    await submit()
    for key,value in (("hostname","other.invalid"),("action","confirm"),("success",False)):
        old=verdict[key]
        verdict[key]=value
        with pytest.raises(Invalid):
            await submit()
        verdict[key]=old
    saved=await turnstile.configure(dict(action="save",enabled=False,sitekey=site))
    assert not saved["enabled"] and saved["has_secret"]
    assert runtime.load_profiles(profiles)["turnstile"]["disabled"]
    changed=await turnstile.configure(dict(action="save",enabled=True,sitekey=uuid4().hex,secret=uuid4().hex))
    assert changed["enabled"] and changed["sitekey"]!=site


@qa
@pytest.mark.asyncio
async def test_siteverify_required_before_auth_and_mail(pool,monkeypatch):
    cfg=dict(TURNSTILE_SECRET=uuid4().hex,TURNSTILE_SITE=uuid4().hex)
    monkeypatch.setattr(turnstile,"client_config",lambda:cfg)
    login=AsyncMock()
    mail=AsyncMock()
    monkeypatch.setattr(customer_auth,"password_login",login)
    monkeypatch.setattr(customer_auth,"begin",mail)
    app=create_app(Preview())
    app.state.db=pool
    async with client(app) as web:
        page=await web.get("/login")
        assert "https://challenges.cloudflare.com" in page.headers["Content-Security-Policy"]
        info=await web.get("/api/site")
        assert info.json()["turnstile"]==cfg["TURNSTILE_SITE"] and cfg["TURNSTILE_SECRET"] not in info.text
        for channel in ("password","email"):
            r=await web.post("/api/signin",json=dict(channel=channel,email="test@example.test"))
            assert r.status_code==409 and "человек" in r.text
        r=await web.post("/api/verify",json=dict(id=str(uuid4()),code="invalid"))
        assert r.status_code==409 and "человек" in r.text
        login.assert_not_awaited()
        mail.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup",["saved","zone","accounts"])
async def test_turnstile_lookup_reuse_only_project_exact_domain_and_pagination(monkeypatch,lookup):
    domain="test.example.org"
    account,site,secret,api_key=[uuid4().hex for _ in range(4)]
    monkeypatch.setattr(config,"MAIN_DOMAIN",domain)
    monkeypatch.setattr(project_settings,"brand",lambda:"VPN Imperia")
    monkeypatch.setattr(turnstile,"_profile",lambda:dict(CF_ACCOUNT_ID=account if lookup=="saved" else "",CF_INSTALL_TOKEN=api_key))
    path=f"/client/v4/accounts/{account}/challenges/widgets"
    own=dict(name="VPN Imperia ("+domain+")",domains=[domain],sitekey=site)
    seen=[]
    def mock(req):
        assert req.method=="GET"
        seen.append(req.url.path)
        result=lambda data,**params:httpx.Response(200,json=dict(success=True,result=data,**params))
        if req.url.path=="/client/v4/zones":
            assert lookup!="saved" and req.url.params["name"]=="example.org"
            if lookup=="accounts":
                return httpx.Response(403)
            return result([dict(name="example.org",account=dict(id=account))])
        if req.url.path=="/client/v4/accounts":
            assert lookup=="accounts"
            return result([dict(id=account)])
        if req.url.path==path:
            page=int(req.url.params["page"])
            rows=([dict(own,name="Other",sitekey=uuid4().hex),
                   dict(own,domains=["x."+domain,"example.org"],sitekey=uuid4().hex)] if page==1 else [own])
            return result(rows,result_info=dict(page=page,per_page=2,total_count=3))
        assert req.url.path==path+"/"+site
        return result(dict(own,secret=secret))
    assert await turnstile.create_widget(transport=httpx.MockTransport(mock))==(site,secret,True)
    assert seen[-3:]==[path,path,path+"/"+site]
    assert ("/client/v4/zones" in seen)==(lookup!="saved")
    assert ("/client/v4/accounts" in seen)==(lookup=="accounts")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode",["foreign","hidden","multiple","broken"])
async def test_turnstile_only_collection_post_no_changes_to_widgets(monkeypatch,mode):
    domain="test.example.org"
    account,site,secret=[uuid4().hex for _ in range(3)]
    monkeypatch.setattr(config,"MAIN_DOMAIN",domain)
    monkeypatch.setattr(project_settings,"brand",lambda:"VPN Imperia")
    monkeypatch.setattr(turnstile,"_profile",lambda:dict(CF_ACCOUNT_ID="" if mode=="multiple" else account,
                                                         CF_INSTALL_TOKEN=uuid4().hex))
    path=f"/client/v4/accounts/{account}/challenges/widgets"
    name=f"VPN Imperia ({domain})"
    item=dict(name=name,domains=[domain],sitekey=site)
    posts=[]
    def mock(req):
        assert req.method in ("GET","POST")
        result=lambda data:httpx.Response(200,json=dict(success=True,result=data))
        if req.method=="POST":
            assert mode=="foreign" and req.url.path==path
            assert json.loads(req.content)==dict(name=name,mode="managed",domains=[domain])
            posts.append(req.url.path)
            return result(dict(item,secret=secret))
        if req.url.path=="/client/v4/zones":
            return result([])
        if req.url.path=="/client/v4/accounts":
            return result([dict(id=account),dict(id=uuid4().hex)])
        if req.url.path==path:
            if mode=="broken":
                return httpx.Response(503)
            if mode=="hidden":
                return result([item])
            return result([dict(item,domains=["other.example.org"]),dict(item,name="not this project")])
        assert mode=="hidden" and req.url.path==path+"/"+site
        return result(item)
    transport=httpx.MockTransport(mock)
    if mode=="foreign":
        assert await turnstile.create_widget(transport=transport)==(site,secret,False)
        assert posts==[path]
    else:
        with pytest.raises(Invalid):
            await turnstile.create_widget(transport=transport)
        assert not posts
