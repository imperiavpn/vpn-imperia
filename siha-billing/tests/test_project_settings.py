"""Functional guardrails for project settings. External providers stay offline."""
import asyncio
import base64
import copy
import json
import os
from pathlib import Path
import re
from unittest.mock import patch

import pytest

from stores import checkout,config_files,project_settings as ps
from core import config,services,app_registry

ROOT=Path(__file__).resolve().parents[1]
def test_no_old_brand_or_second_project_editor():
    visible=["api/admin_app.py","api/support_widget.py","api/web.py","core/brand.py",
             "core/mail.py","panel/xray_json.py","stores/notifications.py","stores/slot_json.py",
             "stores/lifeline.py","stores/sub_settings.py","stores/site_content_store.py",
             "stores/payments.py","stores/landing_store.py","bot/bot.py","bot/bot_content.py",
             "bot/support_bot.py"]
    visible.extend(["landing.json.example","core/howto.json.example","business_settings.json.example"])
    for path in [*(ROOT/f for f in visible),*ROOT.glob("frontend/**/*.html"),*ROOT.glob("frontend/**/*.js")]:
        assert not re.search(r"(?i)siha\s?vpn|сиха\s?впн",path.read_text("utf8")),path.name
    assert not set(ps.CONFIG)&set(services.FIELDS)
    assert not set(ps.CONFIG)&set(config._HOT_KEYS)-{"CABINET_BASE_URL"}
    from stores import sub_settings
    assert not set(ps.LINKED)&set(sub_settings.DEFAULTS)
    for name in ps.FILES:
        with pytest.raises(ValueError):
            config_files.save_file(name,"{}")
    for key in ["BOT_USERNAME","APP_LINK_PROVIDER_NAME","CHANNEL_URL","SUPPORT_URL","SUPPORT_EMAIL",
                "FALLBACK_CABINET_URL","BOT_URL","APPAZ_PUBLISH_BASE_URL","CABINET_BASE_URL"]:
        with pytest.raises(ValueError):
            config_files.save_file("business_settings.json",json.dumps({key:"bypass"}))

@pytest.mark.parametrize("value",["http://example.org/appaz-deploy","https://example.org/a",
    "https://example.org/appaz-deploy?q=1","https://name@example.org/appaz-deploy",
    "https://example.org/appaz-deploy/other","https://example.org/appaz-deploy#hash"])
def test_publish_address_validation(value):
    with pytest.raises(ps.Invalid):
        ps.validate_project(dict(ps.DEFAULT,appaz_publish_base_url=value))

def test_snapshot_placeholders(monkeypatch):
    from api import web
    from stores import payments
    from bot import bot_content
    v=ps.validate_project(dict(ps.DEFAULT,brand_name="Мой проект",support_url="",channel_url="",
        support_email="mail@example.org",cabinet_url="https://cabinet.example.org",bot_username="test_project_bot"))
    fake=dict(project={"revision":9,"data":v},
        apps={"data":{"apps":{},"os_layout":{}}},
        payments={"data":{"methods":[dict(enabled=True,id="trial",site=True,bot=False)]}},
        howto={"data":{"sets":{"*":[{"text":"{brand_name}"}]}}})
    monkeypatch.setattr(ps,"_snapshot",fake)
    monkeypatch.setenv("SUPPORT_URL","https://other.invalid")
    assert config.SUPPORT_URL==""
    assert config.BOT_URL=="https://t.me/test_project_bot"
    assert config.REFERRAL_URL_TEMPLATE=="https://cabinet.example.org/?ref={user_short}"
    assert ps.expand("{brand_name} {support_email} {full_name}")=="Мой проект mail@example.org {full_name}"
    assert "Мой проект" in web._landing_seo_head()
    assert "Мой проект" in web._tgapp_loader()
    assert ps.title("server_description")=="Мой проект Smart"
    assert base64.b64decode(ps.headers()["profile-title"].split(":")[1]).decode()=="Мой проект"
    assert "Мой проект" in ps.admin_html("__PROJECT_NAME__")
    assert not app_registry.all_apps_layout()
    assert bot_content.load_howto()["sets"]["*"][0]["text"]=="Мой проект"
    assert payments.enabled_methods("bot")==[] and len(payments.enabled_methods("site"))==1
    assert not ps.headers("support_url")
    from core import app_links
    fake["apps"]["data"]["apps"]["custom"]={"encoder":"v2raytun"}
    assert app_links._import_format("custom")=="v2raytun"
    assert app_links._import_format("removed")=="plain"
    assert ps.values(dict(v,description="Добро пожаловать в {brand_name}"))["description"]=="Добро пожаловать в Мой проект"
    with pytest.raises(ps.Invalid):
        ps.validate_project(dict(v,profile_title="{BOT_TOKEN}"))
    with pytest.raises(ps.Invalid):
        ps.validate_project(dict(v,logo="data:image/svg+xml;base64,YQ=="))

