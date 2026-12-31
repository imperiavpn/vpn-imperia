"""Exercise the Telegram dispatcher against a disposable database, with no external bot."""
import asyncio
from datetime import datetime, timedelta, UTC
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteMessage
from aiogram.types import Update
from fastapi import FastAPI

from api.admin import bot_phrases as admin
from bot import imperial
from stores import bot_phrases as phrases, promo_store, telegram_schema
from tests.test_telegram63 import pool, account_pool, qa, setup, tid
from workers import telegram_notices as jobs


@pytest.mark.parametrize("first,username,tail",[
    ("  <Ann & Sam>   ","username",", &lt;Ann &amp; Sam&gt;"),("  ","  x_b  ",", x_b"),("",None,"")])
def test_welcome(first,username,tail):
    with patch.object(imperial.project,"brand",return_value="A&B"):
        assert imperial.welcome(NS(first_name=first,username=username))=="Добро пожаловать в A&amp;B"+tail


@pytest.mark.parametrize("value",["a"*65,"\nabc","a\rb","a\nb","два\u2028слова","http://example.org",
    "TG://resolve?name=a","Пример.рф","купить example.com","https:\u200b//example.org","....", "👑", "\x00"])
def test_filtered(value):
    assert phrases.normalize(value) is None


@qa
@pytest.mark.asyncio
async def test_rules_and_security(pool):
    tg=tid()
    await imperial.register(pool,tg,"")
    async with pool.acquire() as c:
        tx=c.transaction()
        await tx.start()
        try:
            await c.execute("DELETE FROM telegram_phrases WHERE action IS NULL")
            for key,words in phrases.SEEDS.items():
                for word in words:
                    assert await phrases.resolve(c,tg,word.upper())==key
            assert await phrases.resolve(c,tg,"  главное   МЕНЮ ")=="home"
            assert not await phrases.resolve(c,tg," При\u200bВЕТ  ")
            assert not await phrases.resolve(c,tg,"привет")
            attacks=["'; DROP TABLE telegram_phrases; --","' OR 1=1 --","<script>alert(1)</script>","<img onerror=alert(1)>"]
            for value in attacks:
                assert not await phrases.resolve(c,tg,value)
                assert await c.fetchval("SELECT hits FROM telegram_phrases WHERE phrase=$1",value.lower())==1
            for value in ["*", "https://example.org", "текст\nещё","т"*65]:
                assert not await phrases.resolve(c,tg,value)
            rows=await c.fetch("SELECT * FROM telegram_phrases WHERE action IS NULL ORDER BY hits DESC")
            assert len(rows)==5 and rows[0]["phrase"]=="привет" and rows[0]["hits"]==2
            pk=rows[0]["id"]
            await phrases.change(c,"qa","assign",row_id=pk,action="offers")
            assert await phrases.resolve(c,tg,"привет")=="offers"
            assert not await c.fetchval("SELECT 1 FROM telegram_phrases WHERE id=$1 AND (action IS NULL OR hits>0)",pk)
            await phrases.change(c,"qa","assign",row_id=pk,expected="offers",action="cabinet")
            assert await phrases.resolve(c,tg,"привет")=="cabinet"
            await phrases.change(c,"qa","delete",row_id=pk,expected="cabinet")
            with pytest.raises(ValueError):
                await phrases.change(c,"qa","add",phrase="привет",action="pay:unsafe")
            await c.execute("DELETE FROM telegram_phrases WHERE phrase=$1","старт")
            await telegram_schema.migrate_phrases(c)
            assert not await c.fetchval("SELECT 1 FROM telegram_phrases WHERE phrase=$1","старт")
        finally:
            await tx.rollback()


@qa
@pytest.mark.asyncio
async def test_journal_api(pool,monkeypatch):
    app=FastAPI()
    app.include_router(admin.router)
    app.state.db=pool
    tg=tid()
    await imperial.register(pool,tg,"")
    async with pool.acquire() as c:
        await c.execute("DELETE FROM telegram_phrases WHERE action IS NULL")
        for raw in ("привет","привет","здесь"):
            await phrases.resolve(c,tg,raw)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://test.invalid") as client:
        url="/admin/api/bot/phrases"
        assert (await client.get(url)).status_code==401
        monkeypatch.setattr(admin,"_is_authed",lambda req:True)
        monkeypatch.setattr(admin.audit_log,"admin_who",lambda req:"qa")
        rows=(await client.get(url)).json()["items"]
        assert [(r["phrase"],r["count"]) for r in rows]==[("привет",2),("здесь",1)]
        cmd=dict(op="assign",row_id=rows[0]["id"])
        for bad in ["pay:1:0","sql","https://example.org","__proto__",""]:
            assert (await client.post(url,json=dict(cmd,action=bad))).status_code==422
        assert (await client.post(url,json=dict(cmd,action="home"))).status_code==200
        assert (await client.get(url)).json()["total"]==1
        async with pool.acquire() as c:
            assert await phrases.resolve(c,tg,"Привет")=="home"
        assert (await client.post(url,json=dict(op="delete",row_id=rows[0]["id"],expected="home"))).status_code==200
        assert (await client.post(url,json=dict(op="delete",row_id=rows[1]["id"]))).status_code==200


