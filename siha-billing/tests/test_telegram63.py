"""Private, network-free Telegram/Google flows. No live credentials or deliveries."""
import asyncio
import hashlib
import hmac
import json
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID,uuid4

import httpx
import jwt
import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage
from cryptography.hazmat.primitives.asymmetric import rsa
from api.client_app import create_app
from bot import imperial,stars
from core import config,sub_guard
from stores import (account_merge, customer_auth as auth, checkout, customer, project_settings as ps,
                    subscriptions, google_oidc as google, telegram_identity as tg)
from stores.pricing import Invalid
from tests.client_preview import Preview
from tests.test_client62 import pool as account_pool,qa,setup
from workers import telegram_notices as jobs


@pytest.fixture
async def pool(account_pool):
    assert await account_pool.fetchval("SELECT current_database()")=="imperia_terms_test"
    # The shared QA schema can contain campaigns from an earlier profile run.
    # Limit cleanup to bot fixtures in this disposable database.
    async with account_pool.acquire() as c,c.transaction():
        await c.execute("DELETE FROM raffle_winner_state WHERE notice_id IS NOT NULL")
        await c.execute("DELETE FROM telegram_notices")
        await c.execute("DELETE FROM telegram_campaigns")
        await c.execute("DELETE FROM telegram_chats")
        await c.execute("UPDATE telegram_preferences SET reminders=true,days='{3,1,0}',draws=false WHERE id=1")
    return account_pool


def launch(tid,secret,age=0,**profile):
    data={"user":json.dumps({"id":tid,**profile}),"auth_date":int(time.time())-age,"query_id":uuid4().hex}
    text="\n".join(f"{k}={data[k]}" for k in sorted(data))
    key=hmac.digest(b"WebAppData",secret.encode(),"sha256")
    return urlencode(dict(data,hash=hmac.digest(key,text.encode(),"sha256").hex()))


def test_init_data_strict():
    secret=uuid4().hex
    good=launch(41,secret)
    assert tg.validate(good,secret)[0]==41
    for value in (good+"x",good+"&user=x",launch(41,secret,410),launch(41,secret,-70),
                  launch(-41,secret),launch(True,secret),launch(42,"other"),""):
        with pytest.raises(Invalid):
            tg.validate(value,secret)


def tid():
    return uuid4().int%10**11+10**10


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url=Preview.base,
                             headers={"Origin":Preview.base,"X-Imperia":"1"})


@qa
@pytest.mark.asyncio
async def test_mini_session_other_browsers_revoked_without_logout(pool):
    preview=Preview()
    app=create_app(preview)
    app.state.db=pool
    app.state.catalog=(None,None)
    app.state.catalog_lock=asyncio.Lock()
    async with client(app) as mini, client(app) as one, client(app) as two:
        async def post(who,op,**kw):
            return await who.post("/api/"+op,json=kw)
        telegram=tid()
        init=launch(telegram,preview.mini_key)
        token=(await post(mini,"mini",init=init)).json()["session"]
        assert (await post(mini,"mini",init=init)).status_code==409
        assert not await auth.session(pool,token)
        mini.headers["Authorization"]="Bearer "+token
        assert not await auth.session(pool,token,True)
        assert not (await mini.get("/api/site")).json()["signed"]
        for op in ("me","purchase","quote","trial"):
            assert (await post(mini,op)).status_code==401
        await pool.execute("UPDATE users SET terms_accepted_at=now(),terms_source='bot' WHERE tg_id=$1",telegram)
        assert (await mini.get("/api/site")).json()["signed"]
        uid=await auth.session(pool,token,True)
        assert uid and uid==await imperial.register(pool,telegram,"")
        assert (await post(mini,"logout")).status_code==403
        assert (await post(mini,"me")).json()["owner"]["telegram"]
        email=uuid4().hex+"@example.test"
        request=(await post(mini,"attach",email=email)).json()
        reply=(await post(mini,"attach-verify",id=request["id"],code=request["mock"])).json()
        assert reply=={"ok":True}
        assert not mini.cookies.get("imperia_session")
        assert await auth.session(pool,token,True)==uid
        for browser in (one,two):
            from tests.test_client62 import elapse_mail_limits
            await elapse_mail_limits(pool)
            await browser.get("/login")
            r=(await post(browser,"signin",channel="email",email=email)).json()
            assert (await post(browser,"verify",id=r["id"],code=r["mock"])).status_code==200
            assert await auth.session(pool,browser.cookies["imperia_session"])==uid
        assert (await post(mini,"session-count")).json()["others"]==2
        old_generation=await pool.fetchval("SELECT auth_generation FROM users WHERE user_id=$1",uid)
        assert (await post(one,"logout-others")).json()["revoked"]==1
        assert await pool.fetchval("SELECT auth_generation FROM users WHERE user_id=$1",uid)==old_generation+1
        assert (await post(two,"me")).status_code==401
        assert (await post(one,"me")).status_code==200
        assert (await post(mini,"me")).status_code==200
        mini.cookies.set("imperia_session",one.cookies["imperia_session"])
        assert (await post(mini,"logout-others")).json()["revoked"]==1
        assert (await post(one,"me")).status_code==401
        assert (await post(mini,"session-count")).json()["others"]==0
        assert (await post(mini,"me")).status_code==200
        assert not await pool.fetchval("SELECT 1 FROM customer_sessions WHERE user_id=$1 AND NOT mini",uid)
        assert (await mini.get("/api/site")).json()["signed"]
        mini.headers["Authorization"]="Bearer "+one.cookies["imperia_session"]
        assert (await post(mini,"me")).status_code==401


