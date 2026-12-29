"""Real PostgreSQL and handler tests, only in a dedicated restored QA database."""
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
import os
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(os.getenv("DB_NAME")!="imperia_utc_qa", reason="requires restored QA database")


@pytest.mark.asyncio
async def test_registration_charts(monkeypatch):
    from api.admin import dashboard as dash
    from core import db,config
    from stores import partner_store, master_proxies, users_store
    from fastapi.encoders import jsonable_encoder
    assert config.DB_NAME == "imperia_utc_qa"
    conn=await db.connect()
    assert await conn.fetchval("SELECT current_database()") == "imperia_utc_qa"

    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield conn

    state=SimpleNamespace(db=Pool())
    req=SimpleNamespace(query_params={},app=SimpleNamespace(state=state))
    monkeypatch.setattr(dash,"_is_authed",lambda r:True)
    now = datetime(2026,12,29,12,tzinfo=UTC)
    monkeypatch.setattr(dash,"utc_now",lambda:now)
    tx=conn.transaction()
    await tx.start()
    try:
        assert await conn.fetchval("SELECT count(*) FROM users")==0
        await conn.execute("SET LOCAL TIME ZONE 'America/New_York'")
        await conn.execute("""INSERT INTO users(user_id,created_at) VALUES
            (90001,'2026-12-26 22:30Z'),(90002,'2026-12-26 23:30Z'),
            (90003,'2026-12-27 10:30Z'),(90004,'2026-12-27 15:00Z')""")
        async def check(name, event_count, chart_count):
            req.query_params={"tz":name}
            events=await dash.api_events(req,"2026-12-27","2026-12-27","registration")
            charts=await dash.api_dashboard_charts(req)
            assert charts["status"]=="ok",charts.get("msg")
            assert charts["effective_tz"] == events["effective_tz"] == name
            assert len(charts["labels"])==30
            assert events["total"]==event_count
            assert all(i["ts"].endswith("+00:00") for i in events["items"])
            assert charts["registrations_by_day"][charts["labels"].index("2026-12-27")]==chart_count
        await check("UTC",2,2)
        await check("Europe/Moscow",4,4)
        await check("Asia/Almaty",4,4)
        await conn.execute("UPDATE users SET excluded_from_analytics=true WHERE user_id=90001")
        await check("Europe/Moscow",4,3)
        await conn.execute("UPDATE users SET is_deleted=true WHERE user_id=90001")
        await check("Europe/Moscow",3,3)
        await conn.execute("""UPDATE users SET is_deleted=false,excluded_from_analytics=false;
            UPDATE users SET created_at='2026-12-27 00:00:00Z' WHERE user_id=90001;
            UPDATE users SET created_at='2026-12-27 23:59:59.999999Z' WHERE user_id=90002;
            INSERT INTO users(user_id,created_at) VALUES(90005,'2026-12-28 00:00Z')""")
        await check("UTC",4,4)
        await check("Asia/Almaty",3,3)
        for func in (dash.api_dashboard,dash.api_dashboard_traffic_preferences):
            res=await func(req)
            assert res["status"]=="ok",res.get("msg")
        bad = await dash.api_events(req,"2026-12-28","2026-12-26","registration")
        assert bad["status"]=="error"
        traffic=await dash.api_traffic(req,scope="top",period="custom",
            custom_from="2026-12-27",custom_to="2026-12-27")
        assert traffic["since"]=="2026-12-26T19:00:00+00:00"
        assert traffic["until"]=="2026-12-27T19:00:00+00:00"
        await conn.execute("""INSERT INTO devices(id,user_id,created_at)
            VALUES('utc-device',90001,'2026-12-26 19:00:00.123456Z')""")
        await conn.execute("DELETE FROM devices WHERE id='utc-device'")
        value=await conn.fetchval("SELECT created_at FROM devices_history WHERE device_id='utc-device'")
        assert value==datetime(2026,12,26,19,0,0,123456,tzinfo=UTC)
        proxies=await master_proxies.overview(conn)
        for row in proxies:
            for field in ("checked","retry_at"):
                assert not row[field] or row[field].endswith("+00:00")
        await conn.execute("""INSERT INTO partner_earnings(partner_id,amount_rub,accrued_at)
            VALUES(90001,1,'2026-12-26 19:00Z'),(90001,1,'2026-12-27 19:00Z')""")
        hist=await partner_store.partner_history(conn,90001,
            date_from=datetime.fromisoformat(traffic["since"]), date_to=datetime.fromisoformat(traffic["until"]))
        assert len(hist["items"])==1
        assert hist["items"][0]["accrued_at"]==traffic["since"]
        for fn in (partner_store.partner_conversions,partner_store.partner_withdrawals_history):
            await fn(conn,90001,date_from=now-timedelta(days=4),date_to=now)
        detail=jsonable_encoder(await users_store.get_user_detail(conn,90001))
        assert detail["user"]["created"].endswith("+00:00")
    finally:
        await tx.rollback()
        await conn.close()
