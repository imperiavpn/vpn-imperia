"""Only isolated PostgreSQL, fake Telegram and mail transports."""
import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4, UUID

import pytest

from api.client_app import create_app
from bot import imperial
from core import mail
from stores import auth_policy as policy, customer_auth as auth, project_settings as ps, account_merge
from stores.pricing import Invalid
from tests.client_preview import Preview
from tests.test_client62 import qa, pool
from tests.test_telegram63 import client, tid, launch


def test_disposable_domains_and_explicit_exceptions(monkeypatch):
    for host in ("tempmail.com","10minutemail.net","guerrillamail.com","mailinator.com",
                 "Yopmail.com","dropmail.me","sub.temp-mail.org"):
        with pytest.raises(Invalid,match="Временная"):
            policy.check_domain("qa@"+host)
    p=policy.validate(dict(policy.DEFAULT,denied=[" BLOCK.test, forbid.test"],allowed=["ok.block.test","mailinator.com"]))
    monkeypatch.setattr(policy,"current",lambda:p)
    for host in ("ok.block.test","x.ok.block.test","mailinator.com","notblock.test"):
        policy.check_domain("qa@"+host)
    for host in ("block.test","x.forbid.test"):
        with pytest.raises(Invalid):
            policy.check_domain("qa@"+host)
    for bad in (dict(denied=["example.test"],allowed=["example.test"]),dict(min_length=73),
                dict(ip_pause=0),dict(latin=1),dict(allowed=["*"])):
        with pytest.raises(ps.Invalid):
            policy.validate(dict(policy.DEFAULT,**bad))


@qa
@pytest.mark.asyncio
async def test_project_policy_registration_password_then_code(pool,monkeypatch):
    assert policy.public()["min_length"]==8
    for bad in ("1234567","A b12345","ж"*37):
        with pytest.raises(Invalid):
            auth.password_input(bad)
    assert auth.password_input("x"*8)
    app=create_app(Preview())
    app.state.db=pool
    email=uuid4().hex+"@example.test"
    async with client(app) as web:
        await web.get("/login")
        web.headers["x-real-ip"]="192.0.2.65"
        async def send():
            r=await web.post("/api/signin",json=dict(channel="email",email=email))
            assert r.status_code==200
            return dict(code=r.json()["mock"],id=r.json()["id"])
        proof=await send()
        assert await pool.fetchval("""SELECT abs(extract(epoch from (expires_at-created_at))-360)<1
                                     FROM telegram_login_requests WHERE id=$1""",UUID(proof["id"]))
        missing=await web.post("/api/verify",json=dict(proof,accepted=True))
        assert missing.status_code==409
        password="A"+uuid4().hex[:7]
        assert (await web.post("/api/verify",json=dict(proof,accepted=True,password=password))).status_code==200
        uid=await auth.session(pool,web.cookies["imperia_session"])
        monkeypatch.setattr(ps,"_notify",AsyncMock())
        original=(await ps.read(pool))["project"]
        rules=dict(policy.DEFAULT,min_length=11,latin=True,upper=True,lower=True,special=True,digit=True,
                   denied=["demo.invalid"])
        new=await ps.save(pool,"project",dict(revision=original["revision"],data=dict(original["data"],auth_policy=rules)),"qa")
        try:
            assert policy.public()["min_length"]==11
            assert "denied" not in (await web.get("/api/site")).json()["password_policy"]
            for bad in ("Aa1!","noletters123!","ALLCAPS123!","NoDigitsHere!","NoSpecial123","ВadFormat123!"):
                with pytest.raises(Invalid):
                    auth.password_input(bad)
            assert auth.password_input("Acceptable9!")
            assert await auth.session(pool,await auth.password_login(pool,email,password))==uid
            from tests.test_client62 import elapse_mail_limits
            await elapse_mail_limits(pool)
            assert (await web.post("/api/verify",json=await send())).status_code==200
        finally:
            await ps.save(pool,"project",dict(revision=new["revision"],
                         data=dict(original["data"],auth_policy=policy.DEFAULT)),"qa")