@qa
@pytest.mark.asyncio
async def test_shared_access_and_single_media_message(pool,monkeypatch):
    uid,plan,sid,did=await setup(pool)
    telegram=tid()
    await pool.execute("UPDATE users SET tg_id=$1,terms_accepted_at=now(),terms_source='bot' WHERE user_id=$2",telegram,uid)
    assert [uid,uid]==await asyncio.gather(*(imperial.register(pool,telegram,"") for _ in range(2)))
    mini=await auth.launch(pool,launch(telegram,"test"),"test")
    async with pool.acquire() as c:
        web=await auth.issue(c,uid)
    for token,mode in ((mini,True),(web,False)):
        view=await customer.cabinet(pool,await auth.session(pool,token,mode))
        assert view["access"][0]["id"]==sid
    monkeypatch.setattr(ps,"values",lambda *a,**k:dict(cabinet_url="https://cabinet.invalid",
        support_url="https://support.invalid",brand_name="Imperia"))
    bot=AsyncMock()
    sent=NS(message_id=99,animation=NS(file_id="stored"))
    bot.send_animation.return_value=sent
    bot.edit_message_media.return_value=sent
    await pool.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
    home=await imperial.start_screen(pool,bot,None,uid,telegram,"")
    assert "0 из 3" in home.caption
    assert f"Telegram ID: {telegram}" in home.caption and "Осталось" in home.caption
    labels=[b.text for row in home.rows for b in row]
    assert labels[:3]==["Открыть кабинет","Подключить VPN","Купить / Продлить"]
    assert home.rows[0][0].web_app.url=="https://cabinet.invalid/cabinet"
    await imperial.render(pool,bot,telegram,home)
    await imperial.render(pool,bot,telegram,await imperial.menu(pool,bot,None,uid,telegram,"offers"))
    bot.send_animation.assert_awaited_once()
    bot.edit_message_caption.assert_awaited_once()
    guard=sub_guard.Guard(pool,None)
    guard.redis_retry=time.monotonic()+3600
    await guard.sync()
    qr=await imperial.connect(pool,guard,uid,sid)
    assert qr.photo.startswith(b"\x89PNG") and "<code>" in qr.caption and "/sub/" in qr.caption
    assert qr.parse_mode=="HTML" and "</code>" in qr.caption
    assert all("/app/" in b.url and b.text.startswith("Добавить в ") for row in qr.rows for b in row if b.url)
    await imperial.render(pool,bot,telegram,qr)
    assert bot.edit_message_media.await_args.kwargs["media"].type=="photo"
    draw=await pool.fetchval("""INSERT INTO raffle_draws(name,mode,started_at,sort_by,numbers_visible,bot_file_id)
        VALUES('Test','instant',now(),'phone',true,'telegram-video') RETURNING id""")
    try:
        await pool.execute("UPDATE billing_settings SET raffle_enabled=true")
        current=await imperial.home(pool,uid)
        assert current.rows[0][0].web_app and "🎉 ИДЁТ РОЗЫГРЫШ" in current.caption
        assert f"Тираж №{draw} · ваших билетов: 0" in current.caption
        assert any(b.text=="🎉 РОЗЫГРЫШ" for row in current.rows for b in row)
        await imperial.render(pool,bot,telegram,home)
        assert bot.edit_message_media.await_args.kwargs["media"].media=="telegram-video"
    finally:
        await pool.execute("UPDATE raffle_draws SET stopped_at=now() WHERE id=$1",draw)
    await imperial.render(pool,bot,telegram,home)
    assert bot.edit_message_media.await_args.kwargs["media"].media=="stored"
    assert bot.send_animation.await_count==1


