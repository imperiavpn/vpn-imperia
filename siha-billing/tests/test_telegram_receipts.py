"""Private Telegram checkout UX, isolated PostgreSQL and a network-free transport."""
import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram import Bot
from aiogram.types import Update

from bot import imperial
from stores import checkout, customer, project_settings as project, raffle, slots
from tests.test_telegram63 import account_pool, pool, qa, setup, tid
from workers import telegram_notices as jobs


async def buyer(pool,monkeypatch):
    uid,plan,sid,_=await setup(pool)
    telegram=tid()
    await pool.execute("""UPDATE users SET tg_id=$1,terms_accepted_at=now(),terms_source='bot'
                          WHERE user_id=$2""",telegram,uid)
    await pool.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
    monkeypatch.setattr(project,"values",lambda *a,**kw:dict(brand_name="Imperia",
        support_url="",cabinet_url="https://cabinet.invalid"))
    monkeypatch.setattr(checkout,"providers_enabled",lambda:True)
    test=dict(id="demo",title="Тестовая оплата",code="test",provider="test")
    monkeypatch.setattr(checkout,"available_methods",AsyncMock(return_value=[test]))
    return telegram,uid,plan,sid


@qa
@pytest.mark.asyncio
async def test_offer_renewal_amount_and_draw_tickets(pool,monkeypatch):
    telegram,uid,plan,sid=await buyer(pool,monkeypatch)
    await imperial.register(pool,telegram,"")
    await pool.execute("UPDATE plans SET base_tickets=1 WHERE id=$1",plan)
    plans=await project.catalog(pool)
    monkeypatch.setattr(customer,"catalog",AsyncMock(return_value={"plans":[plans[plan]],"trial":None}))
    async def screen(action):
        return await imperial.menu(pool,None,None,uid,telegram,action)
    before=await pool.fetchrow("SELECT raffle_enabled,accumulate_tickets,ticket_step FROM billing_settings")
    try:
        await pool.execute("UPDATE billing_settings SET raffle_enabled=false,ticket_step=350,accumulate_tickets=false")
        page=await screen("offers")
        assert page.rows[0][0].text=="Подписка № 1 · 1 месяц · 350 ₽"
        assert page.rows[1][0].text=="Купить на 1 месяц · от 120 ₽"
        assert "розыгрыш" not in page.caption.lower()
        renew=f"renew:{sid}"
        assert "Билетов" not in (await screen(renew)).caption
        await pool.execute("UPDATE billing_settings SET raffle_enabled=true")
        async with pool.acquire() as c,c.transaction():
            await raffle.lifecycle(c,"qa","start",{"mode":"instant"})
        page=await screen("offers")
        assert page.caption.count("Розыгрыш: 1 билет за 1 месяц")==1
        assert "Дополнительно" not in page.caption
        assert "Билетов в розыгрыш: +1" in (await screen(renew)).caption
        await pool.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
        await pool.execute("UPDATE billing_settings SET accumulate_tickets=true")
        async with pool.acquire() as c,c.transaction():
            await raffle.lifecycle(c,"qa","start",{"mode":"instant"})
        await pool.execute("UPDATE subscriptions SET next_tier=1 WHERE id=$1",sid)
        page=await screen("offers")
        assert page.rows[0][0].text.endswith("1 месяц · 120 ₽")
        assert "Дополнительно 1 билет за каждые 350 ₽" in page.caption
        assert "Билетов в розыгрыш: +1" in (await screen(renew)).caption
        await pool.execute("INSERT INTO raffle_balances(user_id,amount) VALUES($1,230)",uid)
        bill=await screen(renew)
        assert "К оплате: 120 ₽" in bill.caption and "Билетов в розыгрыш: +2" in bill.caption
        assert await screen(bill.rows[0][0].callback_data) is None
        assert await pool.fetchval("""SELECT count(*) FROM raffle_tickets b JOIN orders o ON o.id=b.order_id
                                      WHERE o.request_id=$1 AND b.void_at IS NULL""",bill.payment_ref)==2
        await pool.execute("UPDATE billing_settings SET raffle_enabled=false")
        assert "билет" not in (await screen("offers")).caption.lower()
        assert "Билетов" not in (await screen(f"grant:{plan}:1")).caption
    finally:
        await pool.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
        await pool.execute("UPDATE billing_settings SET raffle_enabled=$1,accumulate_tickets=$2,ticket_step=$3",*before)


