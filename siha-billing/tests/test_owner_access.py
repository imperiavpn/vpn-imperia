"""Run with the isolated test profile, test Redis and no external network."""
import os
import secrets
import tempfile
import unittest
from unittest.mock import patch

import httpx


@unittest.skipUnless(os.environ.get("DB_NAME") == "imperia_owner_test", "isolated owner test only")
class OwnerTest(unittest.IsolatedAsyncioTestCase):
    async def test_owner(self):
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, IMPERIA_OWNER_DIR=work):
            from api.admin_app import app
            from core import config, owner, mail, services
            owner.initialize()
            ip = "109.172.47.69"
            entry = owner.launch(ip)
            base = "https://test.klac.website"
            headers = {"origin": base, "x-real-ip": ip}
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
            url = "/admin/api/system/owner"
            secret = secrets.token_hex(18)
            async with httpx.AsyncClient(base_url=base, transport=transport, headers=headers) as c:
                async def post(path, expected=200, **kw):
                    r = await c.post(path, json=kw)
                    self.assertEqual(r.status_code, expected, path)
                    return r.json()

                self.assertEqual((await c.get(url)).status_code, 401)
                self.assertEqual((await c.get("/admin/login", headers={"x-real-ip":"192.0.2.10"})).status_code,403)
                self.assertEqual((await c.post("/admin/login",headers={"origin":"https://example.invalid"},json={})).status_code,403)
                self.assertEqual((await post("/admin/login",password=entry["password"]))["next"], "setup")
                await post("/admin/login",403,password=entry["password"])
                self.assertEqual((await c.get(url)).status_code,401)
                await post("/admin/setup",400,password="short",confirm="short")
                await post("/admin/setup",password=secret,confirm=secret)
                await post("/admin/setup",403,password=secret,confirm=secret)
                self.assertEqual(owner.launch(ip)["password"],"")
                self.assertEqual((await c.get(url)).json()["networks"],[ip+"/32"])
                await post(url,400,action="remove",network=ip)
                await post(url,400,action="add",network="0.0.0.0/0")
                for net in ("192.0.2.0/24","2001:db8::/64","2001:db8:1::1"):
                    await post(url,action="add",network=net)
                    await post(url,400,action="add",network=net)
                    await post(url,action="remove",network=net)
                await post(url,400,action="email-start",email="owner@example.invalid")
                key = secrets.token_hex(20)
                service=dict(action="service",kind="resend")
                await post(url,**service,op="save",values={"SMTP_FROM":"x@example.invalid","RESEND_API_KEY":key})
                self.assertFalse(config.RESEND_API_KEY)
                await post(url,**service,op="enable")
                self.assertTrue(config.RESEND_API_KEY==key)
                await post(url,**service,op="save",values={"SMTP_FROM":"new@example.invalid","RESEND_API_KEY":""})
                self.assertTrue(config.RESEND_API_KEY==key)
                self.assertTrue(key not in (await c.get(url)).text)
                with owner.db() as db:
                    self.assertTrue(key.encode() not in db.execute("select data from integrations").fetchone()[0])
                codes=[]
                async def fake(to,code,addr):
                    codes.append(code)
                with patch.object(mail,"send_admin_login_code",fake):
                    await post(url,action="email-start",email="owner@example.invalid")
                    await post(url,action="email-enable",email="owner@example.invalid",code=codes[-1])
                    await post(url,400,**service,op="disable")
                    session=c.cookies.get("siha_admin")
                    await c.get("/admin/logout")
                    self.assertEqual((await c.get(url,headers={"cookie":"siha_admin="+session})).status_code,401)
                    self.assertEqual((await post("/admin/login",password=secret))["next"],"verify")
                    self.assertEqual((await c.get(url)).status_code,401)
                    await post("/admin/verify-code",code=codes[-1])
                    await post(url,action="email-disable")
                await post(url,**service,op="disable")
                await post(url,**service,op="delete")
                self.assertFalse(config.RESEND_API_KEY)
                self.assertEqual((await c.get(url)).json()["services"],[])
                for kind, (_, fields) in services.CATALOG.items():
                    if kind in ("git","cloudflare","install-log","install-proxy"):  # dedicated adapter tests
                        continue
                    values = {k:secrets.token_hex(18) for k in fields}
                    demo = {"GOOGLE_CLIENT_ID":"123-test.apps.googleusercontent.com","SMTP_FROM":"demo@example.invalid","SMTP_PORT":"587","SMTP_HOST":"smtp.example.invalid",
                            "BOT_USERNAME":"test_my_vpnbot","SUPPORT_BOT_USERNAME":"test_my_supportbot",
                            "SUPPORT_FORUM_CHAT_ID":"-10012345"}
                    for field in fields:
                        if field in demo:
                            values[field] = demo[field]
                        if field.endswith("BOT_TOKEN"):
                            values[field] = "0:" + secrets.token_hex(18)
                    service = dict(action="service",kind=kind)
                    await post(url,**service,op="save",values=values)
                    await post(url,**service,op="enable")
                    for field in fields:
                        self.assertTrue(str(getattr(config,field))==values[field])
                    await post(url,**service,op="disable")
                    await post(url,**service,op="delete")
                await post(url,action="service",kind="custom",op="save",values={
                    "name":"Test","endpoint":"https://qa.example.invalid","token":key})
                profile=(await c.get(url)).json()["services"][0]
                self.assertNotIn("token",profile["values"])
                self.assertIsNone(services.custom_profile(profile["kind"]))
                await post(url,action="service",kind=profile["kind"],op="enable")
                self.assertTrue(services.custom_profile(profile["kind"])["token"]==key)
                await post(url,action="service",kind=profile["kind"],op="delete")

    async def test_google_write_only_and_runtime_rotation(self):
        from core import owner, services, runtime_services as runtime
        from stores import google_oidc
        from core import config
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, IMPERIA_OWNER_DIR=work):
            owner.initialize()
            cid = "123-test.apps.googleusercontent.com"
            key = secrets.token_urlsafe(27)
            def change(op, **fields):
                with owner.db(True) as c:
                    services.update(c, "google", op, fields)
            change("save", GOOGLE_CLIENT_ID=cid, GOOGLE_CLIENT_SECRET=key)
            self.assertNotIn("google",runtime.load_profiles({}))
            change("enable")
            with owner.db() as c:
                item = services.public(c)[0]
                self.assertEqual(item["values"],{})
                self.assertTrue(all(item["secrets"].values()))
                raw = c.execute("SELECT data FROM integrations WHERE kind='google'").fetchone()[0]
                self.assertNotIn(key.encode(),raw)
                self.assertNotIn(cid.encode(),raw)
            first = runtime.load_profiles({})
            with patch.object(google_oidc,"current",return_value=(cid,key)), patch.object(config,"CABINET_BASE_URL","https://test.klac.website"):
                self.assertTrue(google_oidc.enabled())
                self.assertEqual(google_oidc.redirect(),"https://test.klac.website/google/callback")
            new = secrets.token_urlsafe(27)
            change("save", GOOGLE_CLIENT_SECRET=new)
            second = runtime.load_profiles(first)
            self.assertEqual(second["google"]["values"]["GOOGLE_CLIENT_ID"],cid)
            self.assertEqual(second["google"]["values"]["GOOGLE_CLIENT_SECRET"],new)
            change("disable")
            self.assertNotIn("google",runtime.load_profiles(second))

    async def test_session_binding_and_first_ip_only(self):
        import sqlite3
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, IMPERIA_OWNER_DIR=work):

            # Upgrade an installation with an active session created before agent binding.
            with sqlite3.connect(Path(work) / "owner.sqlite3") as old:
                old.execute("CREATE TABLE tickets(key TEXT PRIMARY KEY,purpose TEXT,ip TEXT,expires INTEGER)")
                old.execute("INSERT INTO tickets VALUES('legacy','session','192.0.2.1',4102444800)")
            old.close()
            from api.admin_app import app
            from core import owner, ratelimit
            owner.initialize()
            with owner.db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 0)

            first = "109.172.47.69"
            origin = "https://test.klac.website"
            agent = "Test browser A"
            entry = owner.launch(first)
            password = secrets.token_hex(18)
            api = "/admin/api/system/owner"
            headers = {"origin": origin, "x-real-ip": first, "user-agent": agent}
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
            with (patch.object(ratelimit, "check", AsyncMock(return_value=SimpleNamespace(allowed=True))),
                  patch.object(ratelimit, "reward", AsyncMock())):
                async with httpx.AsyncClient(base_url=origin, transport=transport, headers=headers) as client:
                    async def login(pw):
                        result = await client.post("/admin/login", json={"password": pw})
                        self.assertEqual(result.status_code, 200)

                    async def revoked(changes, expected):
                        cookie = "; ".join(f"{key}={value}" for key, value in client.cookies.items())
                        result = await client.get(api, headers=changes)
                        self.assertEqual(result.status_code, expected)
                        self.assertEqual(result.headers.get("X-Imperia-Reauth"), "1")
                        self.assertNotIn("siha_admin", client.cookies)
                        retry = await client.get(api, headers={"cookie": cookie})
                        self.assertEqual(retry.status_code, 401)

                    await login(entry["password"])
                    self.assertEqual((await client.post("/admin/setup", json={
                        "password": password, "confirm": password})).status_code, 200)
                    self.assertEqual((await client.get(api)).json()["networks"], [first + "/32"])
                    owner.initialize()
                    await revoked({"user-agent": "Test browser B"}, 401)
                    await login(password)
                    await revoked({"x-real-ip": "192.0.2.3"}, 403)
                    with self.assertRaises(PermissionError):
                        owner.launch("109.172.47.70")
                    await login(password)
                    self.assertEqual((await client.get(api)).json()["networks"], [first + "/32"])
                    allowed = "192.0.2.0/24"
                    self.assertEqual((await client.post(api, json={"action": "add", "network": allowed})).status_code, 200)
                    await revoked({"x-real-ip": "192.0.2.4"}, 401)
                    client.headers["x-real-ip"] = "192.0.2.4"
                    await login(password)
                    self.assertEqual((await client.get(api)).json()["networks"], [first + "/32", allowed])
                    await revoked({"x-real-ip": "192.0.2.5"}, 401)
                    await login(password)
                    await revoked({"user-agent": ""}, 403)
                    client.headers["x-real-ip"] = "127.0.0.1"
                    link = owner.launch(first)
                    self.assertFalse(link["password"])
                    r = await client.post("/admin/bridge", headers={"x-owner-link": link["link"]})
                    self.assertEqual(r.status_code, 200)
                    await login(password)
                    self.assertEqual((await client.get(api)).json()["ip"], first)
                    await revoked({"user-agent": "Test browser B"}, 401)
                    await login(password)
                    self.assertEqual((await client.get(api)).json()["networks"], [first + "/32", allowed])

    async def test_ssh_entry_single_use_and_expiry(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, IMPERIA_OWNER_DIR=work):
            from api.admin_app import app
            from core import owner, ratelimit, security_utils
            owner.initialize()
            ip, other = "45.39.84.155", "109.172.47.69"
            with self.assertRaises(PermissionError):
                owner.issue_entry(ip)
            password = secrets.token_hex(18)
            with owner.db(True) as db:
                db.execute("UPDATE owner SET hash=?", (security_utils.admin_password_to_hash(password),))
                db.execute("INSERT INTO networks VALUES(?)", (other + "/32",))
                db.execute("INSERT INTO networks VALUES('192.0.2.0/24')")
                owner.issue(db, "session", other, 900, agent="test")
            first = owner.issue_entry(ip)
            with owner.db() as db:
                self.assertEqual(owner.networks(db), [ip + "/32"])
                records = db.execute("SELECT key,purpose FROM tickets").fetchall()
                self.assertEqual(len(records), 1)
                self.assertEqual(records[0]["key"], owner.digest(first["code"][len(owner.ENTRY_PREFIX):]))
                self.assertEqual(records[0]["purpose"], "ssh_entry")
            self.assertFalse(owner.consume_entry(other, first["code"]))
            second = owner.issue_entry(ip)
            self.assertFalse(owner.consume_entry(ip, first["code"]))
            with patch.object(owner.time, "time", return_value=second["expires"]):
                self.assertFalse(owner.consume_entry(ip, second["code"]))
            race = owner.issue_entry(ip)
            attempts = await asyncio.gather(*(asyncio.to_thread(owner.consume_entry, ip, race["code"])
                                              for _ in range(5)))
            self.assertEqual(sum(attempts), 1)
            base = "https://test.klac.website"
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
            headers = {"origin": base, "x-real-ip": ip, "user-agent": "Owner test"}
            check = AsyncMock(return_value=SimpleNamespace(allowed=True))
            with (patch.object(ratelimit, "check", check), patch.object(ratelimit, "reward", AsyncMock()),
                  patch.object(ratelimit, "penalty", AsyncMock()) as penalty):
                async with httpx.AsyncClient(base_url=base, transport=transport, headers=headers) as client:
                    async def submit(value, **extra):
                        return await client.post("/admin/login", json={"password": value}, headers=extra)

                    entry = owner.issue_entry(ip)
                    code = entry["code"]
                    self.assertLessEqual(entry["expires"] - owner.time.time(), 300)
                    self.assertGreater(entry["expires"] - owner.time.time(), 295)
                    self.assertEqual((await submit(code, origin="https://invalid.example")).status_code, 403)
                    check.return_value = SimpleNamespace(allowed=False, retry_after=60)
                    self.assertEqual((await submit(code)).status_code, 429)
                    check.return_value = SimpleNamespace(allowed=True)
                    self.assertEqual((await submit(code)).status_code, 200)
                    self.assertIn("siha_admin", client.cookies)
                    self.assertEqual((await client.get("/admin")).status_code, 200)
                    await client.get("/admin/logout")
                    self.assertEqual((await submit(code)).status_code, 403)
                    penalty.assert_awaited_once()
                    self.assertNotIn("siha_admin", client.cookies)
                    expired = owner.issue_entry(ip)
                    with owner.db(True) as db:
                        db.execute("UPDATE tickets SET expires=expires-301 WHERE purpose='ssh_entry'")
                    self.assertEqual((await submit(expired["code"])).status_code, 403)
                    self.assertEqual((await submit(password)).status_code, 200)
                    await client.get("/admin/logout")
                    with owner.db(True) as db:
                        db.execute("UPDATE owner SET email='owner@example.invalid'")
                    with patch("api.admin.auth.send_code", AsyncMock(return_value={"next":"verify"})) as challenge:
                        self.assertEqual((await submit(owner.issue_entry(ip)["code"])).json()["next"], "verify")
                        challenge.assert_awaited_once()
                        self.assertNotIn("siha_admin", client.cookies)