@qa
@pytest.mark.asyncio
async def test_smart_attach_no_mail_until_accepted_no_logout(pool):
    tg=tid()
    uid=await imperial.register(pool,tg,"")
    await pool.execute("UPDATE users SET terms_accepted_at=now(),terms_source='bot' WHERE user_id=$1",uid)
    token=await auth.launch(pool,launch(tg,"test"),"test")
    email=uuid4().hex+"@example.test"
    app=create_app(Preview())
    app.state.db=pool
    async with client(app) as web:
        web.headers.update({"Authorization":"Bearer "+token,"x-real-ip":"192.0.2.88"})
        async def post(op,**data):
            return await web.post("/api/"+op,json=data)
        offer=await post("merge",step="begin",email=email)
        assert offer.json()=={"channel":"attach"}
        assert not await pool.fetchval("SELECT 1 FROM telegram_login_requests WHERE email=$1",email)
        proof=(await post("attach",email=email)).json()
        assert (await post("attach-verify",id=proof["id"],code="wrong")).status_code==409
        assert (await post("attach-verify",id=proof["id"],code=proof["mock"])).status_code==200
        assert await auth.session(pool,token,True)==uid
        assert await pool.fetchval("SELECT email FROM users WHERE user_id=$1",uid)==email
        assert not await pool.fetchval("SELECT 1 FROM account_merges WHERE kept_id=$1",uid)
        other=await imperial.register(pool,tid(),"")
        other_token=await auth.issue(pool,other)
        with pytest.raises(Invalid,match="другому аккаунту Telegram"):
            await auth.merge(pool,other,other_token,"begin",dict(email=email))


@qa
@pytest.mark.asyncio
async def test_independent_freezes_and_no_delivery(pool,monkeypatch):
    from tests.test_client62 import elapse_mail_limits
    sent=AsyncMock()
    monkeypatch.setattr(mail,"send_verification_code",sent)
    monkeypatch.setattr(mail,"is_configured",lambda:True)
    base=uuid4().hex
    email=base+"@gmail.com"
    alias=base[:4]+"."+base[4:]+"+1@googlemail.com"
    ip=uuid4().hex
    async def begin(email,addr):
        return await auth.begin(pool,uuid4().hex,"email",email,"",ip=addr)
    with pytest.raises(Invalid,match="Временная"):
        await begin("test@mailinator.com",ip)
    sent.assert_not_awaited()
    await begin(email,ip)
    with pytest.raises(policy.Wait) as caught:
        await begin(alias.upper(),uuid4().hex)
    assert 298<=caught.value.seconds<=300 and policy.SENT in str(caught.value)
    for index,seconds in enumerate(policy.STEPS):
        if index:
            await begin(uuid4().hex+"@example.test",ip)
        for _ in range(2):
            with pytest.raises(policy.Wait) as caught:
                await begin(uuid4().hex+"@example.test",ip)
            assert seconds-2<=caught.value.seconds<=seconds
        await elapse_mail_limits(pool,seconds+1)
    assert sent.await_count==len(policy.STEPS)
    before=sent.await_count
    same=uuid4().hex+"@example.test"
    results=await asyncio.gather(*(begin(same,uuid4().hex) for _ in range(5)),return_exceptions=True)
    assert sum(isinstance(x,policy.Wait) for x in results)==4 and sent.await_count==before+1
    app=create_app(Preview())
    app.state.db=pool
    async with client(app) as web:
        await web.get("/login")
        r=await web.post("/api/signin",json=dict(channel="email",email=same))
        assert r.status_code==429 and int(r.headers["retry-after"])==r.json()["retry_after"]
        assert "через" in r.json()["error"]