@pytest.mark.asyncio
async def test_google_signed_id_token(monkeypatch):
    key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    monkeypatch.setattr(google,"CLIENT","qa-client")
    monkeypatch.setattr(google,"SECRET","mock")
    monkeypatch.setattr(config,"CABINET_BASE_URL","https://cabinet.invalid")
    now=int(time.time())
    claims=dict(iss="https://accounts.google.com",sub="123",nonce="bound",email_verified=True,
                aud="qa-client",email="qa@example.test",exp=now+300,iat=now)
    real=httpx.AsyncClient
    for patch_data in ({},{"nonce":"other"},{"aud":"other"},{"iss":"https://id.invalid"},
                       {"exp":now-1},{"email_verified":False},{"azp":"wrong"}):
        token=jwt.encode({**claims,**patch_data},key,algorithm="RS256",headers={"kid":"qa"})
        def fake(r):
            assert str(r.url)==google.TOKEN and b"code_verifier=abc" in r.content
            return httpx.Response(200,json=dict(id_token=token))
        with patch.object(httpx,"AsyncClient",lambda **kw:real(transport=httpx.MockTransport(fake),**kw)),\
             patch.object(google,"key_for",AsyncMock(return_value=key.public_key())):
            if patch_data:
                with pytest.raises(Invalid):
                    await google.exchange(dict(verifier="abc",nonce="bound"),"code")
            else:
                assert (await google.exchange(dict(verifier="abc",nonce="bound"),"code"))[0]=="123"