@qa
@pytest.mark.asyncio
async def test_receipt_is_not_a_menu_and_opens_only_paid_subscription(pool,monkeypatch):
    telegram,uid,plan,other=await buyer(pool,monkeypatch)
    await imperial.register(pool,telegram,"")
    bot=AsyncMock()
    def media(mid):
        return NS(message_id=mid,animation=NS(file_id="local"))
    bot.send_animation.side_effect=[media(11),media(16),media(18),media(19)]
    bot.send_message.return_value=NS(message_id=14)
    bot.send_photo.return_value=NS(message_id=17)
    bill=await imperial.menu(pool,bot,None,uid,telegram,f"grant:{plan}:1")
    await imperial.render(pool,bot,telegram,bill)
    assert await imperial.menu(pool,bot,None,uid,telegram,bill.rows[0][0].callback_data) is None
    await jobs.deliver(pool,bot.send_message,bot=bot)
    await jobs.deliver(pool,bot.send_message,bot=bot)
    bot.send_message.assert_awaited_once()
    bot.delete_message.assert_awaited_once()
    assert bot.delete_message.await_args.kwargs["message_id"]==11
    assert not await pool.fetchval("SELECT message_id FROM telegram_chats WHERE tg_id=$1",telegram)
    sent=bot.send_message.await_args
    text=sent.args[1]
    sub=await pool.fetchrow("""SELECT s.id,s.link_version,o.id AS oid FROM orders o
        JOIN order_fulfillments f ON o.id=f.order_id JOIN subscriptions s ON s.id=f.subscription_id
        WHERE o.request_id=$1""",bill.payment_ref)
    sid=sub["id"]
    assert sid!=other
    url="https://cabinet.invalid/sub/"+slots.link(sid,sub["link_version"])
    assert "✅ Подписка № 2 оформлена" in text and f"<code>{url}</code>" in text
    assert "Срок: 30 дн." in text and str(sub["oid"]) in text and "Билетов" not in text
    assert not await pool.fetchval("SELECT body LIKE '%/sub/%' FROM telegram_notices WHERE order_id=$1",sub["oid"])
    (connect,),(home,)=sent.kwargs["reply_markup"].inline_keyboard
    assert connect.text=="Подключить VPN" and home.text=="Главное меню"
    await imperial.render(pool,bot,telegram,imperial.Screen("Новое меню",[imperial.back()]))
    apps={key:{"encoder":key} for key in ("happ","incy","v2raytun")}
    original=project.current
    monkeypatch.setattr(project,"current",lambda key:{"apps":apps} if key=="apps" else original(key))
    connection=AsyncMock(return_value={"url":url,"imports":apps,"qr":"data:image/png;base64,QQ=="})
    monkeypatch.setattr(customer,"connection",connection)
    dispatcher=imperial.dispatcher(pool,bot,None)
    transport=Bot("123456:"+uuid4().hex)
    # Telegram may reject an old acknowledgement. Navigation still has to work.
    transport.session.make_request=AsyncMock(side_effect=[TimeoutError(),True,True])
    async def click(i,button):
        update=Update.model_validate({"update_id":i,"callback_query":{
            "id":str(i),"chat_instance":"test","data":button.callback_data,
            "from":{"id":telegram,"is_bot":False,"first_name":"Demo"},
            "message":{"message_id":14,"date":int(time.time()),"text":text,
                       "chat":{"type":"private","id":telegram}}}})
        await dispatcher.feed_update(transport,update)
    try:
        await click(21,connect)
        assert connection.await_args.args[2]==sid
        kb=bot.send_photo.await_args.kwargs["reply_markup"].inline_keyboard
        assert kb[0][0].copy_text.text==url and kb[-1][0].callback_data=="home"
        assert [x[0].text for x in kb[1:-1]]==["Добавить в Happ","Добавить в INCY","Добавить в v2RayTun"]
        await click(22,home)
        assert "Telegram ID:" in bot.send_animation.await_args.kwargs["caption"]
        await click(23,home)
        assert transport.session.make_request.await_count==3
        assert [x.kwargs["message_id"] for x in bot.delete_message.await_args_list]==[11,16,17,18]
        assert await pool.fetchval("SELECT message_id FROM telegram_chats WHERE tg_id=$1",telegram)==19
        for edit in (bot.edit_message_caption,bot.edit_message_media,bot.edit_message_text):
            edit.assert_not_awaited()
    finally:
        await transport.session.close()