def test_catalog_is_canonical():
    method=dict(id="sbp",title="СБП",provider="platega",code="2")
    row=ps.validate_payments({"methods":[method]})["methods"][0]
    assert row["bot"] and row["site"]
    assert row["mini"]
    off=dict(row,site=False,bot=False,mini=False)
    assert ps.validate_payments({"methods":[off]})["methods"]==[off]
    for changed in [dict(row,mini=1),dict(row,code="unexpected"),dict(row,provider="stars")]:
        with pytest.raises(ps.Invalid):
            ps.validate_payments({"methods":[changed]})
    with pytest.raises(ps.Invalid):
        ps.validate_payments({"methods":[row,row]})
    for cfg in [{"pricing":{"items":[{"plan_id":45}]}},{"pricing":{"items":[{"plan_id":1,"price":300}]}},
                {"apps":{"items":[{"title":"duplicate"}]}},{"hero":{"title_line1":"100 ₽"}}]:
        with pytest.raises(ps.Invalid):
            ps.validate_landing(cfg,{1:True})
    with pytest.raises(ps.Invalid):
        ps.validate_apps({"apps":{},"os_layout":{"iOS":[{"app":"ghost"}]}})

@pytest.mark.asyncio
async def test_project_invalidation_only_sends_signal(monkeypatch,caplog):
    from unittest.mock import AsyncMock
    from core import redis_store
    client=AsyncMock()
    monkeypatch.setattr(redis_store,"get_redis",AsyncMock(return_value=client))
    await ps._notify()
    client.publish.assert_awaited_once_with(ps._CHANNEL,"refresh")
    client.publish.side_effect=ConnectionError("private connection data")
    await ps._notify()
    assert "using revision checks" in caplog.text and "private connection data" not in caplog.text


