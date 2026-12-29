"""Only an isolated QA database can exercise DDL and transaction rollback."""
import os
import pytest


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("DB_NAME")!="imperia_utc_fresh",reason="requires clean QA schema")
async def test_migration_transaction():
    from core import db,config
    from scripts.migrate import migrate_utc, UTC_COLUMNS
    assert config.DB_NAME=="imperia_utc_fresh"
    c=await db.connect()
    assert await c.fetchval("SELECT current_database()")=="imperia_utc_fresh"
    assert sum(map(len,UTC_COLUMNS.values()))==60
    tx=c.transaction()
    await tx.start()
    try:
        await c.execute("""SET LOCAL TIME ZONE 'Asia/Almaty';
            ALTER TABLE users ALTER COLUMN created_at TYPE timestamp USING created_at AT TIME ZONE 'UTC';
            INSERT INTO users(user_id,created_at) VALUES (812345,'2026-12-27 21:00:00.123456'),(812346,NULL)""")
        try:
            async with c.transaction():
                assert await migrate_utc(c)==1
                raise RuntimeError("Verify rollback")
        except RuntimeError as err:
            assert str(err)=="Verify rollback"
        assert await c.fetchval("SELECT pg_typeof(created_at)::text FROM users LIMIT 1")=="timestamp without time zone"
        assert await migrate_utc(c)==1
        assert await migrate_utc(c)==0
        stamp=await c.fetchval("SELECT created_at FROM users WHERE user_id=812345")
        assert stamp.isoformat()=="2026-12-27T21:00:00.123456+00:00"
        assert await c.fetchval("SELECT created_at FROM users WHERE user_id=812346") is None
        assert await c.fetchval("SHOW TimeZone")=="Asia/Almaty"
        assert await c.fetchval("""SELECT count(*) FROM information_schema.columns
            WHERE table_schema='public' AND data_type='timestamp without time zone'""")==0
    finally:
        await tx.rollback()
        await c.close()
