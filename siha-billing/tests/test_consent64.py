"""Consent flows. All database cases use a disposable PostgreSQL and fake Telegram."""
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from aiogram import Bot
from aiogram.types import Update, CallbackQuery
from api.admin import content
from api.client_app import create_app
from bot import imperial
from stores import legal, customer_auth as auth
from tests.client_preview import Preview
from tests.test_client62 import pool, qa
from tests.test_telegram63 import client, tid


@pytest.mark.parametrize("bad",[
    "<img src=x onerror=alert(1)>", "<script>bad()</script>", '<a href="javascript:alert(1)">x</a>',
    '<a href="&#106;avascript:alert(1)">x</a>', '<a href="https://example.test" onclick="bad()">x</a>',
    "<b>open", "<b><i>x</b></i>", "<u style='position:absolute'>y</u>", "<!-- comment -->",
    '<a href="//example.test">x</a>', "<li>X</li>", "  ", "[[Button|cmd:x]]",
])
def test_document_rejects_bad_markup(bad):
    for web in (True,False):
        with pytest.raises(ValueError):
            legal.render(bad,web=web)


@qa
@pytest.mark.asyncio
async def test_documents_admin_public_and_telegram(pool,monkeypatch):
    app=create_app(Preview())
    app.state.db=pool
    monkeypatch.setattr(content,"_is_authed",lambda r:True)
    monkeypatch.setattr(content.audit_log,"admin_who",lambda r:"qa")
    monkeypatch.setattr(content.bot_content,"invalidate_messages_cache_global",AsyncMock())
    request=NS(app=app,json=AsyncMock())
    async with client(app) as visitor:
        for page,key in legal.DOCUMENTS.items():
            previous=await pool.fetchval("SELECT text FROM bot_messages WHERE key=$1",key)
            assert previous
            response=await visitor.get("/"+page)
            assert response.status_code==200 and "[[" not in response.text
            try:
                request.json.return_value=dict(key=key,text="<b onclick='evil'>X</b>")
                assert (await content.api_bot_message_save(request))["status"]=="error"
                value=('<p>Обновлено <b>только что</b></p><ol><li><i>Да</i></li><li><u>Нет</u></li></ol>'
                       '<a href="https://example.test/?x=1&amp;y=2">Документ</a> &lt;script&gt;')
                request.json.return_value=dict(key=key,text=value)
                saved=await content.api_bot_message_save(request)
                assert saved["status"]=="ok",saved
                tg=await legal.published(pool,page,web=False)
                html=(await visitor.get("/"+page)).text
                for text in (tg,html):
                    assert "Обновлено <b>только что</b>" in text and "1. <i>Да</i>" in text
                    assert 'href="https://example.test/?x=1&amp;y=2"' in text and "&lt;script&gt;" in text
                assert "target=" not in tg and "<li>" not in tg and "noopener" in html
            finally:
                await pool.execute("UPDATE bot_messages SET text=$2 WHERE key=$1",key,previous)


@qa
@pytest.mark.asyncio
async def test_otp_consent_after_email_proof_only(pool):
    app=create_app(Preview())
    app.state.db=pool
    email=uuid4().hex+"@example.test"
    async with client(app) as web:
        await web.get("/login")
        async def code():
            msg=(await web.post("/api/signin",json=dict(channel="email",email=email))).json()
            return dict(id=msg["id"],code=msg["mock"])
        payload=await code()
        bad=await web.post("/api/verify",json=dict(payload,code="invalid"))
        assert "registration" not in bad.json()
        for extras in ({},{"accepted":False},{"accepted":1},{"accepted":"true"}):
            r=await web.post("/api/verify",json=dict(payload,**extras))
            assert r.status_code==422 and r.json()["registration"]
            assert not await pool.fetchval("SELECT 1 FROM users WHERE email=$1",email)
        assert (await web.post("/api/verify",json=dict(payload,accepted=True,password=uuid4().hex))).status_code==200
        uid=await auth.session(pool,web.cookies["imperia_session"])
        row=await pool.fetchrow("SELECT terms_source,terms_accepted_at FROM users WHERE user_id=$1",uid)
        assert row[0]=="web" and row[1]
        await web.post("/api/logout",json={})
        from tests.test_client62 import elapse_mail_limits
        await elapse_mail_limits(pool)
        assert (await web.post("/api/verify",json=await code())).status_code==200
        assert row[1]==await pool.fetchval("SELECT terms_accepted_at FROM users WHERE user_id=$1",uid)


@qa
@pytest.mark.asyncio
async def test_bot_gates_commands_refuses_edits_and_sends_menu(pool,monkeypatch):
    monkeypatch.setattr(imperial.project,"values",lambda *a,**kw:dict(brand_name="Imperia",
        bot_url="https://t.me/test_my_vpnbot",cabinet_url="https://example.test",support_url=""))
    fake=MagicMock()
    fake.send_message=AsyncMock(return_value=NS(message_id=80))
    fake.edit_message_text=AsyncMock()
    fake.send_animation=AsyncMock(return_value=NS(message_id=81,animation=NS(file_id="file")))
    fake.delete_message=AsyncMock()
    monkeypatch.setattr(CallbackQuery,"answer",AsyncMock())
    dp=imperial.dispatcher(pool,fake,None)
    bot=Bot("123456:"+uuid4().hex)
    tg=tid()
    user=dict(id=tg,is_bot=False,first_name="Demo")
    async def feed(mid,text,button=False):
        msg={"message_id":mid,"chat":dict(type="private",id=tg),"date":int(time.time()),"from":user}
        if button:
            event={"callback_query":{"id":str(mid),"data":text,"from":user,"chat_instance":"demo","message":msg}}
        else:
            event={"message":dict(msg,text=text)}
        await dp.feed_update(bot,Update.model_validate(dict(event,update_id=mid)))
    try:
        for i,arg in enumerate(("/start","/help","Главное меню","Привет","/other"),1):
            await feed(i,arg)
            sent=fake.send_message.await_args.kwargs
            assert "startapp=terms" in sent["text"] and "https://example.test/privacy" in sent["text"]
            assert [b.text for row in sent["reply_markup"].inline_keyboard for b in row]==[
                "Я согласен с условиями","Не согласен с условиями"]
        await feed(80,"terms:no",True)
        assert "необходимо принять" in fake.send_message.await_args.kwargs["text"]
        await feed(80,"offers",True)
        fake.send_animation.assert_not_awaited()
        fake.edit_message_text.assert_not_awaited()
        assert not await pool.fetchval("SELECT terms_accepted_at FROM users WHERE tg_id=$1",tg)
        await feed(80,"terms:yes",True)
        edited=fake.edit_message_text.await_args.kwargs
        assert edited["message_id"]==80 and "Соглашение принято" in edited["text"] and not edited["reply_markup"]
        assert fake.send_message.await_args.kwargs["reply_markup"].keyboard[0][0].text=="Главное меню"
        fake.send_animation.assert_awaited_once()
        fake.delete_message.assert_not_awaited()
        row=await pool.fetchrow("SELECT terms_source,terms_accepted_at FROM users WHERE tg_id=$1",tg)
        assert row[0]=="bot" and row[1]
        await feed(80,"terms:yes",True)
        fake.send_animation.assert_awaited_once()
        assert row[1]==await pool.fetchval("SELECT terms_accepted_at FROM users WHERE tg_id=$1",tg)
    finally:
        await bot.session.close()
