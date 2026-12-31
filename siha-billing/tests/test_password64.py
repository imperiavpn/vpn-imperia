"""Exercise browser passwords only against the isolated profile. No actual mail or third-party calls."""
from datetime import datetime, UTC
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from api.client_app import create_app
from core import auth as hashes, mail
from stores import customer_auth as auth, pricing
from tests.client_preview import Preview
from tests.test_client62 import pool, qa
from tests.test_telegram63 import client


@qa
@pytest.mark.asyncio
async def test_login_password_change_otp_and_revocation(pool,monkeypatch):
    address=uuid4().hex+"@example.test"
    old,new=uuid4().hex,uuid4().hex
    preview=Preview()
    app=create_app(preview)
    app.state.db=pool
    delivery=AsyncMock()
    monkeypatch.setattr(mail,"send_verification_code",delivery)
    async with client(app) as primary,client(app) as other,client(app) as reset:
        for browser in (primary,other,reset):
            await browser.get("/login")
        async def code_login(browser,**registration):
            r=await browser.post("/api/signin",json=dict(channel="email",email=address))
            assert r.status_code==200
            msg=r.json()
            assert (await browser.post("/api/verify",json=dict(id=msg["id"],code=msg["mock"],**registration))).status_code==200
        async def sign_in(value):
            return await other.post("/api/signin",json=dict(channel="password",email=address.upper(),password=value))
        assert (await other.post("/api/set-password",json=dict(password=new))).status_code==401
        await code_login(primary,accepted=True,password=uuid4().hex)
        before=(await primary.post("/api/me",json={})).json()["owner"]
        assert before["has_password"] and before["password_email"]==address
        missing=await sign_in(old)
        assert missing.status_code==409
        uid=await auth.session(pool,primary.cookies["imperia_session"])
        count=await pool.fetchval("SELECT count(*) FROM telegram_login_requests WHERE email=$1",address)
        for bad in ["short","ю"*37]:
            assert (await primary.post("/api/set-password",json=dict(password=bad))).status_code==409
        r=await primary.post("/api/set-password",json=dict(password=old))
        assert r.status_code==200
        stored=await pool.fetchval("SELECT password_hash FROM users WHERE user_id=$1",uid)
        assert stored.startswith("$2") and stored!=old and await hashes.verify_password_async(old,stored)
        assert (await sign_in(new)).json()==missing.json()
        assert (await sign_in(old)).status_code==200
        me=await other.post("/api/me",json={})
        assert me.json()["owner"]["has_password"] and stored not in me.text and old not in me.text
        other_token=other.cookies["imperia_session"]
        assert (await primary.post("/api/set-password",json=dict(password=new))).status_code==200
        assert await auth.session(pool,primary.cookies["imperia_session"])==uid
        assert not await auth.session(pool,other_token)
        assert await pool.fetchval("SELECT count(*) FROM telegram_login_requests WHERE email=$1",address)<=count
        delivery.assert_not_awaited()
        assert (await sign_in(old)).status_code==409
        assert (await sign_in(new)).status_code==200
        from tests.test_client62 import elapse_mail_limits
        await elapse_mail_limits(pool)
        await code_login(reset)
        assert await auth.session(pool,reset.cookies["imperia_session"])==uid
        assert (await sign_in(old)).status_code==409
        assert (await sign_in(old)).status_code==429
        text=await pool.fetchval("SELECT string_agg(details::text,'') FROM audit_log WHERE target=$1",str(uid))
        assert text and old not in text and new not in text and stored not in text


@qa
@pytest.mark.asyncio
async def test_verified_google_only_and_session_check(pool):
    email=uuid4().hex+"@example.test"
    plain=uuid4().hex
    uid=10**11+uuid4().int%10**10
    async with pool.acquire() as c:
        await c.execute("INSERT INTO users(user_id,tg_id) VALUES($1,$1)",uid)
        token=await auth.issue(c,uid)
    with pytest.raises(pricing.Invalid):
        await auth.set_password(pool,uid,token,False,plain)
    await pool.execute("UPDATE users SET google_id=$2,google_email=$3 WHERE user_id=$1",uid,uuid4().hex,email)
    with pytest.raises(pricing.Invalid):
        await auth.set_password(pool,uid,uuid4().hex,False,plain)
    await auth.set_password(pool,uid,token,False,plain)
    assert await auth.session(pool,await auth.password_login(pool,email,plain))==uid
    browser=uuid4().hex
    msg=await auth.begin(pool,browser,"email",email,"",preview=Preview())
    from uuid import UUID
    otp=await auth.complete(pool,browser,UUID(msg["id"]),msg["mock"])
    assert await auth.session(pool,otp)==uid
    assert await auth.session(pool,await auth.password_login(pool,email,plain))==uid


@qa
@pytest.mark.asyncio
async def test_hourly_default_and_batch(pool):
    from stores import slot_schema
    from workers.traffic_collector import collect_slots
    async with pool.acquire() as c:
        tx=c.transaction()
        await tx.start()
        try:
            await c.execute("UPDATE billing_settings SET traffic_seconds=120")
            await slot_schema.migrate(c)
            assert await c.fetchval("SELECT traffic_seconds FROM billing_settings")==120
            assert await c.fetchval("UPDATE billing_settings SET traffic_seconds=DEFAULT RETURNING traffic_seconds")==3600
            assert await c.fetchval("SELECT slot_month_gb FROM billing_settings")==1024
        finally:
            await tx.rollback()
    c=AsyncMock()
    await collect_slots(c,2,[(f"mock-{i}",23,45) for i in range(10000)],datetime.now(UTC))
    c.fetchval.assert_awaited_once()
    sql,node,keys,up,down,at=c.fetchval.await_args.args
    assert len(keys)==len(up)==len(down)==10000
    assert "unnest(" in sql and "GROUP BY" in sql and "UPDATE subscription_slot_nodes" in sql
    c.execute.assert_not_awaited()
    c.executemany.assert_not_awaited()


@pytest.mark.asyncio
async def test_template_refresh_keeps_hourly_deadline(monkeypatch):
    from types import SimpleNamespace
    from workers import subscription_worker as worker
    pool=AsyncMock()
    row=dict(templates=True,requested_at=None,structure_revision="same",probe_email=None,discover=False,stats=False)
    pool.fetchrow.return_value=row
    pool.fetch.return_value=[]
    sample=SimpleNamespace(revision="same",samples=[("example",10,12)])
    panel=AsyncMock()
    panel.snapshot.return_value=sample
    monkeypatch.setattr(worker.lifeline,"deliver",AsyncMock())
    monkeypatch.setattr(worker.lifeline,"discover",AsyncMock())
    monkeypatch.setattr(worker,"refresh",AsyncMock())
    monkeypatch.setattr(worker,"traffic",AsyncMock())
    async def run():
        await worker.service_node(pool,{"id":2},None,adapter=lambda *_:panel)
    await run()
    worker.traffic.assert_not_awaited()
    row["requested_at"]=datetime.now(UTC)
    await run()
    worker.refresh.assert_awaited_once()
    worker.traffic.assert_not_awaited()
    panel.snapshot.side_effect=TimeoutError()
    await run()
    assert not any("traffic_at" in call.args[0] for call in pool.execute.await_args_list)
    panel.snapshot.side_effect=None
    row.update(stats=True,requested_at=None,templates=False)
    await run()
    worker.traffic.assert_awaited_once_with(pool,2,sample.samples,pool.fetchval.return_value)
