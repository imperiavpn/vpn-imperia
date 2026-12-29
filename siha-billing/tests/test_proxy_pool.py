"""Run against disposable schemas in the isolated test database only."""
import asyncio
import os
import secrets
from unittest.mock import patch
import asyncpg
import pytest
from core import db, service_routes
from stores import master_proxies as reg, proxy_pool as pp

pytestmark = pytest.mark.skipif(os.getenv("DB_NAME")!="imperia_presets_test",reason="isolated PostgreSQL only")


@pytest.mark.asyncio
@pytest.mark.parametrize("count",[0,1,3])
async def test_proxy_lifecycle(count):
    schema = "proxy_test_"+secrets.token_hex(8)
    conn = await db.connect()
    assert await conn.fetchval("SELECT current_database()")=="imperia_presets_test"
    await conn.execute(f"CREATE SCHEMA {schema}")
    pool = None
    try:
        async def open_pool():
            return await asyncpg.create_pool(user=db.config.DB_USER,database="imperia_presets_test",
                host=db.config.DB_HOST,port=db.config.DB_PORT,password=db.config.DB_PASS,
                server_settings={"search_path":schema},min_size=1,max_size=5)
        pool = await open_pool()
        await pool.execute("""CREATE TABLE servers(id serial primary key,host text,client_host text,
            name text,is_active boolean default true,is_origin boolean default false);
            CREATE TABLE node_install(id bigint,ip inet,finished boolean,proxy_used boolean);
            CREATE TABLE node_install_stage(install_id bigint,stage text);
            CREATE TABLE audit_log(who text,action text,target text,details jsonb);"""+reg.SCHEMA)
        await pool.execute(reg.SCHEMA)
        for sid in range(1,count+1):
            await pool.execute(f"""INSERT INTO servers(host,client_host,name)
                VALUES('192.0.2.{sid}','n{sid}.test','test');
                INSERT INTO node_install VALUES({sid},'192.0.2.{sid}',true,true);
                INSERT INTO node_install_stage VALUES({sid},'proxy');""")
        errors = {}
        async def probe(row):
            return errors.get(row["server_id"]),12
        async def selected():
            row = await reg.active(pool)
            return row["server_id"] if row else None

        with patch.object(pp,"probe",probe),patch.object(service_routes,"revision",return_value="rev"):
            await pp.run_checks(pool)
            assert await selected()==(1 if count else None)
            await pool.execute("DELETE FROM node_install_stage")
            await pool.close()
            pool = await open_pool()
            await pp.run_checks(pool)
            assert await selected()==(1 if count else None)
            if not count:
                assert await pool.fetchval("SELECT count(*) FROM audit_log WHERE action='proxy_pool.exhausted'")==1
                return
            state = await reg.active(pool)
            node = service_routes.Endpoint(1,state["generation"],"n1.test","192.0.2.1","u","hidden")
            errors[1]="timeout"
            await asyncio.gather(*(pp.run_checks(pool,1,force=True,failure=node) for i in range(20)))
            assert await pool.fetchval("SELECT fail_count FROM master_proxy_nodes WHERE server_id=1")==1
            assert await selected()==(2 if count>1 else None)
            assert await pool.fetchval("SELECT count(*) FROM audit_log WHERE action IN ('proxy_pool.failover','proxy_pool.exhausted')")==1
            errors.clear()
            await pp.run_checks(pool,1,force=True)
            assert await selected()==(2 if count>1 else 1)
            await pp.run_checks(pool,1,force=True,manual=True)
            assert await selected()==1
            await pool.execute("UPDATE servers SET is_active=false WHERE id=1")
            await pp.run_checks(pool)
            assert await selected()==(2 if count>1 else None)
            if count>1:
                await pool.execute("DELETE FROM servers WHERE id=2")
                await pp.run_checks(pool)
                assert await selected()==3
                errors[3]="auth"
                await pp.run_checks(pool,force=True)
                assert await selected() is None
                assert await pool.fetchval("SELECT count(*) FROM audit_log WHERE action='proxy_pool.auth_failed'")==1
            assert "hidden" not in str(await reg.overview(pool))
            assert "hidden" not in str(await pool.fetch("SELECT details FROM audit_log"))
    finally:
        if pool:
            await pool.close()
        await conn.execute(f"DROP SCHEMA {schema} CASCADE")
        await conn.close()
