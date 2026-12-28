import asyncio
import base64
import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from core import owner, services
from core.node_cloudflare import Cloudflare
from api import node_install as ni
from stores import node_presets as np


class Presets(unittest.IsolatedAsyncioTestCase):
    def test_master_loopback(self):
        from stores import node_orchestrator as no
        with patch.object(no.config,"EDGE_MASTER_ADDR","master.example.invalid"), \
             patch.object(no.config,"EDGE_MASTER_IPS","8.8.8.8, 127.0.0.1"), \
             patch.object(no.socket,"getaddrinfo",return_value=[(2,1,6,"",("127.0.0.1",0))]):
            self.assertEqual(no._master_ips(),["8.8.8.8"])
            self.assertIn("master.example.invalid",no._master_hosts())

    def test_rules(self):
        for rule in ("allow 22/tcp; true", "allow 8888/tcp", "deny 80/tcp", "allow 2500:3200/tcp",
                     "allow 0/tcp", "allow 65536/udp", "limit 33:35/tcp", "allow $(id)/tcp"):
            with self.assertRaises(ValueError):
                np.rules(np.COMMON+"\n"+rule,2922)
        self.assertIn(["limit","2922/tcp"],np.rules(np.DEFAULT["exit"],2922))
        with self.assertRaises(ValueError):
            np.validate(dict(np.DEFAULT,extra=["0.0.0.0/0"]))

    def test_subscription(self):
        default=np.validate(np.DEFAULT.copy())
        self.assertEqual((default["subPort"],default["subUpdates"],default["subRateLimit"]),(2096,12,60))
        self.assertEqual({k for k,v in np.SUBSCRIPTION.items() if v is True},
                         {"subEnable","subJsonEnable","subEncrypt"})
        for key in ("subPath","subJsonPath","subJsonMux","subJsonFinalMask","subJsonRules"):
            with self.assertRaises(ValueError):
                np.validate(dict(default,**{key:"custom"}))
        for key, bad in [("subPort",2922),("subPort",65536),("subRateLimit",0),("subRateLimit",1001),
                         ("subUpdates",False),("subDomain","https://invalid"),("subJsonRoutingRules","{"),
                         ("subJsonDns","true"),("subJsonDns","[NaN]"),("subSupportUrl","javascript:test")]:
            with self.assertRaises(ValueError):
                np.validate(dict(default,**{key:bad}))
        data=np.validate(dict(default,subJsonDns='[ "test" ]',subJsonRoutingRules='{"rules":[]}',
                              subSupportUrl="https://example.invalid/",subRateLimitEnable=True))
        self.assertEqual(data["subJsonDns"],'["test"]')

    async def test_probe(self):
        data = {"CF_ACCOUNT_ID":"b"*32, "CF_INSTALL_TOKEN":secrets.token_urlsafe()}
        for fail in ("zones","records","missing","none"):
            def handler(r):
                self.assertEqual((r.method,r.url.host),("GET","api.cloudflare.com"))
                zone = r.url.path.endswith("/zones")
                if fail == ("zones" if zone else "records"):
                    return httpx.Response(403,json={"success":False,"errors":[data]})
                return httpx.Response(200,json={"success":True,"result":[
                    dict(account=dict(id="b"*32),id="a"*32,name="example.invalid",status="active",
                         permissions=["#dns_records:read"] if fail=="missing" else ["#zone:read","#dns_records:read"])] if zone else []})
            cf=Cloudflare(data,httpx.MockTransport(handler))
            if fail=="none":
                msg,zones=await cf.probe()
                self.assertIn("не видно",msg)
                self.assertEqual(zones,["example.invalid"])
            else:
                with self.assertRaisesRegex(ValueError,"Zone:Zone:Read" if fail in ("zones","missing") else "Zone:DNS:Read") as ex:
                    await cf.probe()
                self.assertNotIn(data["CF_INSTALL_TOKEN"],str(ex.exception))

    @unittest.skipUnless(os.getenv("DB_NAME")=="imperia_presets_test","isolated PG only")
    async def test_reuse_dns_by_ip(self):
        zone = secrets.token_hex(6) + ".example.invalid"
        ip, zid, rid = "8.8.8.8", "a"*32, "b"*32
        name = "lv2." + zone
        record = dict(id=rid, type="A", name=name, content=ip, proxied=True, comment="manual")
        patches = []
        conflicting = True

        def handler(req):
            path = f"/client/v4/zones/{zid}/dns_records"
            if req.method == "PATCH":
                self.assertEqual(req.url.path, path + "/" + rid)
                self.assertEqual(json.loads(req.content), {"proxied": False})
                patches.append(rid)
                record["proxied"] = False
                return httpx.Response(200, json={"success": True, "result": record})
            self.assertEqual((req.method, req.url.path), ("GET", path))
            params = req.url.params
            pages = 1
            if "name" in params:
                self.assertEqual(params["name"], name)
                rows = [record, {"type": "TXT"}]
                if conflicting:
                    rows.append(dict(record, content="8.8.4.4"))
            else:
                self.assertEqual((params["type"], params["content.exact"]), ("A", ip))
                pages = 2
                rows = [dict(record, name=n) for n in
                        (zone, "lv1.sub."+zone, "de1."+zone, "lv10."+zone, "lv1."+zone+".invalid")]
                rows += [dict(record, name="lv1."+zone, content="8.8.4.4"),
                         dict(record, name="lv1."+zone, type="AAAA")]
                if params["page"] == "2":
                    rows = [record]
            return httpx.Response(200, json={"success": True, "result": rows, "result_info": {"total_pages": pages}})

        cf = Cloudflare({"CF_ACCOUNT_ID":"c"*32,"CF_INSTALL_TOKEN":secrets.token_urlsafe()},httpx.MockTransport(handler))
        cf.zones = AsyncMock(return_value={zone: {"id":zid}})
        args = dict(zone=zone,flag=1,country="LV")
        preset = dict(cloudflare=True,zones=[zone])
        async with ni.lifespan(ni.app), ni.app.state.db.acquire() as conn:
            self.assertEqual(await conn.fetchval("SELECT current_database()"), "imperia_presets_test")
            async with conn.transaction():
                await conn.execute(np.SCHEMA)
                async def session():
                    return await conn.fetchrow("""INSERT INTO node_install(token_hash,ip,session_hash,expires)
                        VALUES('test',$1,$2,now()+interval '1 hour') RETURNING *""",ip,secrets.token_hex(16))
                with patch.object(ni, "flags", AsyncMock(return_value=[dict(id=1,code="LV")])):
                    first = await session()
                    with self.assertRaisesRegex(ValueError, "DNS не подтверждён"):
                        await ni.allocate(conn,first,args,preset,cf)
                    self.assertFalse(patches)
                    self.assertFalse(await conn.fetchval("SELECT 1 FROM node_dns WHERE fqdn=$1", name))
                    conflicting = False
                    for item in (first,first,await session()):
                        if item["id"] != first["id"]:
                            await conn.execute("UPDATE node_install SET finished=true WHERE id=$1",first["id"])
                            await conn.execute("UPDATE node_dns SET state='finished' WHERE install_id=$1",first["id"])
                        self.assertEqual(await ni.allocate(conn,item,args,preset,cf), {"domain":name,"ip":ip})
                        row = await conn.fetchrow("SELECT install_id,record_id,state FROM node_dns WHERE fqdn=$1",name)
                        self.assertEqual(tuple(row), (item["id"],rid,"created"))
                    self.assertEqual(patches, [rid])

    @unittest.skipUnless(os.getenv("DB_NAME")=="imperia_presets_test","isolated PG only")
    async def test_install(self):
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ,IMPERIA_OWNER_DIR=work,APPAZ_DEPLOY_DIR=work):
            owner.initialize()
            token=secrets.token_hex(16)
            folder=Path(work)/token
            folder.mkdir()
            (folder/"bootstrap.sh").touch()
            password=secrets.token_hex(20)
            data={"cloudflare":{"CF_ACCOUNT_ID":"b"*32,"CF_INSTALL_TOKEN":secrets.token_urlsafe()},
                  "install-log":{"INSTALL_BOT_TOKEN":"0:"+secrets.token_hex(20),"INSTALL_CHAT_ID":"-42"},
                  "install-proxy":{"PROXY_LOGIN":"demo","PROXY_PASSWORD":password}}
            with owner.db(True) as db:
                for kind,values in data.items():
                    services.update(db,kind,"save",values)
                    services.update(db,kind,"enable",{})
                self.assertNotIn(password,str(services.public(db)))
                self.assertNotIn(password,repr(db.execute("select data from integrations where kind='install-proxy'").fetchone()[0]))
            async with ni.lifespan(ni.app), httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=ni.app),base_url="https://test.klac.website") as client:
                pool=ni.app.state.db
                self.assertEqual(await pool.fetchval("SELECT current_database()"),"imperia_presets_test")
                await pool.execute(np.SCHEMA)
                await pool.execute(np.SCHEMA)
                await pool.execute("""CREATE TABLE IF NOT EXISTS node_tokens(token text PRIMARY KEY, password_hash text);
                    CREATE TABLE IF NOT EXISTS server_flags(id bigint PRIMARY KEY,label text,sort_order int);
                    INSERT INTO server_flags VALUES(1,'🇩🇪 Германия',1) ON CONFLICT DO NOTHING""")
                zone=secrets.token_hex(6)+".example.invalid"
                p=dict(np.DEFAULT,proxy=True,telegram=True,cloudflare=True,zones=[zone])
                await pool.execute("""INSERT INTO node_preset(id,settings) VALUES(1,$1::jsonb)
                    ON CONFLICT(id) DO UPDATE SET settings=excluded.settings""",json.dumps(p))
                ip="8.8.8.8"
                async def call(op, status=200, addr=ip, **args):
                    r=await client.post("/api/node/install/"+op,headers={"X-Real-IP":addr},json=dict(token=token,**args))
                    self.assertEqual(r.status_code,status,op)
                    for secret in [password,data["cloudflare"]["CF_INSTALL_TOKEN"],data["install-log"]["INSTALL_BOT_TOKEN"]]:
                        self.assertNotIn(secret,r.text)
                    self.assertEqual(r.headers["cache-control"],"no-store")
                    return r.json()
                async def start(addr=ip):
                    code=secrets.token_hex(10)
                    await pool.execute("""INSERT INTO node_install(token_hash,code_hash,expires)
                        VALUES($1,$2,now()+interval '1 minute')""",owner.digest(token),owner.digest(code))
                    sid=(await call("start",code=code,addr=addr))["session"]
                    await call("start",403,code=code,addr=addr)
                    return sid
                a,b=await start(),await start()
                await call("preset",403,session=a,addr="8.8.4.4")
                initial=await call("preset",session=a)
                self.assertEqual(initial["ssh"],2922)
                self.assertEqual({k:initial[k] for k in np.SUBSCRIPTION},np.SUBSCRIPTION)
                await call("servers",403)
                await call("servers",403,session=a,addr="8.8.4.4")
                async with pool.acquire() as c, c.transaction():
                    from contextlib import asynccontextmanager
                    from datetime import datetime, timezone, timedelta
                    await c.execute("""CREATE TEMP TABLE servers(id integer PRIMARY KEY,name text,display_name text,
                        client_host text,host text,is_active boolean,login text,password text,api_token text,base_path text)
                        ON COMMIT DROP;
                        INSERT INTO servers SELECT i,'Card'||i,'🇱🇻 Латвия',CASE WHEN i=6 THEN '' ELSE 'lv.example.invalid' END,
                        '192.0.2.1',i NOT IN (3,6),'hidden-login','hidden-pass','hidden-token','hidden-path'
                        FROM generate_series(1,43) i""")
                    await c.execute("""ALTER TABLE servers ADD COLUMN is_origin boolean DEFAULT false;
                        ALTER TABLE servers ADD COLUMN bek_host text;
                        UPDATE servers SET is_origin=true WHERE id=7;
                        UPDATE servers SET bek_host='192.0.2.55' WHERE id IN (1,3,5,42);
                        UPDATE servers SET bek_host='hidden-login:pw@invalid' WHERE id=10""")
                    await c.execute(np.SERVER_HEALTH_SCHEMA.replace("CREATE TABLE","CREATE TEMP TABLE").replace(
                        ");",") ON COMMIT DROP;"))
                    now=datetime.now(timezone.utc)
                    await np.record_checks(c,now,[dict(id=4,ok=False),dict(id=42,ok=False)])
                    await np.record_checks(c,now-timedelta(seconds=1),[dict(id=4,ok=True)])
                    @asynccontextmanager
                    async def acquire(**kwargs):
                        yield c
                    from types import SimpleNamespace
                    with patch.object(ni.app.state,"db",SimpleNamespace(acquire=acquire)):
                        cards=(await call("servers",session=a))["servers"]
                        await call("servers",403,picker="bek")
                        exits=(await call("servers",session=a,picker="bek"))["servers"]
                    self.assertEqual([r["id"] for r in exits],[3,4,6,42]+[i for i in range(1,44)
                        if i not in (1,3,4,5,6,7,10,42)]+[1,5,10])
                    self.assertEqual(exits[0]["bek"],"192.0.2.55")
                    self.assertFalse(exits[1]["bek"])
                    self.assertNotIn("hidden-",json.dumps(exits))
                    for item in exits:
                        self.assertEqual(set(item),{"id","name","display_name","address","active","error","bek"})
                    self.assertEqual([x["id"] for x in cards],[3,4,6,42]+[i for i in range(1,44) if i not in (3,4,6,42)])
                    self.assertEqual(cards[2]["address"],"192.0.2.1")
                    self.assertEqual(cards[0]["address"],"lv.example.invalid")
                    self.assertTrue(cards[1]["error"])
                    self.assertFalse(cards[0]["active"])
                    self.assertNotIn("hidden-",json.dumps(cards))
                    for card in cards:
                        self.assertEqual(set(card),{"id","name","display_name","address","active","error"})
                records={"de1."+zone:[{"type":"CNAME"}]}
                async def fake_get(_,z,name):
                    return records.get(name,[])
                async def create(_,z,name,addr,tag):
                    self.assertNotIn(name,records)
                    records[name]=[dict(id="r",type="A",content=addr,name=name,comment=tag,proxied=False)]
                with patch.object(Cloudflare,"zones",AsyncMock(return_value={zone:{"id":"a"*32}})),\
                     patch.object(Cloudflare,"addresses",AsyncMock(return_value=[])),\
                     patch.object(Cloudflare,"records",fake_get),patch.object(Cloudflare,"create",create):
                    args=dict(zone=zone,flag=1,country="DE",ip=ip)
                    await call("dns",400,session=a,**dict(args,ip="8.8.4.4"))
                    await call("dns",400,session=a,**dict(args,zone="wrong.invalid"))
                    other="8.8.4.4"
                    c=await start(other)
                    results=await asyncio.gather(call("dns",session=a,**args),
                        call("dns",session=c,addr=other,**dict(args,ip=other)))
                    self.assertEqual({r["domain"] for r in results},{"de2."+zone,"de3."+zone})
                    self.assertEqual(await call("dns",session=a,**args),results[0])
                with patch.object(ni,"notify",AsyncMock()) as send:
                    for _ in range(2):
                        await call("event",session=a,event="start")
                    self.assertEqual(send.await_count,1)
                    await call("event",403,session=a,event="spam")
                key=rsa.generate_private_key(public_exponent=65537,key_size=3072)
                pub=key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo).decode()
                wrapped=(await call("proxy",session=a,key=pub))["wrapped"]
                self.assertTrue(key.decrypt(base64.b64decode(wrapped),ni.padding.OAEP(ni.padding.MGF1(ni.hashes.SHA256()),
                                ni.hashes.SHA256(),None)).decode()==password)
                await call("proxy",403,session=a,key=pub)
                # Telegram outages never fail an authorized setup. No raw exception text is returned.
                with patch.object(ni, "notify", AsyncMock(side_effect=ValueError("private"))):
                    warning=await call("event",session=a,event="ssh")
                    self.assertIn("Telegram",warning["warning"])
                    self.assertNotIn("private",str(warning))
                await call("telegram",403,session=a,role="exit",key=pub)
                fallback_session=await start()
                with patch.object(ni, "notify", AsyncMock(side_effect=ValueError("offline"))):
                    response=await call("event",session=fallback_session,event="start",role="bridge")
                    self.assertTrue(response["fallback"])
                await call("telegram",403,session=fallback_session,role="exit",key=pub)
                retry=(await call("telegram",session=fallback_session,role="bridge",key=pub))["wrapped"]
                self.assertTrue(retry)
                await call("telegram",403,session=fallback_session,role="bridge",key=pub)
                # After the relay fails, the VPS continues posting the complete sequence
                # as journal-only events, even though Telegram delivery moved to the VPS.
                sequence = [key for key in ni.EVENTS if key != "error"]
                with patch.object(ni, "notify", AsyncMock()) as offline:
                    for stage in sequence:
                        await call("event",session=fallback_session,event=stage,role="bridge",journal_only=True)
                    await call("finish",session=fallback_session)
                    offline.assert_not_awaited()
                async with pool.acquire() as conn:
                    entry=(await np.journal(conn))["installs"][0]
                self.assertTrue(entry["finished"])
                self.assertEqual([s["label"] for s in entry["stages"]],[ni.EVENTS[s] for s in sequence])
                self.assertTrue(all(s["time"] and not s["recovered"] for s in entry["stages"]))
                p["telegram_direct"]=True
                await pool.execute("UPDATE node_preset SET settings=$1::jsonb WHERE id=1",json.dumps(p))
                await call("telegram",403,session=b,role="exit",key=pub)
                direct=await start()
                await call("telegram",403,session=direct,role="bridge",key=pub)
                await call("telegram",403,session=direct,role="exit",key=pub,addr="8.8.4.4")
                with patch.object(ni,"notify",AsyncMock()) as relay:
                    await call("event",403,session=direct,role="exit",event="start")
                    wrapped=(await call("telegram",session=direct,role="exit",key=pub))["wrapped"]
                    secret=json.loads(key.decrypt(base64.b64decode(wrapped),
                        ni.padding.OAEP(ni.padding.MGF1(ni.hashes.SHA256()),ni.hashes.SHA256(),None)))
                    self.assertTrue(secret["token"] == data["install-log"]["INSTALL_BOT_TOKEN"] and secret["chat"]=="-42")
                    await call("telegram",403,session=direct,role="exit",key=pub)
                    await call("event",session=direct,event="start")
                    relay.assert_not_awaited()
                # Reinstall via the public handler: a live reservation cannot be stolen.
                domain=results[0]["domain"]
                with patch.object(Cloudflare,"zones",AsyncMock(return_value={zone:{"id":"a"*32}})),\
                     patch.object(Cloudflare,"addresses",AsyncMock(return_value=records[domain])),\
                     patch.object(Cloudflare,"records",fake_get),patch.object(Cloudflare,"create",AsyncMock()) as create_again:
                    await call("dns",400,session=b,**args)
                    await call("finish",session=a)
                    self.assertEqual(await call("dns",session=b,**args),results[0])
                    create_again.assert_not_awaited()
                await call("preset",403,session=a)
                await call("servers",403,session=a)
                p["telegram"]=False
                await pool.execute("UPDATE node_preset SET settings=$1::jsonb WHERE id=1",json.dumps(p))
                silent=await start()
                with patch.object(ni,"notify",AsyncMock()) as send:
                    await call("event",session=silent,event="start",journal_only=True)
                    await call("event",session=silent,event="start",role="exit")
                    await call("event",session=silent,event="panel",role="exit")
                    await call("event",403,session=silent,event="invalid")
                    send.assert_not_awaited()
                async with pool.acquire() as conn:
                    history=(await np.journal(conn))["installs"]
                self.assertEqual(history[0]["role"],"exit")
                self.assertEqual([s["label"] for s in history[0]["stages"]],[ni.EVENTS["start"],ni.EVENTS["panel"]])
                self.assertTrue(all(s["time"] for s in history[0]["stages"]))
                self.assertNotIn(silent,json.dumps(history))
                self.assertNotIn("relay-failed",json.dumps(history))
                p["telegram"]=True
                await pool.execute("UPDATE node_preset SET settings=$1::jsonb WHERE id=1",json.dumps(p))
                secret_hash=secrets.token_hex(16)
                await pool.execute("INSERT INTO node_tokens(token,password_hash) VALUES($1,$2)",token,secret_hash)
                await call("preset",403,session=direct)
                code=secrets.token_hex(10)
                await pool.execute("""INSERT INTO node_install(token_hash,code_hash,expires)
                    VALUES($1,$2,now()+interval '1 minute')""",owner.digest(token),owner.digest(code))
                await call("start",403,code=code)
                grant=await np.password_grant(pool,token,secret_hash,ip)
                await call("start",403,grant=grant,addr="8.8.4.4")
                sid=(await call("start",grant=grant))["session"]
                await call("start",403,grant=grant)
                self.assertTrue((await call("preset",session=sid))["telegram_direct"])
                await pool.execute("DELETE FROM node_tokens WHERE token=$1",token)
                await call("preset",403,session=sid)
                folder.rename(folder.with_name("revoked"))
                await call("preset",403,session=b)
