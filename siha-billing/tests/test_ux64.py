"""Integration checks with signed demo identities and isolated PostgreSQL only."""
import base64
from datetime import datetime, UTC, timedelta
from types import SimpleNamespace as NS
from uuid import uuid4, UUID
from unittest.mock import AsyncMock

import pytest

from api.admin import dashboard, users, subscription_settings as settings
from bot import imperial
from core import config, mail
from stores import account_merge, customer_auth as auth, monthly_traffic as meter, slot_json, users_store
from stores.pricing import Invalid
from tests.client_preview import Preview
from tests.test_client62 import pool, qa
from tests.test_telegram63 import tid, launch


def test_link_registry_and_supported_headers():
    urls={"web":"https://example.test","telegram":"https://t.me/qa_bot","support":"https://example.test/help"}
    row=dict(sub_decoy="",slot_profile_hours=12)
    for name,value in urls.items():
        row["profile_"+name+"_url"]=value
    for app in meter.CLIENT_LINKS:
        assert not meter.publication(row,app)
    for name in urls:
        row["profile_"+name+"_enabled"]=True
    assert meter.publication(row,"happ")=={"profile-web-page-url":urls["web"],"support-url":urls["telegram"]}
    assert meter.publication(row,"incy")=={"profile-web-page-url":urls["web"],
            "premium-url":urls["telegram"],"support-url":urls["support"]}
    assert not meter.publication(row,"generic","OtherApp/1")
    v2=meter.publication(row,"generic","v2rayTUN/ios")
    assert set(v2)=={"announce-url","announce"}
    assert base64.b64decode(v2["announce"].split(":")[1]).decode()==meter.LINK_LABELS["telegram"]
    row["profile_links"]={"happ":["off","web"],"incy":["support","off","telegram"],"v2raytun":["support"]}
    assert meter.publication(row,"happ")=={"support-url":urls["web"]}
    assert meter.publication(row,"incy")=={"profile-web-page-url":urls["support"],"support-url":urls["telegram"]}
    assert slot_json.limited_profile("generic",row,"v2raytun/windows").headers["announce-url"]==urls["support"]
    row["profile_support_enabled"]=False
    assert not meter.publication(row,"v2raytun")
    assert meter.publication(row,"incy")=={"support-url":urls["telegram"]}
    for bad in [{"incy":["off"]},{"other":["web"]},{"happ":["web","other"]}]:
        with pytest.raises(ValueError):
            meter.layout(bad)


@qa
@pytest.mark.asyncio
async def test_layout_save_and_read(pool):
    async with pool.acquire() as c:
        tx=c.transaction()
        await tx.start()
        try:
            old=await settings.overview(c)
            assert all(not old["profile"]["profile_"+k+"_enabled"] for k in meter.LINK_LABELS)
            data={key:old[key] for key in settings.Settings.model_fields if key in old}
            data["sources"]=[]
            data["geo_mode"]="server"
            p=settings.Settings.model_validate(data)
            p.profile.profile_links["happ"]=["telegram","off"]
            p.profile.profile_telegram_enabled=True
            p.profile.profile_telegram_url="https://t.me/qa_bot"
            await settings.validate(p)
            await settings.save(c,p,"qa")
            new=await settings.overview(c)
            assert new["profile"]==p.profile.model_dump()
            assert meter.publication(new["profile"],"happ")=={"profile-web-page-url":"https://t.me/qa_bot"}
            p.profile.profile_telegram_url="https://t.me/qa%0aevil"
            with pytest.raises(ValueError):
                await settings.validate(p)
        finally:
            await tx.rollback()


