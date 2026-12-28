import json
import os
import secrets
import unittest
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

from cryptography.fernet import Fernet
from core import crypto
from stores import node_enroll, panel_access


class PanelAccess(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.body = dict(mode="new", host="8.8.8.8", port=443, client_host="lv1.example.invalid",
                         base_path="/panel/", login="admin-test", api_token="test",
                         panel_password='f1:! " ' + secrets.token_urlsafe())

    def test_strict_encryption(self):
        ok, _, data = node_enroll.parse_enroll_exit(self.body)
        self.assertTrue(ok)
        with patch.object(crypto, "_get_fernet", return_value=None):
            with self.assertRaises(RuntimeError):
                panel_access.prepare(data)
        for bad in (None, "", "x\n", "a"*1025):
            self.assertFalse(node_enroll.parse_enroll_exit(dict(self.body,panel_password=bad))[0])
        with self.assertRaises(ValueError):
            panel_access.prepare(dict(data,client_host="example.invalid@bad.invalid"))

    @unittest.skipUnless(os.getenv("DB_NAME")=="imperia_presets_test", "isolated PG only")
    async def test_panel_access(self):
        from api import node_install as ni
        from api.admin import servers
        async with ni.lifespan(ni.app), ni.app.state.db.acquire() as conn, conn.transaction():
            self.assertEqual(await conn.fetchval("SELECT current_database()"), "imperia_presets_test")
            await conn.execute("CREATE TEMP TABLE servers(id integer PRIMARY KEY,host text,base_path text,name text)")
            await conn.execute("INSERT INTO servers VALUES(2,'8.8.8.8','panel','Riga-Test')")
            schema = panel_access.SCHEMA.replace("CREATE TABLE", "CREATE TEMP TABLE")
            await conn.execute(schema)
            await conn.execute(schema)
            request = SimpleNamespace(state=SimpleNamespace(owner_authenticated=False),
                                      headers={"origin":"https://"+servers.node_cfg.MAIN_DOMAIN})
            self.assertEqual((await servers.api_panel_password(2,request)).status_code,401)
            self.assertEqual((await servers.api_panel_access(2,request)).status_code,401)
            request.state.owner_authenticated=True
            with patch.object(crypto,"_fernet",Fernet(Fernet.generate_key())):
                for mode in ("new","edit"):
                    self.body.update(mode=mode,card_id=2,panel_password=secrets.token_urlsafe())
                    if mode=="edit":
                        self.body.update(login="new-login",base_path="/fresh/")
                        await conn.execute("UPDATE servers SET base_path='fresh'")
                    ok, _, data = node_enroll.parse_enroll_exit(self.body)
                    self.assertTrue(ok)
                    await panel_access.save(conn,2,panel_access.prepare(data))
                    raw=await conn.fetchval("SELECT secret FROM server_panel_access")
                    self.assertTrue(raw.startswith("f1:"))
                    self.assertNotIn(data["panel_password"],raw)
                    self.assertEqual(await panel_access.metadata(conn),{
                        2:dict(login=self.body["login"],url="https://lv1.example.invalid"+self.body["base_path"])})
                    from contextlib import asynccontextmanager
                    @asynccontextmanager
                    async def acquire():
                        yield conn
                    request.app=SimpleNamespace(state=SimpleNamespace(db=SimpleNamespace(acquire=acquire)))
                    with patch.object(servers.server_store,"list_servers",AsyncMock(return_value=[{"id":2}])):
                        listing=await servers.api_servers(request)
                        self.assertNotIn(data["panel_password"],json.dumps(listing))
                        self.assertNotIn(raw,json.dumps(listing))
                    meta=await servers.api_panel_access(2,request)
                    self.assertEqual(meta.headers["cache-control"],"no-store")
                    access=json.loads(meta.body)
                    self.assertEqual(access["url"],"https://lv1.example.invalid"+self.body["base_path"])
                    self.assertEqual(access["login"],self.body["login"])
                    self.assertNotIn("password",access)
                    request.headers["x-panel-revision"]="stale"
                    self.assertEqual((await servers.api_panel_password(2,request)).status_code,404)
                    request.headers["x-panel-revision"]=access["revision"]
                    response=await servers.api_panel_password(2,request)
                    self.assertEqual(response.headers["cache-control"],"no-store")
                    self.assertTrue(json.loads(response.body)["password"]==data["panel_password"])
                request.headers={}
                self.assertEqual((await servers.api_panel_password(2,request)).status_code,403)
                await conn.execute("UPDATE servers SET base_path='changed'")
                self.assertIsNone(await panel_access.reveal(conn,2))
                await conn.execute("DELETE FROM servers WHERE id=2")
                self.assertFalse(await conn.fetchval("SELECT count(*) FROM server_panel_access"))