@pytest.mark.asyncio
async def test_project_monitor_wakeup_and_missed_signal(monkeypatch):
    from unittest.mock import AsyncMock
    from core import redis_store
    subscribed=asyncio.Event()
    closed=asyncio.Event()
    async def listen(channel,on_message,**kwargs):
        assert channel==ps._CHANNEL
        try:
            subscribed.set()
            on_message({"data":"ignore untrusted payload"})
            await asyncio.Event().wait()
        finally:
            closed.set()
    new=asyncio.Event()
    seq=iter([1,2])
    async def revisions(*args,**kw):
        return [dict(section="project",revision=next(seq,2))]
    async def update(pool):
        ps.install({"project":{"revision":ps.revision()+1,"data":{"brand_name":"db"}}})
        new.set()
    pool=AsyncMock()
    pool.fetch.side_effect=revisions
    monkeypatch.setattr(redis_store,"pubsub_listen_forever",listen)
    monkeypatch.setattr(ps,"_snapshot",{})
    monkeypatch.setattr(ps,"_RECHECK_SECONDS",60)
    monkeypatch.setattr(ps,"refresh",update)
    task=asyncio.create_task(ps.monitor(pool))
    try:
        await asyncio.wait_for(subscribed.wait(),1)
        await asyncio.wait_for(new.wait(),1)
        assert ps.revision()==1
        new.clear()
        # Simulate another process that missed the message during a Redis outage.
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
        assert closed.is_set()
        monkeypatch.setattr(ps,"_RECHECK_SECONDS",0.03)
        monkeypatch.setattr(redis_store,"pubsub_listen_forever",lambda *a,**kw: asyncio.sleep(60))
        task=asyncio.create_task(ps.monitor(pool))
        await asyncio.wait_for(new.wait(),1)
        assert ps.revision()==2
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_content_atomicity_and_channels(monkeypatch):
    if (os.getenv("TERMS_QA"),config.DB_NAME)!=("1","imperia_terms_test"):
        pytest.skip("isolated PostgreSQL profile only")
    from core import db
    pool=await db.create_pool(min_size=1,max_size=5)
    monkeypatch.setattr(ps,"_snapshot",{})
    try:
        assert await pool.fetchval("SELECT current_database()")=="imperia_terms_test"
        async with pool.acquire() as c:
            await ps.migrate(c)
        initial=await ps.read(pool)
        async def change(key,value,rev,**extra):
            return await ps.save(pool,key,dict(data=value,revision=rev,**extra),"qa-project")
        orig=initial["project"]
        assert await ps.publish_base(pool)==orig["data"]["appaz_publish_base_url"]
        doc=dict(orig["data"],brand_name="Test QA",channel_url="")
        result=await asyncio.gather(*(change("project",doc,orig["revision"]) for _ in range(2)),return_exceptions=True)
        assert sum(isinstance(x,ps.Conflict) for x in result)==1
        assert sum(isinstance(x,dict) for x in result)==1
        async with pool.acquire() as c:
            with patch.object(ps,"initial",side_effect=AssertionError):
                await ps.migrate(c)
        assert (await ps.read(pool))["project"]["data"]["channel_url"]==""
        invalid=dict(doc,appaz_publish_base_url="https://other.invalid/appaz-deploy")
        with pytest.raises(ps.Invalid):
            await change("project",invalid,orig["revision"]+1)
        from core import redis_store
        # A Redis failure after commit must leave the new revision durable and visible.
        with patch.object(redis_store,"get_redis",side_effect=ConnectionError) as offline:
            await change("project",orig["data"],orig["revision"]+1)
            offline.assert_awaited_once()
        assert (await ps.read(pool))["project"]["revision"]==orig["revision"]+2==ps.revision()
        m=initial["payments"]
        payload={"methods":[dict(id="sbp",code="2",title="СБП",provider="platega",site=False,bot=True)]}
        r=await change("payments",payload,m["revision"])
        # Old publications inherit the bot flag until a separate Mini App choice is saved.
        assert [x["id"] for x in await checkout.available_methods(pool,"bot")]==["sbp"]
        assert [x["id"] for x in await checkout.available_methods(pool,"mini")]==["sbp"]
        assert not await checkout.available_methods(pool,"site")
        payload["methods"].append(dict(id="xtr",title="Stars",code="xtr",provider="stars",site=False,bot=True,
                                       rate_mode="auto"))
        r=await change("payments",payload,r["revision"])
        assert [x["id"] for x in await checkout.available_methods(pool,"bot")]==["sbp","xtr"]
        assert not await checkout.available_methods(pool,"site")
        await change("payments",m["data"],r["revision"])
        log=await pool.fetchval("SELECT details FROM audit_log WHERE who='qa-project' ORDER BY id DESC LIMIT 1")
        assert "revision" in str(log) and "СБП" not in str(log)
    finally:
        await pool.close()