@qa
@pytest.mark.asyncio
@pytest.mark.parametrize("provider,label",[("lava","LAVA"),("platega","Platega")])
async def test_webhook_receipt_without_start_and_late_delivery(pool,monkeypatch,provider,label):
    import json
    from stores import payments
    telegram,uid,plan,sid=await buyer(pool,monkeypatch)
    method=dict(id=provider,provider=provider,code="card",title=label)
    monkeypatch.setattr(checkout,"available_methods",AsyncMock(return_value=[method]))
    monkeypatch.setattr(payments,"verify_lava_signature",lambda *_:True)
    monkeypatch.setattr(payments,"verify_callback_headers",lambda *_:True)
    tx=uuid4().hex
    intent=checkout.Purchase(request_id=uuid4(),operation="renew",sid=sid,method=provider)
    async with pool.acquire() as c:
        quote=await customer.quote(c,uid,intent,channel="site")
    order=await checkout.create(pool,uid,intent,channel="site",expected=quote["stamp"],
        send=AsyncMock(return_value={"url":"https://pay.invalid","transactionId":tx}))
    oid=str(order["id"])
    payload=(dict(invoice_id=tx,orderId=oid,status="success",amount=350) if provider=="lava"
             else dict(transactionId=tx,payload=oid,status="CONFIRMED",amount=350))
    assert not await pool.fetchval("SELECT 1 FROM telegram_chats WHERE tg_id=$1",telegram)
    for _ in range(2):
        assert await checkout.callback(pool,provider,json.dumps(payload).encode(),{})==200
    assert await pool.fetchval("SELECT 1 FROM telegram_chats WHERE tg_id=$1",telegram)
    bot=AsyncMock()
    bot.send_message.return_value=NS(message_id=52)
    # A late callback must not remove a newer menu or a different checkout.
    await pool.execute("UPDATE telegram_chats SET message_id=50,payment_ref=$2 WHERE tg_id=$1",telegram,uuid4())
    await jobs.deliver(pool,bot.send_message,bot=bot)
    bot.send_message.assert_awaited_once()
    text=bot.send_message.await_args.args[1]
    assert f"350 ₽ · {label}" in text and "Подписка № 1 продлена" in text
    assert f"<code>https://cabinet.invalid/sub/s{sid}." in text
    bot.delete_message.assert_not_awaited()
    assert await pool.fetchval("SELECT message_id FROM telegram_chats WHERE tg_id=$1",telegram)==50
    # The gateway may confirm before the bot finishes sending a pending invoice.
    bot.send_animation.return_value=NS(message_id=53,animation=None)
    await imperial.render(pool,bot,telegram,imperial.order_screen(order))
    assert [x.kwargs["message_id"] for x in bot.delete_message.await_args_list]==[50,53]
    assert not await pool.fetchval("SELECT message_id FROM telegram_chats WHERE tg_id=$1",telegram)


def test_receipt_referral_split_and_stars(monkeypatch):
    monkeypatch.setattr(project,"values",lambda:dict(cabinet_url="https://cabinet.invalid"))
    monkeypatch.setattr(slots,"link",lambda *_:"fixture")
    row=dict(order_id=uuid4(),order_provider="referral",order_operation="renew",
             paid_sid=123,sub_number=4,stars=321,total=350,external=0,reserved=350,
             until="2027-01-02T03:04:00+00:00",tier=4,days=31,link_version=1,tickets=0)
    text,_=imperial.receipt(row)
    assert text.count("350 ₽ · Реферальный баланс")==1
    assert "Действует до 02.01.2027 03:04 UTC" in text and "Билетов" not in text
    for provider,name in (("stars","321 ⭐ · Telegram Stars"),("freekassa","330 ₽ · FreeKassa")):
        text,_=imperial.receipt(dict(row,order_provider=provider,external=330,reserved=20,tickets=2))
        assert name in text and "20 ₽ · Реферальный баланс" in text and "Билетов начислено: 2" in text


