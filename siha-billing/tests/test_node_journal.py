"""Journal queries run on temporary tables in the isolated PostgreSQL test DB."""
import json
import os
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from api import node_install
from api.admin import node_presets as routes
from stores import node_presets as np


@unittest.skipUnless(os.getenv("DB_NAME") == "imperia_presets_test", "isolated PG only")
class JournalTests(unittest.IsolatedAsyncioTestCase):
    async def test_authenticated_diagnostics_and_terminal_state(self):
        import secrets
        import tempfile
        from pathlib import Path
        from core import owner
        from stores import node_tokens

        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, APPAZ_DEPLOY_DIR=root), \
                patch.object(node_tokens,"get_password_hash", AsyncMock(return_value=None)):
            token = secrets.token_hex(16)
            (Path(root)/token).mkdir()
            (Path(root)/token/"bootstrap.sh").touch()
            async with node_install.lifespan(node_install.app), node_install.app.state.db.acquire() as c:
                await c.execute(np.SCHEMA.replace("CREATE TABLE", "CREATE TEMP TABLE"))
                ip = "8.8.8.8"
                async def start():
                    sid = secrets.token_urlsafe(32)
                    await c.execute("""INSERT INTO node_install(token_hash,session_hash,ip,expires,settings)
                        VALUES($1,$2,$3,now()+interval '1 hour',$4::jsonb)""",
                        owner.digest(token), owner.digest(sid), ip, json.dumps(np.DEFAULT))
                    return sid

                async def call(op="event", **fields):
                    return await node_install.dispatch(c, op, dict(token=token,session=session,**fields), ip)

                async def latest():
                    return (await np.journal(c))["installs"][0]

                session = await start()
                await call(event="start",role="bek")
                self.assertEqual((await latest())["status"],"running")
                await call("finish")
                self.assertEqual((await latest())["status"],"done")
                session = await start()
                await call(event="start",role="bek")
                sensitive = "Authorization: Bearer token-SECRET password=SECRET XUI_PASSWORD=SECRET " \
                            "3proxy://user:SECRET@host -----BEGIN PRIVATE KEY----- SECRET"
                event = dict(event="diagnostic",uid=secrets.token_hex(16),level="warning",role="bek",
                             phase="egress",reason="egress_exit",rc=1,setup=True,details=sensitive,stderr=sensitive)
                for key in ("role","reason","phase","uid","rc","level","template","http","line"):
                    with self.assertRaises((PermissionError,ValueError)):
                        await call(**{**event,key:sensitive})
                await call(**event)
                await call(**event)  # Retries are idempotent.
                await call("finish")
                result = await latest()
                self.assertEqual((result["status"],result["role"],result["warnings"],result["errors"]),
                                 ("warning","bek",1,0))
                step=result["stages"][1]
                self.assertEqual(step["level"],"warning")
                self.assertTrue(step["time"])
                for fragment in ("EXIT","setup-egress.sh","rc=1","systemctl status imperia-master-routes"):
                    self.assertIn(fragment,step["details"])
                self.assertNotIn("SECRET",json.dumps(result))
                self.assertNotIn("SECRET",str(await c.fetch("SELECT * FROM node_install_stage")))
                session = await start()
                for tid in (7,9):
                    await call(**{**event,"uid":secrets.token_hex(16),"role":"exit","phase":"templates",
                                  "reason":"tpl_api","template":tid,"http":409})
                self.assertEqual((await latest())["warnings"],2)
                with self.assertRaises(ValueError):
                    await np.clear_journal(c,dict(confirm=True,scope="one",id=(await latest())["id"]))
                await call(**{**event,"uid":secrets.token_hex(16),"role":"exit","phase":"ssl","reason":"acme",
                              "level":"error","rc":7})
                failed=await latest()
                self.assertEqual((failed["status"],failed["errors"],failed["finished"]),("error",1,False))
                self.assertIn("rc=7",failed["stages"][-1]["details"])
                with self.assertRaises(PermissionError):
                    await call("finish")
                await np.clear_journal(c,dict(confirm=True,scope="one",id=failed["id"]))
                self.assertEqual((await latest())["status"],"warning")
                session = await start()
                await c.execute("UPDATE node_install SET expires=now() WHERE NOT finished")
                self.assertEqual((await latest())["status"],"expired")

    async def test_pagination_and_cleanup(self):
        async with node_install.lifespan(node_install.app), node_install.app.state.db.acquire() as c:
            self.assertEqual(await c.fetchval("SELECT current_database()"), "imperia_presets_test")
            await c.execute(np.SCHEMA.replace("CREATE TABLE", "CREATE TEMP TABLE"))
            self.assertTrue(await c.fetchval(
                "SELECT 'node_install'::regclass='pg_temp.node_install'::regclass"))
            await c.execute(np.JOURNAL_SCHEMA)
            await c.execute("""
                INSERT INTO node_install(id,token_hash,session_hash,created,expires,finished,events)
                SELECT i,'hidden','secret-'||i,now()-i*interval '1 day',
                       CASE WHEN i=52 THEN now()+interval '1 hour' ELSE now()-interval '1 hour' END,
                       i<51, ARRAY['relay','start','direct-exit'] FROM generate_series(1,52) i;
                INSERT INTO node_install(id,token_hash,expires) VALUES (53,'code-only',now()+interval '2 hours');
                INSERT INTO node_dns(install_id,fqdn,zone_id,flag_id,state)
                    VALUES (50,'lv1.example.invalid','zone',1,'finished');
                INSERT INTO node_install_stage(install_id,stage,role)
                    SELECT id,'start','exit' FROM node_install WHERE id<=52;
                INSERT INTO node_install_stage(install_id,stage,role,received_at,recovered)
                    VALUES (50,'dns','exit',NULL,true);
                UPDATE node_install SET events=ARRAY['start','ssh','direct-exit'] WHERE id=50;
            """)
            @asynccontextmanager
            async def acquire():
                yield c
            request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=SimpleNamespace(acquire=acquire))),
                                      state=SimpleNamespace(owner_authenticated=True), method="POST",
                                      headers={"content-type":"application/json"})
            async def call(**data):
                request.json = AsyncMock(return_value=data)
                return await routes.manage(request)

            first = await call(op="journal")
            self.assertEqual((first["total"],first["pages"],first["size"]), (52,3,20))
            self.assertEqual([x["id"] for x in first["installs"]],list(range(52,32,-1)))
            self.assertNotIn("secret-",json.dumps(first))
            self.assertNotIn("direct-exit",json.dumps(first))
            self.assertEqual([x["label"] for x in first["installs"][2]["stages"]],
                             [np.EVENTS[x] for x in ("start","ssh","dns","done")])
            self.assertTrue(first["installs"][2]["stages"][2]["recovered"])
            self.assertIsNone(first["installs"][2]["stages"][2]["time"])
            for size in (20,30,50):
                last = await call(op="journal",size=size,page=999)
                self.assertEqual(last["page"],last["pages"])
                self.assertEqual(len(last["installs"]),52%size)
                self.assertEqual(last["installs"][-1]["id"],1)
            for params in (dict(page=0),dict(page=True),dict(size=999),dict(size=20.0)):
                self.assertEqual((await call(op="journal",**params)).status_code,400)

            request.state.owner_authenticated=False
            self.assertEqual((await call(op="journal-clear",scope="all",confirm=True)).status_code,401)
            request.state.owner_authenticated=True
            for params in (dict(scope="one",id=52,confirm=True),dict(scope="one",id=True,confirm=True),
                           dict(scope="older",days=0,confirm=True),dict(scope="all"),
                           dict(scope="all",confirm="true"),dict(scope="other",confirm=True)):
                self.assertEqual((await call(op="journal-clear",**params)).status_code,400)
            with patch.object(routes.audit_log,"log_action",AsyncMock()):
                self.assertEqual(await call(op="journal-clear",scope="one",id=50,confirm=True),{"deleted":1})
                self.assertEqual(await c.fetchval("SELECT state FROM node_dns WHERE install_id=50"),"finished")
                self.assertFalse(await c.fetchval("SELECT count(*) FROM node_install_stage WHERE install_id=50"))
                self.assertEqual(await c.fetchval("SELECT events FROM node_install WHERE id=50"),["direct-exit"])
                self.assertEqual(await call(op="journal-clear",scope="older",days=41,confirm=True),{"deleted":10})
                after=await call(op="journal",page=3)
                self.assertEqual((after["total"],after["page"]), (41,3))
                self.assertEqual(await call(op="journal-clear",scope="all",confirm=True),{"deleted":40})
                remaining=await call(op="journal",page=3)
                self.assertEqual((remaining["total"],remaining["page"]), (1,1))
                self.assertEqual(remaining["installs"][0]["id"],52)
                self.assertEqual(await c.fetchval("SELECT count(*) FROM node_install_stage"),1)
                self.assertEqual(await c.fetchval("SELECT count(*) FROM node_install"),53)
                self.assertFalse(await c.fetchval("SELECT journal_cleared FROM node_install WHERE id=53"))
                await c.execute("UPDATE node_install SET finished=true WHERE id=52")
                self.assertEqual(await call(op="journal-clear",scope="all",confirm=True),{"deleted":1})
                empty=await call(op="journal")
                self.assertEqual((empty["installs"],empty["total"],empty["pages"]),([],0,1))