@qa
@pytest.mark.asyncio
async def test_google_pkce_and_explicit_merge(pool,monkeypatch):
    monkeypatch.setattr(config,"CABINET_BASE_URL","https://cabinet.invalid")
    monkeypatch.setattr(config,"BOT_USERNAME","test_bot")
    monkeypatch.setattr(google,"CLIENT","client")
    monkeypatch.setattr(google,"SECRET","secret")
    sub,email=uuid4().hex,uuid4().hex+"@example.test"
    monkeypatch.setattr(google,"exchange",AsyncMock(return_value=(sub,email)))
    async def sign(owner=None,token=None):
        binding=account_merge.proof("client",token) if owner else auth.browser_hash("browser")
        req=await google.begin(pool,binding,owner,bool(owner))
        url=await google.authorize(pool,req["url"].partition("#")[2],"browser")
        qs=parse_qs(urlsplit(url["url"]).query)
        assert qs["code_challenge_method"]==["S256"] and qs["nonce"]
        state=qs["state"][0]
        with pytest.raises(Invalid):
            await google.callback(pool,state,"code","different",binding)
        from stores.legal import ConsentRequired
        try:
            r=await google.callback(pool,state,"code","browser",binding)
        except ConsentRequired as exc:
            assert not owner and not await pool.fetchval("SELECT 1 FROM users WHERE google_id=$1",sub)
            proof=exc.pending
            with pytest.raises(ConsentRequired):
                await google.finish(pool,UUID(proof["id"]),binding,proof["code"])
            r=await google.finish(pool,UUID(proof["id"]),binding,proof["code"],accepted=True)
            assert (await google.finish(pool,UUID(proof["id"]),binding,proof["code"],accepted=True))["invalid"]
        with pytest.raises(Invalid):
            await google.callback(pool,state,"code","browser",binding)
        return await google.finish(pool,UUID(req["id"]),binding,r["code"]) if owner else r
    old=(await sign())["session"]
    kept=await auth.session(pool,old)
    assert await pool.fetchval("SELECT terms_source FROM users WHERE user_id=$1",kept)=="web"
    assert await auth.session(pool,(await sign())["session"])==kept
    tg_id=tid()
    owner=await imperial.register(pool,tg_id,"")
    await pool.execute("UPDATE users SET terms_accepted_at=now(),terms_source='bot' WHERE user_id=$1",owner)
    token=await auth.launch(pool,launch(tg_id,"test"),"test")
    result=await sign(owner,token)
    assert result["merge"]==email
    mock=Preview()
    start=await auth.merge(pool,owner,token,"begin",dict(email=email),preview=mock,mini=True)
    assert start["channel"]=="email" and "url" not in start
    rid=UUID(start["id"])
    with pytest.raises(Invalid):
        await auth.merge(pool,owner,token,"preview",dict(id=rid),mini=True)
    assert await auth.merge(pool,owner,token,"email",dict(id=rid,code="bad"),mini=True) is None
    review=await auth.merge(pool,owner,token,"email",dict(id=rid,code=start["mock"]),mini=True)
    done=await auth.merge(pool,owner,token,"confirm",dict(id=rid,revision=review["revision"],
                          google_request=result["google_request"]),mini=True)
    assert await auth.session(pool,done["session"],True)==kept
    assert not await auth.session(pool,token,True) and not await auth.session(pool,old)
    assert await pool.fetchval("SELECT google_id FROM users WHERE tg_id=$1",tg_id)==sub
    tg_id=tid()
    other=await imperial.register(pool,tg_id,"")
    await pool.execute("UPDATE users SET terms_accepted_at=now(),terms_source='bot' WHERE user_id=$1",other)
    tok=await auth.launch(pool,launch(tg_id,"test"),"test")
    monkeypatch.setattr(google,"exchange",AsyncMock(return_value=("new-"+sub,"second-"+email)))
    assert (await sign(other,tok))["attached"]
    assert await auth.session(pool,(await sign())["session"])==other

@qa
@pytest.mark.asyncio
async def test_bot_quote_checkout_stars_and_one_delivery(pool,monkeypatch):
    uid,plan,sid,_=await setup(pool)
    telegram=tid()
    await pool.execute("UPDATE users SET tg_id=$1 WHERE user_id=$2",telegram,uid)
    await imperial.register(pool,telegram,"")
    partner=tid()
    inviter=await imperial.register(pool,partner,"")
    await pool.execute("UPDATE users SET invited_by=$1 WHERE user_id=$2",inviter,uid)
    await pool.execute("UPDATE billing_settings SET referral_enabled=true,referral_percent=10 WHERE id=1")
    bot=AsyncMock()
    bot.create_invoice_link.return_value="https://t.me/$test"
    method=dict(id="stars",title="Telegram Stars",provider="stars",code="xtr",enabled=True,site=False,bot=True,rub_per_star="2")
    ps.validate_payments({"methods":[method]})
    assert ps.validate_payments({"methods":[dict(method,site=True)]})["methods"][0]["site"]
    monkeypatch.setattr(checkout,"providers_enabled",lambda:True)
    monkeypatch.setattr(checkout,"available_methods",AsyncMock(return_value=[method]))
    screen=await imperial.menu(pool,bot,None,uid,telegram,f"grant:{plan}:3")
    assert "175 ⭐" in screen.rows[0][0].text
    choice=screen.rows[0][0].callback_data
    await imperial.menu(pool,bot,None,uid,telegram,choice)
    await imperial.menu(pool,bot,None,uid,telegram,choice)
    bot.create_invoice_link.assert_awaited_once()
    order=bot.create_invoice_link.await_args.kwargs["payload"]
    q=NS(invoice_payload=order,from_user=NS(id=telegram),total_amount=176,currency="XTR",id=uuid4().hex)
    assert not await stars.approve(pool,q)
    q.total_amount=175
    assert await stars.approve(pool,q)
    q.telegram_payment_charge_id=uuid4().hex
    for _ in range(2):
        assert await stars.paid(pool,telegram,q)=="confirmed"
    assert len((await customer.cabinet(pool,uid))["access"])==2
    monkeypatch.setattr(ps,"values",lambda:dict(cabinet_url="https://cabinet.invalid"))
    send=AsyncMock()
    await asyncio.gather(jobs.deliver(pool,send),jobs.deliver(pool,send))
    sent,=[r for r in send.await_args_list if r.args[0]==telegram]
    assert "175 ⭐ · Telegram Stars" in sent.args[1] and "<code>https://cabinet.invalid/sub/" in sent.args[1]
    assert sent.kwargs["parse_mode"]=="HTML"
    assert [r[0].text for r in sent.kwargs["reply_markup"].inline_keyboard]==["Подключить VPN","Главное меню"]
    assert await pool.fetchval("SELECT count(*) FROM telegram_notices WHERE tg_id=$1 AND state='sent'",telegram)==1
    assert await pool.fetchval("SELECT count(*) FROM telegram_notices WHERE tg_id=$1 AND kind='bonus'",partner)==1
    assert await pool.fetchval("SELECT count(*) FROM telegram_notices WHERE tg_id=$1 AND kind='paid'",telegram)==1