@qa
@pytest.mark.asyncio
async def test_checkout_resumed_after_consent_remains_disposable(pool,monkeypatch):
    telegram,uid,_,_=await buyer(pool,monkeypatch)
    await pool.execute("UPDATE users SET terms_accepted_at=NULL,terms_source=NULL WHERE user_id=$1",uid)
    order_id=uuid4()
    monkeypatch.setattr(imperial,"terms_text",lambda:"Условия")
    monkeypatch.setattr(checkout,"read",AsyncMock(return_value=dict(
        id=order_id,status="pending",payment_url="https://pay.invalid")))
    fake=AsyncMock()
    fake.send_message.side_effect=[NS(message_id=7),NS(message_id=8)]
    fake.send_animation.return_value=NS(message_id=9,animation=NS(file_id="stored"))
    fake.edit_message_caption.return_value=fake.send_animation.return_value
    dp=imperial.dispatcher(pool,fake,None)
    bot=Bot("123456:"+uuid4().hex)
    bot.session.make_request=AsyncMock(return_value=True)
    user=dict(id=telegram,is_bot=False,first_name="Demo")
    msg={"chat":dict(type="private",id=telegram),"date":int(time.time()),"from":user}
    try:
        start=dict(msg,message_id=6,text=f"/start pay_{order_id}")
        await dp.feed_update(bot,Update.model_validate(dict(update_id=6,message=start)))
        cb={"id":"7","data":"terms:yes","from":user,"chat_instance":"demo","message":dict(msg,message_id=7)}
        await dp.feed_update(bot,Update.model_validate(dict(update_id=7,callback_query=cb)))
        assert await pool.fetchval("""SELECT message_id=9 AND menu_message_id=8 AND payment_ref=$2
                                     FROM telegram_chats WHERE tg_id=$1""",telegram,order_id)
        fake.edit_message_caption.assert_awaited_once()
        assert fake.edit_message_caption.await_args.kwargs["message_id"]==9
        fake.delete_message.assert_not_awaited()
    finally:
        await bot.session.close()