@pytest.mark.asyncio
async def test_project_apis_and_readers(monkeypatch):
    if (os.getenv("TERMS_QA"),config.DB_NAME)!=("1","imperia_terms_test"):
        pytest.skip("isolated PostgreSQL profile only")
    from core import db
    from bot import bot_content
    from stores import landing_store
    from api.admin import project_settings as admin,content,dashboard,payments
    from api import web
    from PIL import Image
    from fastapi import FastAPI,Request
    import io
    import httpx
    app=FastAPI()
    for module in (admin,content,dashboard,payments):
        app.include_router(module.router)
    @app.middleware("http")
    async def identity(request:Request,next_request):
        request.state.owner_authenticated=request.headers.get("x-qa")=="yes"
        return await next_request(request)
    monkeypatch.setattr(ps,"_snapshot",{})
    pool=await db.create_pool(min_size=1,max_size=5)
    app.state.db=pool
    monkeypatch.setattr(web.app.state,"db",pool,raising=False)
    try:
        assert await pool.fetchval("SELECT current_database()")=="imperia_terms_test"
        async with pool.acquire() as c:
            await ps.migrate(c)
        before=await ps.read(pool)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://test.invalid") as client:
            base="/admin/api/project/"
            assert (await client.post(base+"project",json={})).status_code==401
            client.headers["x-qa"]="yes"
            for filename in ps.FILES:
                r=await client.post("/admin/api/config/file/save",json={"name":filename,"content":"{}"})
                assert r.json()["status"]=="error"
            for path in ("bot/howto","landing","payment-methods","payment-methods/picker"):
                assert (await client.post("/admin/api/"+path,json={})).json()["status"]=="error"
            with patch.object(ps,"catalog",side_effect=TimeoutError):
                assert (await client.get(base+"landing")).json()["catalog_error"]
            stream=io.BytesIO()
            Image.new("RGB",(5,5),"navy").save(stream,"PNG")
            png=base64.b64encode(stream.getvalue()).decode()
            r=await client.post("/admin/api/landing/upload",json=dict(mime="image/png",kind="landing",data_base64=png))
            url=r.json()["url"]
            response=await web.admin_media("landing",url.rsplit("/",1)[-1])
            assert response.body==stream.getvalue()
            changes={
              "project":dict(before["project"]["data"],logo="data:image/png;base64,"+png,brand_name="QA Project",
                             support_email="mail@example.org",support_url="",channel_url=""),
              "howto":{"sets":{"*":[{"text":"Помощь {support_email}","blocks":["support"]}]}},
              "apps":{"apps":{"qa":{"title":"QA","store":{},"encoder":"plain","logo":url}},
                      "os_layout":{"iOS":[{"app":"qa"}]}},
              "landing":{"hero":{"title_line1":"Кабинет {brand_name}","subtitle":"Почта {support_email}"}}}
            try:
                for k,v in changes.items():
                    req={"data":v,"revision":before[k]["revision"]}
                    assert (await client.post(base+k,json={**req,"preview":True})).status_code==200
                    assert (await ps.read(pool))[k]["revision"]==req["revision"]
                    res=await client.post(base+k,json=req)
                    assert res.status_code==200,(k,res.status_code)
                    assert (await client.post(base+k,json=req)).status_code==409
                assert app_registry.app_meta("qa")["title"]=="QA"
                assert not app_registry.app_meta("happ")
                assert landing_store.load()["hero"]["title_line1"]=="Кабинет QA Project"
                assert bot_content.load_howto()["sets"]["*"][0]["text"]=="Помощь mail@example.org"
                assert "QA Project" in web._doc_page("Тест","body")
                assert "data:image/png" in web._brand.header_logo_html()
                assert "mail@example.org" not in str(await pool.fetch(
                    "SELECT details FROM audit_log WHERE action='project.publish' ORDER BY id DESC LIMIT 10"))
            finally:
                for k in reversed(changes):
                    r=(await ps.read(pool))[k]
                    await ps.save(pool,k,dict(data=before[k]["data"],revision=r["revision"]),"qa-revert")
    finally:
        await pool.close()