@qa
@pytest.mark.asyncio
async def test_reminders_forbidden_retry_and_uncertain(pool):
    people=[]
    for i in range(4):
        uid,plan,sid,_=await setup(pool)
        t=tid()
        people.append(t)
        await pool.execute("UPDATE users SET tg_id=$1 WHERE user_id=$2",t,uid)
        await imperial.register(pool,t,"")
        await pool.execute("UPDATE subscriptions SET paid_until=now()+interval '23 hours 55 minutes' WHERE id=$1",sid)
    await jobs.prepare(pool)
    await jobs.prepare(pool)
    assert await pool.fetchval("SELECT count(*) FROM telegram_notices WHERE tg_id=ANY($1::bigint[])",people)==4

    async def send(user,message):
        method=SendMessage(chat_id=user,text=message)
        if user==people[0]:
            raise TelegramForbiddenError(method=method,message="blocked")
        if user==people[1]:
            raise TelegramRetryAfter(method=method,message="rate",retry_after=5)
        if user==people[2]:
            raise TimeoutError

    await jobs.deliver(pool,send)
    rows=await pool.fetch("SELECT tg_id,state FROM telegram_notices WHERE tg_id=ANY($1::bigint[])",people)
    assert {r["tg_id"]:r["state"] for r in rows}==dict(zip(people,["blocked","pending","uncertain","sent"]))
    assert await pool.fetchval("SELECT blocked FROM telegram_chats WHERE tg_id=$1",people[0])


@qa
@pytest.mark.asyncio
async def test_real_private_start_and_draw_events(pool,monkeypatch):
    from aiogram import Bot
    from aiogram.types import Update
    from bot import imperial
    from unittest.mock import MagicMock
    monkeypatch.setattr(ps,"values",lambda *a,**k:dict(cabinet_url="https://cabinet.invalid",
        support_url="https://support.invalid",brand_name="Imperia"))
    telegram=tid()
    fake=MagicMock()
    fake.send_message=AsyncMock(return_value=NS(message_id=14))
    fake.delete_message=AsyncMock()
    fake.send_animation=AsyncMock(side_effect=[NS(message_id=m,animation=NS(file_id="branded")) for m in (15,18,21)])
    fake.edit_message_caption=AsyncMock()
    await imperial.register(pool,telegram,"")
    await pool.execute("UPDATE users SET terms_accepted_at=now(),terms_source='bot' WHERE tg_id=$1",telegram)
    dp=imperial.dispatcher(pool,fake,None)
    bot=Bot("123456:"+uuid4().hex)
    try:
        for i in [1,2,3]:
            event=Update.model_validate({"update_id":i,"message":{"message_id":i,"date":int(time.time()),
                "chat":{"type":"private","id":telegram},"from":{"id":telegram,"is_bot":False,"first_name":"Demo"},
                "text":"/start" if i<3 else "Главное меню"}})
            await dp.feed_update(bot,event)
        assert await pool.fetchval("SELECT count(*) FROM users WHERE tg_id=$1",telegram)==1
        assert fake.send_animation.await_count==3
        fake.edit_message_caption.assert_not_awaited()
        fake.send_message.assert_awaited_once()
        keyboard=fake.send_message.await_args.kwargs["reply_markup"]
        assert keyboard.resize_keyboard and keyboard.is_persistent and not keyboard.one_time_keyboard
        assert keyboard.keyboard[0][0].text=="Главное меню"
        assert [x.kwargs["message_id"] for x in fake.delete_message.await_args_list]==[15,18]
        assert fake.send_message.await_args.kwargs["text"]=="Добро пожаловать в Imperia, Demo"
        assert await pool.fetchval("SELECT menu_message_id=14 AND message_id=21 FROM telegram_chats WHERE tg_id=$1",telegram)
    finally:
        await bot.session.close()
    await pool.execute("UPDATE telegram_preferences SET draws=true WHERE id=1")
    try:
        did=await pool.fetchval("""INSERT INTO raffle_draws(name,mode,started_at,sort_by,numbers_visible)
             VALUES('Test','grouped',now(),'phone',false) RETURNING id""")
        await pool.execute("UPDATE raffle_draws SET stopped_at=now() WHERE id=$1",did)
        await pool.execute("UPDATE raffle_draws SET numbers_visible=true WHERE id=$1",did)
        for _ in range(4):
            await jobs.prepare(pool)
        assert await pool.fetchval("""SELECT count(*) FROM telegram_notices WHERE tg_id=$1
            AND kind='draw' AND split_part(event,':',2)=$2""",telegram,str(did))==3
    finally:
        await pool.execute("UPDATE telegram_preferences SET draws=false WHERE id=1")