@qa
@pytest.mark.asyncio
async def test_telegram_update_search_and_old_card(pool,monkeypatch):
    tg=tid()
    profile=NS(id=tg,username="New_User"+str(tg),first_name="Артур",last_name="Синицын")
    src=await imperial.register(pool,tg,"",user=profile)
    async with pool.acquire() as c:
        for query in ("@"+profile.username,profile.username.lower(),"Арту","Синицын",str(tg),"Артур Сини"):
            page=await users_store.get_users(c,search=query)
            item=next(it for it in page["users"] if it["user_id"]==src)
            assert item["full_name"]=="Артур Синицын" and item["tg_id"]==tg
        assert not (await users_store.get_users(c,search="%' OR true --"))["total"]
    init=launch(tg,"test",first_name="Мира",last_name="Иванова")
    await auth.launch(pool,init,"test")
    person=await pool.fetchrow("SELECT username,first_name,last_name,full_name FROM users WHERE user_id=$1",src)
    assert tuple(person)==(None,"Мира","Иванова","Мира Иванова")
    await imperial.register(pool,tg,"",user=profile)
    uid=10**11+tid()%10**10
    email=uuid4().hex+"@example.test"
    await pool.execute("INSERT INTO users(user_id,google_id,google_email) VALUES($1,$2,$3)",uid,uuid4().hex,email)
    await pool.execute("""INSERT INTO transactions(user_id,type,title,amount,amount_num)
                          VALUES($1,'income','Before','1',1)""",src)
    token=await auth.issue(pool,uid)
    monkeypatch.setattr(config,"BOT_USERNAME","test_bot")
    sent=AsyncMock()
    monkeypatch.setattr(mail,"send_verification_code",sent)
    first=await auth.merge(pool,uid,token,"begin",dict(email="different@example.test"))
    sent.assert_not_awaited()
    rid=UUID(first["id"])
    assert first["channel"]=="telegram"
    async with pool.acquire() as c:
        otp=await account_merge.bot_challenge(c,first["url"].partition("link_")[2],tg)
    assert otp
    with pytest.raises(Invalid):
        await auth.merge(pool,uid,token,"preview",dict(id=rid))
    report=await auth.merge(pool,uid,token,"telegram",dict(id=rid,code=otp))
    await auth.merge(pool,uid,token,"confirm",dict(id=rid,revision=report["revision"]))
    assert not await auth.session(pool,token)
    async with pool.acquire() as c:
        for query in (email,"@"+profile.username,"Артур Синицын",str(tg),str(uid)):
            result=await users_store.get_users(c,search=query)
            assert any(row["user_id"]==uid for row in result["users"])
    request=NS(app=NS(state=NS(db=pool)))
    for module in (users,dashboard):
        monkeypatch.setattr(module,"_is_authed",lambda r:True)
    monkeypatch.setattr(dashboard,"browser_zone",AsyncMock(return_value=(UTC,{"effective_tz":"UTC"})))
    card=await users.api_user_detail(request,src)
    assert card["user"]["user_id"]==uid and card["user"]["first_name"]=="Артур"
    assert card["merges"][0]["source"]==src
    today=datetime.now(UTC).date()
    result=await dashboard.api_events(request,since=(today-timedelta(days=1)).isoformat(),
        until=today.isoformat(),user=str(src))
    events={e["event"]:e for e in result["items"]}
    assert events["account_merge"]["title"]==f"{email} ← @{profile.username} (TG {tg})"
    assert card["user"]["primary_identity"]=="email"
    assert events["account_merge"]["display_name"]==events["registration"]["display_name"]==email
    assert events["source_registration"]["display_name"]==events["topup"]["display_name"]=="@"+profile.username
    assert events["topup"]["user_id"]==uid
    await pool.execute("UPDATE users SET username='changed',event_name='rewrite' WHERE user_id=$1",uid)
    assert await pool.fetchval("SELECT event_name FROM users WHERE user_id=$1",uid)==email
    assert events["source_registration"]["user_id"]==uid
    assert events["source_registration"]["ts"]<=events["registration"]["ts"]
    assert events["account_merge"]["user_id"]==uid and result["registration_total"]==1


@qa
@pytest.mark.asyncio
async def test_signed_telegram_initiator_only_proves_email(pool):
    tg=tid()
    src=await imperial.register(pool,tg,"",user=NS(id=tg,first_name="Мария"))
    await pool.execute("UPDATE users SET terms_accepted_at=now(),terms_source='bot' WHERE user_id=$1",src)
    token=await auth.launch(pool,launch(tg,"test"),"test")
    uid=10**11+tid()%10**10
    email=uuid4().hex+"@example.test"
    await pool.execute("INSERT INTO users(user_id,email,email_verified_at) VALUES($1,$2,now())",uid,email)
    preview=Preview()
    req=await auth.merge(pool,src,token,"begin",dict(email=email),mini=True,preview=preview)
    rid=UUID(req["id"])
    assert req["channel"]=="email" and "url" not in req
    report=await auth.merge(pool,src,token,"email",dict(id=rid,code=req["mock"]),mini=True)
    done=await auth.merge(pool,src,token,"confirm",dict(id=rid,revision=report["revision"]),mini=True)
    assert await auth.session(pool,done["session"],True)==uid
    assert await pool.fetchval("SELECT primary_identity FROM users WHERE user_id=$1",uid)=="telegram"
    assert await pool.fetchval("SELECT event_name FROM account_merges WHERE kept_id=$1",uid)=="Мария"
    await pool.execute("""INSERT INTO transactions(user_id,type,title,amount,amount_num)
                          VALUES($1,'income','After','1',1)""",uid)
    await pool.execute("UPDATE users SET username='updated' WHERE user_id=$1",uid)
    assert await pool.fetchval("SELECT event_name FROM transactions WHERE user_id=$1",uid)=="Мария"
    assert await pool.fetchval("SELECT event_name FROM users WHERE user_id=$1",uid)==email
    assert (await account_merge.history(pool,uid))[0]["description"]==f"Мария (TG {tg}) ← {email}"


@pytest.mark.asyncio
async def test_profile_refresh_uses_only_read_api_and_isolates_failures():
    pool=AsyncMock()
    pool.fetch.return_value=[{"tg_id":k} for k in (21,22,23)]
    bot=AsyncMock()
    async def chat(chat_id,request_timeout):
        if chat_id==21:
            raise TimeoutError
        return NS(id=chat_id,type="private" if chat_id==22 else "group",first_name="Имя",last_name="Тест")
    bot.get_chat.side_effect=chat
    await imperial.fill_missing_profiles(pool,bot)
    bot.send_message.assert_not_called()
    pool.fetchval.assert_awaited_once()
    sql,tid,username,first,last,full=pool.fetchval.await_args.args
    assert (tid,username,first,last,full)==(22,None,"Имя","Тест","Имя Тест")
    assert "AND first_name IS NULL" in sql and "AND NOT is_deleted" in sql