@qa
@pytest.mark.asyncio
async def test_ip_reset_on_success_email_still_locked_and_expired_code(pool):
    from tests.test_client62 import elapse_mail_limits
    ip="192.0.2.21"
    async def send():
        email=uuid4().hex+"@example.test"
        return email,await auth.begin(pool,email,"email",email,"",preview=Preview(),ip=ip)
    first,expired=await send()
    await pool.execute("UPDATE telegram_login_requests SET expires_at=now() WHERE id=$1",UUID(expired["id"]))
    with pytest.raises(Invalid):
        await auth.complete(pool,first,UUID(expired["id"]),expired["mock"])
    await elapse_mail_limits(pool,61)
    address,row=await send()
    with pytest.raises(policy.Wait) as pause:
        await send()
    assert 177<=pause.value.seconds<=180
    await auth.complete(pool,address,UUID(row["id"]),row["mock"],accepted=True,password="A"+uuid4().hex)
    with pytest.raises(policy.Wait) as pause:
        await send()
    assert 1<=pause.value.seconds<=60
    await elapse_mail_limits(pool,61)
    with pytest.raises(policy.Wait,match="Спам"):
        await auth.begin(pool,address,"email",address,"",preview=Preview(),ip=ip)
    await send()


@qa
@pytest.mark.asyncio
async def test_seed_on_migration_saves_manual_removal_and_password_rules(pool,monkeypatch):
    from stores import customer_schema
    expected=set("""mailinator.com tempmail.com temp-mail.org temp-mail.io tempmail.io guerrillamail.com
    sharklasers.com grr.la yopmail.com 10minutemail.com 10minutemail.net throwawaymail.com
    throwawayemail.com dispostable.com fakeinbox.com maildrop.cc getnada.com mytemp.email mohmal.com trashmail.com""".split())
    assert set((await ps.read(pool))["project"]["data"]["auth_policy"]["denied"])==expected
    async with pool.acquire() as c:
        tx=c.transaction()
        await tx.start()
        try:
            row=(await ps.read(c))["project"]
            data=dict(row["data"],auth_policy=dict(policy.DEFAULT,denied=[]))
            await ps.write(c,"project",data,row["sources"],row["revision"]+1,"qa",["auth_policy"])
            await customer_schema.migrate(c)
            assert (await ps.read(c))["project"]["data"]["auth_policy"]["denied"]==[]
        finally:
            await tx.rollback()
    rules=dict(policy.DEFAULT,latin=True)
    monkeypatch.setattr(policy,"current",lambda:rules)
    digits="12345678"
    with pytest.raises(Invalid):
        auth.password_input(digits)
    assert auth.password_input("A"+digits)
    rules.update(numeric_only=True,upper=True,lower=True,special=True)
    assert auth.password_input(digits)==digits
    with pytest.raises(Invalid):
        auth.password_input("123")
    with pytest.raises(Invalid):
        auth.password_input("Тестовый1!")


@qa
@pytest.mark.asyncio
async def test_registration_validates_before_delivery_and_logs_in(pool,monkeypatch):
    preview=Preview()
    spy=AsyncMock(wraps=preview.challenge)
    monkeypatch.setattr(preview,"challenge",spy)
    app=create_app(preview)
    app.state.db=pool
    async with client(app) as web:
        await web.get("/login")
        email=uuid4().hex+"@example.test"
        password="T"+uuid4().hex
        body=dict(channel="email",register=True,email=email,password=password,accepted=True)
        for change in (dict(accepted=False),dict(password="bad")):
            assert (await web.post("/api/signin",json=dict(body,**change))).status_code>=400
        spy.assert_not_awaited()
        sent=(await web.post("/api/signin",json=body)).json()
        assert not await pool.fetchval("SELECT 1 FROM users WHERE email=$1",email)
        again=await web.post("/api/signin",json=body)
        assert again.status_code==429 and again.json()["already_sent"] and policy.SENT in again.json()["error"]
        spy.assert_awaited_once()
        ok=await web.post("/api/verify",json=dict(id=sent["id"],code=sent["mock"],password=password,accepted=True))
        assert ok.status_code==200
        assert await auth.session(pool,web.cookies["imperia_session"])==await auth.session(pool,await auth.password_login(pool,email,password))