class AdminEntryScriptTest(unittest.TestCase):
    def test_address(self):
        from scripts import imperia_admin_entry as entry
        with patch.dict(os.environ, SSH_CLIENT="45.39.84.155 1234 2922"):
            self.assertEqual(entry.address(), "45.39.84.155")
            self.assertEqual(entry.address("109.172.47.69"), "109.172.47.69")
            for bad in ("0.0.0.0/0", "127.0.0.1", "10.0.0.1", "224.1.2.3", "::1", "1.1.1.1; deny all;"):
                with self.assertRaises(ValueError):
                    entry.address(bad)

    @unittest.skipUnless(os.name == "posix", "nginx helper targets Linux")
    def test_nginx_failure_restores_old_acl(self):
        from pathlib import Path
        from scripts import imperia_admin_entry as entry
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            acl, old, conf = root/"acl", root/"old", root/"snippet"
            conf.write_text(f"include {acl};\n")
            original = b"allow 192.0.2.0/24;\ndeny all;\n"
            acl.write_bytes(original)
            acl.chmod(0o600)
            with (patch.object(entry, "ACL", acl), patch.object(entry, "PREVIOUS", old),
                  patch.object(entry, "SNIPPET", conf),
                  patch.object(entry, "reload_nginx", side_effect=[RuntimeError(), None]) as reload,
                  patch.object(entry, "issue") as issue):
                with self.assertRaises(RuntimeError):
                    entry.update("45.39.84.155")
                self.assertEqual(acl.read_bytes(), original)
                self.assertEqual(old.read_bytes(), original)
                self.assertEqual(reload.call_count, 2)
                issue.assert_not_called()