@qa
@pytest.mark.asyncio
async def test_bot_draw_pages_visibility_and_winner_publication(pool,monkeypatch):
    from stores.pricing import Invalid
    telegram,uid,plan,_=await buyer(pool,monkeypatch)
    await imperial.register(pool,telegram,"")
    async def screen(key):
        return await imperial.menu(pool,None,None,uid,telegram,key)
    async def event(op,**data):
        async with pool.acquire() as c,c.transaction():
            return await raffle.lifecycle(c,"qa",op,data)
    previous=await pool.fetchrow("SELECT raffle_enabled,accumulate_tickets FROM billing_settings")
    ids=[]
    try:
        await pool.execute("UPDATE billing_settings SET raffle_enabled=true,accumulate_tickets=false")
        await pool.execute("UPDATE plans SET base_tickets=42 WHERE id=$1",plan)
        for i in range(7):
            did=(await event("start",mode="grouped" if i==6 else "instant"))["draw_id"]
            ids.insert(0,did)
            if not i:
                empty=await screen("draw")
                assert f"Тираж №{did} · Идёт · 0 бил." in empty.rows[0][0].text
            quote=await screen(f"grant:{plan}:1")
            await screen(quote.rows[0][0].callback_data)
            if i<6:
                instant=await screen(f"tickets:{did}:0")
                assert "Ваши номера билетов" in instant.caption and "1, 2, 3" in instant.caption
                await event("stop",draw_id=did)
        home=await imperial.home(pool,uid,telegram)
        assert home.rows[0][0].web_app.url=="https://cabinet.invalid/cabinet"
        assert f"Тираж №{did} · ваших билетов: 42" in home.caption
        assert home.rows[3][0].text=="🎉 РОЗЫГРЫШ"
        page=await screen("draw")
        assert [int(r[0].callback_data.split(":")[1]) for r in page.rows[:5]]==ids[:5]
        assert [b.text for b in page.rows[5]]==["1 / 2","Вперёд ›"]
        second=await screen(page.rows[5][-1].callback_data)
        assert [int(r[0].callback_data.split(":")[1]) for r in second.rows[:2]]==ids[5:]
        assert second.rows[2][0].text=="‹ Назад"
        assert (await screen(second.rows[0][0].callback_data)).rows[-2][0].callback_data=="draw:1"
        key=page.rows[0][0].callback_data
        assert "Номера билетов будут присвоены после остановки тиража." in (await screen(key)).caption
        await event("stop",draw_id=did)
        hidden=await screen(key)
        assert "Остановлен" in hidden.caption and "Номера билетов пока не опубликованы." in hidden.caption
        assert "1, 2" not in hidden.caption
        with pytest.raises(Invalid):
            await raffle.participant_draw(pool,uid+1,did,0,0)
        ref=dict(draw_id=did,expected=[],published=False)
        for wrong in (["1","01"],["0"],["9999"],["<b>"]):
            with pytest.raises(Invalid):
                await event("save_winners",numbers=wrong,**ref)
        values=["42","2","17"]
        await event("save_winners",numbers=values,**ref)
        ref["expected"]=values
        with pytest.raises(Invalid):
            await event("publish_winners",confirmed=True,**ref)
        await event("visible",draw_id=did,visible=True)
        visible=await screen(key)
        assert "Завершён" in visible.caption and "Выпавшие" not in visible.caption
        assert visible.rows[0][0].text=="1 / 3"
        await event("publish_winners",confirmed=True,**ref)
        winner=await screen(key)
        assert "Выпавшие номера" in winner.caption and "1) №42 🎉 ваш билет" in winner.caption
        assert "Вы выиграли!" in winner.caption and len(winner.caption)<980
        last=await screen(f"tickets:{did}:0:2:0")
        assert "37, 38, 39, 40, 41, 42" in last.caption
        assert last.rows[-2][0].text=="‹ К тиражам" and last.rows[-1][0].text=="‹ Главное меню"
        with pytest.raises(Invalid):
            await event("hide_winners",confirmed=True,**ref)
        await event("hide_winners",confirmed=True,**dict(ref,published=True))
        assert "Выпавшие" not in (await screen(key)).caption
        history=await imperial.home(pool,uid,telegram)
        assert "ИДЁТ" not in history.caption and history.rows[-1][0].text=="Розыгрыш"
    finally:
        await pool.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
        await pool.execute("UPDATE billing_settings SET raffle_enabled=$1,accumulate_tickets=$2",*previous)


@qa
@pytest.mark.asyncio
async def test_archive_without_reserve_preserves_orders_receipts_and_other_subscriptions(pool,monkeypatch):
    from stores import lifeline,subscriptions
    telegram,uid,plan,other=await buyer(pool,monkeypatch)
    await imperial.register(pool,telegram,"")
    async def buy():
        q=await imperial.menu(pool,None,None,uid,telegram,f"grant:{plan}:1")
        await imperial.menu(pool,None,None,uid,telegram,q.rows[0][0].callback_data)
        return await pool.fetchval("""SELECT f.subscription_id FROM order_fulfillments f
            JOIN orders o ON o.id=f.order_id WHERE o.request_id=$1""",q.payment_ref)
    sid=await buy()
    later=await buy()
    async def history():
        return await pool.fetch("""SELECT to_jsonb(o),to_jsonb(p),to_jsonb(f),to_jsonb(n),
            (SELECT jsonb_agg(to_jsonb(evt) ORDER BY evt.id) FROM payment_events evt WHERE evt.order_id=o.id)
            FROM orders o JOIN payments p ON p.id=o.payment_id JOIN order_fulfillments f ON o.id=f.order_id
            JOIN telegram_notices n ON n.order_id=o.id AND n.kind='paid'
            WHERE o.user_id=$1 ORDER BY o.id""",uid)
    records=await history()
    assert len(records)==2
    mode=await pool.fetchval("SELECT lifeline_mode FROM billing_settings")
    try:
        await pool.execute("UPDATE billing_settings SET lifeline_mode='disabled'")
        async with pool.acquire() as c,c.transaction():
            end=await c.fetchval("SELECT now()-interval '10 seconds'")
            await c.execute("""UPDATE subscription_periods SET starts_at=$2::timestamptz-interval '30 days',
                ends_at=$2 WHERE subscription_id=$1""",sid,end)
            await c.execute("UPDATE devices SET expires_at=$2 WHERE id=(SELECT device_id FROM subscriptions WHERE id=$1)",sid,end)
            await c.execute("UPDATE subscriptions SET paid_until=$2,transition_at=$2 WHERE id=$1",sid,end)
            await subscriptions.advance(c,sid,await c.fetchval("SELECT now()"))
            assert sid not in await lifeline.archive_due(pool)  # locked by the transition
        assert sid in await lifeline.archive_due(pool)
        assert records==await history()
        async with pool.acquire() as c:
            assert {s["id"]:s["number"] for s in await customer.access(c,uid)}=={other:1,later:3}
            assert {r["id"] for _,r in await imperial.renewals(c,uid)}=={other,later}
    finally:
        await pool.execute("UPDATE billing_settings SET lifeline_mode=$1",mode)