@qa
@pytest.mark.asyncio
async def test_mail_staircase_aliases_ban_and_owner_unlock(pool,monkeypatch):
    from api.admin import project_settings as admin
    from types import SimpleNamespace as NS
    from tests.test_client62 import elapse_mail_limits
    import json
    base=uuid4().hex
    email=base+"@gmail.com"
    delivered=AsyncMock()
    monkeypatch.setattr(mail,"send_verification_code",delivered)
    monkeypatch.setattr(mail,"is_configured",lambda:True)
    async def send():
        alias=base[:4]+"."+base[4:]+"+"+uuid4().hex[:6]+"@GoogleMail.com"
        return await auth.begin(pool,uuid4().hex,"email",alias,"",ip=uuid4().hex)
    for count,pause in enumerate([300,300,300,600,1800,3600,18000,36000,86400],1):
        await send()
        for _ in range(2):
            with pytest.raises(policy.Wait) as caught:
                await send()
            assert caught.value.already_sent and "Спам" in str(caught.value)
            assert pause-2<=caught.value.seconds<=pause
        assert delivered.await_count==count
        penalties=(await policy.penalties(pool))["items"]
        if count>=3:
            assert len(penalties)==1 and penalties[0]["email"]==email
            assert penalties[0]["count"]==count and not penalties[0]["banned"]
        else:
            assert not penalties
        await elapse_mail_limits(pool,pause+1)
    for _ in range(2):
        with pytest.raises(Invalid,match="поддержку"):
            await send()
    assert delivered.await_count==9
    assert await pool.fetchval("SELECT purge_at='infinity' FROM verification_budget WHERE penalty_email=$1",email)
    request=NS(method="GET",app=NS(state=NS(db=pool)),query_params={})
    monkeypatch.setattr(admin,"_is_authed",lambda r:True)
    monkeypatch.setattr(admin.audit_log,"admin_who",lambda r:"owner:qa")
    banned=(await admin.edit(request,"mail-penalties"))["items"][0]
    assert banned["banned"] and not banned["waiting"]
    request.method="POST"
    request.body=AsyncMock(return_value=json.dumps(dict(action="reset",email=email,revision=banned["revision"])).encode())
    assert (await admin.edit(request,"mail-penalties"))["status"]=="ok"
    assert (await admin.edit(request,"mail-penalties")).status_code==409
    assert not (await policy.penalties(pool))["items"]
    assert await pool.fetchval("SELECT count(*) FROM audit_log WHERE action='auth.email.reset' AND who='owner:qa'")>=1
    await send()
    assert delivered.await_count==10
    with pytest.raises(policy.Wait) as pause:
        await send()
    assert 298<=pause.value.seconds<=300


@qa
@pytest.mark.asyncio
async def test_mail_confirm_clears_escalation_and_delivery_error_does_not_count(pool,monkeypatch):
    from tests.test_client62 import elapse_mail_limits
    email=uuid4().hex+"@example.test"
    async def send():
        return await auth.begin(pool,"mail-reset","email",email,"",preview=Preview(),ip=uuid4().hex)
    for _ in range(3):
        await send()
        await elapse_mail_limits(pool,301)
    monkeypatch.setattr(mail,"is_configured",lambda:True)
    monkeypatch.setattr(mail,"send_verification_code",AsyncMock(side_effect=mail.MailError("unavailable")))
    with pytest.raises(mail.MailError):
        await auth.begin(pool,"mail-reset","email",email,"",ip=uuid4().hex)
    assert (await policy.penalties(pool))["items"][0]["count"]==3
    await elapse_mail_limits(pool,301)
    r=await send()
    with pytest.raises(policy.Wait) as caught:
        await send()
    assert 598<=caught.value.seconds<=600
    await auth.complete(pool,"mail-reset",UUID(r["id"]),r["mock"],accepted=True,password="A"+uuid4().hex)
    assert not (await policy.penalties(pool))["items"]
    with pytest.raises(policy.Wait) as caught:
        await send()
    assert 297<=caught.value.seconds<=300
    await elapse_mail_limits(pool,301)
    await send()
    assert await pool.fetchval("SELECT max(email_streak) FROM verification_budget")==1