def test_stars_not_sent_to_card_gateway_and_return_link(monkeypatch):
    from stores import payments
    with pytest.raises(payments.PaymentError):
        payments._prepare_invoice(user_id=1,amount=123,payload=str(uuid4()),description="test",
                                  user_name=None,method={"provider":"stars","code":"xtr"})
    monkeypatch.setattr(ps,"values",lambda *a,**k:dict(cabinet_url="https://cabinet.invalid",
        bot_url="https://t.me/test_my_vpnbot"))
    ref=str(uuid4())
    monkeypatch.setattr(config,"PLATEGA_MERCHANT_ID","test")
    monkeypatch.setattr(config,"PLATEGA_API_KEY","test")
    request=payments._prepare_invoice(user_id=1,amount=123,payload=ref,description="test",
        user_name=None,method={"provider":"platega","code":"2"},bot_return=True)
    assert request[1]["return"]==request[1]["failedUrl"]=="https://t.me/test_my_vpnbot?start=pay_"+ref


@pytest.mark.asyncio
async def test_bot_artwork_is_downloadable_only_in_preview():
    import struct
    from tests.client_preview import app as demo

    async with client(demo) as local, client(create_app()) as public:
        page = await local.get("/preview/bot")
        assert page.status_code == 200 and "Edit Description Picture" in page.text
        assert (await public.get("/preview/bot")).status_code == 404
        for name, mime in (("avatar.png", "image/png"), ("header.mp4", "video/mp4"),
                           ("description.gif", "image/gif"), ("welcome.gif", "image/gif")):
            url = "/preview/bot/" + name
            assert f'href="{url}" download="imperia-{name}"' in page.text
            assert f"__{name}__" not in page.text
            assert (await public.get(url)).status_code == 404
            asset = await local.get(url)
            assert asset.status_code == 200 and asset.headers["content-type"] == mime
            assert len(asset.content) == int(asset.headers["content-length"])
            if name=="header.mp4":
                assert hashlib.sha256(asset.content).hexdigest()=="3f4230319a09d5d5af46cbcb65e20efe9ff6a46d9441a2de56bced53ca074053"
            if mime == "image/gif":
                size = (960,540) if name=="welcome.gif" else (640,360)
                gif = asset.content
                assert gif[:6] == b"GIF89a" and struct.unpack_from("<HH", gif, 6) == size
                assert b"NETSCAPE2.0\x03\x01\x00\x00\x00" in gif  # loop forever
                assert gif.endswith(b";") and len(gif) < (4_000_000 if name=="welcome.gif" else 2_000_000)
        assert (await local.get("/preview/bot/client_preview.py")).status_code == 404