@qa
@pytest.mark.asyncio
async def test_subscription_buttons_and_support_source(pool,monkeypatch):
    tg,uid,_,_=await buyer(pool,monkeypatch)
    cfg=dict(brand_name="Imperia",cabinet_url="https://cabinet.invalid",support_url="https://cabinet.invalid/")
    monkeypatch.setattr(project,"values",lambda *a,**kw:cfg)
    async def support():
        screen=await imperial.home(pool,uid,tg)
        assert all(screen.rows)
        return [b.url for row in screen.rows for b in row if b.text=="Поддержка"]
    assert not await support()
    cfg["support_bot_url"]="https://t.me/qa_example_bot"
    assert await support()==[cfg["support_bot_url"]]
    cfg.update(support_bot_url="",support_url="https://cabinet.invalid/help")
    assert await support()==[cfg["support_url"]]
    cfg.update(support_url="")
    assert not await support()
    monkeypatch.setattr(customer,"access",AsyncMock(return_value=[
        dict(number=i,name="3 месяца",access="FULL",id=i+10) for i in [3,4]]))
    screen=await imperial.connect(pool,None,uid,None)
    assert screen.rows[0][0].text=="Подписка № 3 · 3 месяца"
    assert screen.rows[0][0].callback_data=="connect:13"