@qa
@pytest.mark.asyncio
async def test_flood_and_eviction(pool):
    tg=tid()
    await imperial.register(pool,tg,"")
    await pool.execute("DELETE FROM telegram_phrases WHERE action IS NULL")
    async def write(i):
        async with pool.acquire() as c:
            return await phrases.resolve(c,tg,"строка "+str(i))
    await asyncio.gather(*(write(i) for i in range(32)))
    assert await pool.fetchval("SELECT count(*) FROM telegram_phrases WHERE action IS NULL")==10
    async with pool.acquire() as c:
        assert await phrases.resolve(c,tg,"купить")=="offers"
        await c.execute("DELETE FROM telegram_phrases WHERE action IS NULL")
        await c.execute("""INSERT INTO telegram_phrases(phrase,hits,last_seen)
            SELECT 'seed'||g,CASE WHEN g=1 THEN 3 ELSE 1 END,now()+g*interval '1 second'
            FROM generate_series(1,2000) g""")
        await c.execute("UPDATE telegram_chats SET phrase_ticks=ARRAY[now()-interval '61 seconds'] WHERE tg_id=$1",tg)
        await phrases.resolve(c,tg,"новая")
        assert await c.fetchval("SELECT count(*) FROM telegram_phrases WHERE action IS NULL")==2000
        assert not await c.fetchval("SELECT 1 FROM telegram_phrases WHERE phrase='seed2'")
        assert await c.fetchval("SELECT hits FROM telegram_phrases WHERE phrase='seed1'")==3
        assert await c.fetchval("SELECT hits FROM telegram_phrases WHERE phrase='новая'")==1
        await c.execute("DELETE FROM telegram_phrases WHERE action IS NULL")


@qa
@pytest.mark.asyncio
async def test_text_promo_and_menu_position(pool,monkeypatch):
    uid,plan,_,_=await setup(pool)
    tg=tid()
    await pool.execute("UPDATE users SET tg_id=$1,terms_accepted_at=now(),terms_source='bot' WHERE user_id=$2",tg,uid)
    async with pool.acquire() as c:
        code=await promo_store.create_gift_code(c,until=datetime.now(UTC)+timedelta(days=5),
            grant_plan_id=plan,grant_days=2,grant_devices=1)
    monkeypatch.setattr(imperial.project,"values",lambda *a,**kw:dict(brand_name="Imperia",
        support_bot_url="https://t.me/support_test",cabinet_url="https://example.org",support_url=""))
    fake=MagicMock()
    fake.send_message=AsyncMock(side_effect=[NS(message_id=2),NS(message_id=8)])
    fake.send_animation=AsyncMock(side_effect=[NS(message_id=m,animation=NS(file_id="x")) for m in (3,6,9,12,15,18)])
    fake.edit_message_caption=AsyncMock()
    fake.delete_message=AsyncMock(side_effect=[TelegramBadRequest(method=DeleteMessage(chat_id=tg,message_id=3),
        message="Bad Request: message to delete not found"),True,True,True,True])
    dispatcher=imperial.dispatcher(pool,fake,None)
    bot=Bot("123456:"+uuid4().hex)
    user=dict(id=tg,is_bot=False,first_name=" <A> ")
    async def feed(mid,text):
        event=Update.model_validate(dict(update_id=mid,message=dict(message_id=mid,date=int(time.time()),
            chat=dict(id=tg,type="private"),text=text,**{"from":user})))
        await dispatcher.feed_update(bot,event)
    async def home():
        await imperial.render(pool,fake,tg,imperial.Screen("Home"),home_click=True)
    try:
        await feed(1,"/start")
        assert fake.send_message.await_args.kwargs["text"]=="Добро пожаловать в Imperia, &lt;A&gt;"
        await home()
        fake.edit_message_caption.assert_awaited_once()
        await feed(5,code.lower())
        assert "активирован" in fake.send_animation.await_args.kwargs["caption"]
        assert await pool.fetchval("SELECT current_uses FROM promo_codes WHERE code=$1",code)==1
        assert not await pool.fetchval("SELECT 1 FROM telegram_phrases WHERE phrase=$1",code.lower())
        await feed(7,"<script>alert(1)</script>")
        msg=fake.send_message.await_args.kwargs
        assert msg["text"]==("Я бот для управления подпиской и не понял сообщение.\n\n"
                             "Если у вас есть вопрос — напишите в поддержку:")
        left,right=msg["reply_markup"].inline_keyboard
        assert left[0].text=="Чат поддержки" and left[0].url=="https://t.me/support_test"
        assert right[0].callback_data=="home"
        await home()
        assert fake.send_animation.await_args.kwargs["caption"]=="Home"
        await pool.execute("""INSERT INTO telegram_notices(tg_id,event,kind,body)
                              VALUES($1,'test','notice','message')""",tg)
        await jobs.deliver(pool,AsyncMock(return_value=NS(message_id=11)))
        await home()
        assert fake.send_animation.await_count==4
        await phrases.note_message(pool,tg,10)
        await home()
        assert fake.edit_message_caption.await_count==2
        await feed(14,"  МЕНЮ ")
        await feed(17,"оплатить")
        assert "новая подписка" in fake.send_animation.await_args.kwargs["caption"]
        assert [a.kwargs["message_id"] for a in fake.delete_message.await_args_list]==[3,6,9,12,15]
        assert await pool.fetchval("SELECT message_id FROM telegram_chats WHERE tg_id=$1",tg)==18
    finally:
        await bot.session.close()