@qa
@pytest.mark.asyncio
async def test_winner_preview_web_mini_ack_and_arq_delivery(pool,monkeypatch):
    from api.admin import raffles
    from api.client_app import create_app
    from api.customer import SESSION
    from stores import customer_auth as auth
    from stores.pricing import Invalid
    from tests.test_telegram63 import Preview,client,launch
    tg,uid,plan,_=await buyer(pool,monkeypatch)
    prev=await pool.fetchrow("SELECT raffle_enabled,accumulate_tickets FROM billing_settings")
    async def event(op,**data):
        async with pool.acquire() as c,c.transaction():
            return await raffle.lifecycle(c,"qa",op,data)
    async def heartbeat(enabled):
        await pool.execute("""INSERT INTO billing_heartbeat VALUES(1,now(),$1,false)
            ON CONFLICT(id) DO UPDATE SET updated_at=now(),delivery_enabled=$1""",enabled)
    try:
        await pool.execute("UPDATE billing_settings SET raffle_enabled=true,accumulate_tickets=false")
        await pool.execute("UPDATE plans SET base_tickets=3 WHERE id=$1",plan)
        did=(await event("start",mode="instant"))["draw_id"]
        for owner in (uid,uid+1):
            p=checkout.Purchase(request_id=uuid4(),operation="grant",plan_id=plan,tier=1,method="demo")
            async with pool.acquire() as c:
                q=await customer.quote(c,owner,p,channel="site")
            await checkout.create(pool,owner,p,expected=q["stamp"])
        await event("stop",draw_id=did)
        await pool.execute("DELETE FROM telegram_notices WHERE kind='paid'")
        numbers=["3","4","1"]
        rows=await raffle.winner_owners(pool,[(did,[3,4,999]),(did+1,[1])])
        assert [x["user_id"] for x in rows]==[str(uid),str(uid+1),None,None]
        assert rows[0]["tg_id"]==str(tg) and not rows[1]["tg_id"]
        await event("save_winners",draw_id=did,numbers=numbers,expected=[],published=False)
        draft=(await raffles.draws(pool,0,1))["items"][0]
        assert [w["number"] for w in draft["owners"]]==numbers
        draft_view=await customer.draws(pool,uid)
        assert not draft_view["wins"] and not draft_view["items"][0]["winning_numbers"]
        ref=dict(draw_id=did,expected=numbers,confirmed=True)
        with pytest.raises(Invalid):
            await event("notify_winners",**ref,published=False)
        await event("publish_winners",**ref,published=False)
        assert (await customer.draws(pool,uid+1))["wins"]==[dict(id=did,matches=["4"])]
        async with pool.acquire() as c:
            with pytest.raises(Invalid):
                await customer.acknowledge_win(c,uid,did,["3","4"])
        mock=Preview()
        app=create_app(mock)
        app.state.db=pool
        async with client(app) as web,client(app) as mini:
            async with pool.acquire() as c:
                web.cookies.set(SESSION,await auth.issue(c,uid))
            token=await auth.launch(pool,launch(tg,"test"),"test")
            mini.headers["Authorization"]="Bearer "+token
            for browser in (web,mini):
                view=(await browser.post("/api/me",json={})).json()["draws"]
                assert view["wins"]==[dict(id=did,matches=["3","1"])]
                assert view["items"][0]["winning_numbers"]==numbers
                assert view["items"][0]["matches"]==["3","1"]
                assert "owners" not in view["items"][0]
            ack=dict(section="draws",action="read",draw_id=did,numbers=["3","1"])
            assert (await mini.post("/api/me",json=ack)).json()=={"ok":True}
            assert not (await web.post("/api/me",json={})).json()["draws"]["wins"]
            result=(await web.post("/api/me",json=dict(section="draws",draw_id=did))).json()
            assert result["items"][0]["matches"]==["3","1"]
        ref["published"]=True
        await heartbeat(False)
        with pytest.raises(Invalid,match="отключена"):
            await event("notify_winners",**ref)
        await heartbeat(True)
        with pytest.raises(Invalid):
            await event("notify_winners",**dict(ref,confirmed=False))
        events=await asyncio.gather(*(event("notify_winners",**ref) for _ in range(2)))
        assert sorted(x["queued"] for x in events)==[0,1]
        send=AsyncMock(return_value=NS(message_id=98))
        await jobs.deliver(pool,send)
        await jobs.deliver(pool,send)
        send.assert_awaited_once()
        user,message=send.await_args.args
        assert user==tg and f"Тираж №{did}" in message and "№3, №1" in message and "№4" not in message
        button=send.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        assert button.callback_data==f"receipt:tickets:{did}:0"
        assert (await event("notify_winners",**ref))["queued"]==0
        owners=(await raffles.draws(pool,0,1))["items"][0]["owners"]
        assert [w["delivery"] for w in owners]==["sent",None,"sent"]
        await event("hide_winners",**ref)
        assert not (await customer.draws(pool,uid+1))["wins"]
        await event("publish_winners",**dict(ref,published=False))
        assert not (await customer.draws(pool,uid))["wins"]
        assert (await event("notify_winners",**ref))["queued"]==0
        # A newly linked winner is eligible. Suppress stale work if withdrawn before dispatch.
        await pool.execute("UPDATE users SET tg_id=$1 WHERE user_id=$2",tid(),uid+1)
        assert (await event("notify_winners",**ref))["queued"]==1
        await event("hide_winners",**ref)
        assert list((await jobs.deliver(pool,send)).values())==["skipped"]
        send.assert_awaited_once()
        await event("publish_winners",**dict(ref,published=False))
        assert (await event("notify_winners",**ref))["queued"]==1
        await heartbeat(False)
        assert list((await jobs.deliver(pool,send)).values())==["skipped"]
        send.assert_awaited_once()
        await heartbeat(True)
        assert (await event("notify_winners",**ref))["queued"]==1
        send.side_effect=TimeoutError()
        assert list((await jobs.deliver(pool,send)).values())==["uncertain"]
        assert (await event("notify_winners",**ref))["queued"]==0
        assert send.await_count==2
    finally:
        await heartbeat(False)
        await pool.execute("UPDATE raffle_draws SET stopped_at=now() WHERE stopped_at IS NULL")
        await pool.execute("UPDATE billing_settings SET raffle_enabled=$1,accumulate_tickets=$2",*prev)
