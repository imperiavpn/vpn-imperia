"""Protocol tests with a closed mock transport. No external API or credentials."""
import json
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
import httpx
from panel.slot_adapter import XUI, PanelError, Change, extract_templates
from stores.slot_json import personalize
from workers import subscription_worker as worker

NODE=dict(id=2,host="node.invalid",port=443,scheme="https",base_path="/",api_token="demo")
INPUT=dict(id=4,protocol="vless",network="ws",remark="West",enable=True)
CREDS=dict(id="demo-uuid-1",auth="demo-auth-1",password="demo-pass-1",subId="demo-sub-1")


def ok(obj=None,**kwargs):
    return httpx.Response(200,json={"success":True,"obj":obj},**kwargs)


def instance(client,**kw):
    return XUI({**NODE,**kw},client)


def outbound(address="node.invalid"):
    return {"protocol":"vless","tag":"proxy","settings":{"id":CREDS["id"],"address":address},
            "streamSettings":{"network":"ws","finalmask":{"quicParams":{"keepAlivePeriod":3}}}}


class Contract(unittest.IsolatedAsyncioTestCase):
    async def test_token_does_not_fall_back(self):
        calls=[]
        async def handler(req):
            calls.append(req.url.path)
            self.assertEqual(req.headers["Authorization"],"Bearer demo")
            self.assertNotIn("Cookie",req.headers)
            self.assertNotIn("X-CSRF-Token",req.headers)
            return httpx.Response(403)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler),cookies={"3x-ui":"other"}) as client:
            with self.assertRaisesRegex(PanelError,"403"):
                await instance(client,login="old",password="unused").snapshot()
            self.assertEqual(calls,["/panel/api/inbounds/trafficSnapshot"])

    async def test_cookie_isolated_and_csrf(self):
        paths=[]
        async def handler(req):
            paths.append(req.url.path)
            self.assertNotIn("Authorization",req.headers)
            if req.url.path=="/csrf-token":
                return ok("csrf-demo",headers={"Set-Cookie":"3x-ui=session; Path=/; Secure"})
            self.assertEqual(req.headers["Cookie"],"3x-ui=session")
            self.assertEqual(req.headers["X-CSRF-Token"],"csrf-demo")
            return ok()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await instance(client,api_token="",login="old",password="demo").request("/panel/api/setting/all",{})
        self.assertEqual(paths,["/csrf-token","/login","/csrf-token","/panel/api/setting/all"])

    async def test_snapshot_and_catalog_only(self):
        async def handler(req):
            if req.url.path.endswith("trafficSnapshot"):
                self.assertEqual(req.url.params["structureRevision"],"cached")
                self.assertEqual(req.url.params["structureMode"],"parts-v1")
                return ok(dict(version=1,structureRevision="next",clients=[dict(email="qa",up=7,down=9)]))
            self.assertIn(req.url.path.split("/")[-1],("catalog","options"))
            return ok([INPUT,dict(INPUT,id=5,remark="lifeline"),dict(INPUT,id=6,enable=False)])
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            panel=instance(client)
            snapshot=await panel.snapshot("cached")
            self.assertEqual(snapshot.samples,[("qa",7,9)])
            self.assertEqual([x["id"] for x in await panel.metadata()],[4])

    async def test_multiple_hosts_and_probe_sanitization(self):
        p={**CREDS,"email":"test-probe"}
        group={"remarks":"West","outbounds":[outbound(),outbound("second.invalid"),{"protocol":"freedom"}]}
        template=extract_templates([group],[INPUT],p,{},2)[0][2]
        self.assertEqual(template["_alternatives"][0]["settings"]["address"],"second.invalid")
        self.assertIn("finalmask",template["streamSettings"])
        self.assertNotIn("demo-",str(template))
        self.assertEqual(personalize(template,{**CREDS,"id":"new"})["settings"]["id"],"new")
        group["outbounds"][0]["settings"]["extra"]="prefix"+p["auth"]
        with self.assertRaisesRegex(PanelError,"unmapped"):
            extract_templates(group,[INPUT],p,{},2)

    async def test_hysteria_and_new_protocol(self):
        for proto,key in [("hysteria","auth"),("trojan","password"),("vmess","id")]:
            p={**CREDS,"email":"probe"}
            ob={"protocol":proto,"settings":{},"streamSettings":{"network":"test"}}
            ob["settings"][key]=p[key]
            normalized=extract_templates({"outbounds":[ob]},[dict(INPUT,protocol=proto)],p,{},2)[0][2]
            self.assertNotIn(p[key],str(normalized))
            self.assertEqual(personalize(normalized,{**p,key:"changed"})["settings"][key],"changed")

    async def test_subscription_request_no_auth(self):
        seen={}
        async def handler(req):
            if req.url.path.endswith('setting/all'):
                self.assertEqual(req.method,'POST')
                return ok(dict(subPort=2096,subJsonEnable=True,subJsonPath="/j/",subJsonAlwaysArray=True))
            if req.url.path.endswith('clients/add'):
                data=json.loads(req.content)
                self.assertEqual(data["inboundIds"],[4])
                seen.update(data["client"])
                return ok()
            self.assertEqual(req.url.port,2096)
            self.assertEqual(req.url.path,"/j/"+seen["subId"])
            self.assertNotIn("Authorization",req.headers)
            self.assertNotIn("Cookie",req.headers)
            proxy=outbound()
            proxy["settings"]["id"]=seen["id"]
            return httpx.Response(200,json=[dict(outbounds=[proxy])])
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            values=await instance(client).probe("imperia-probe-"+"a"*24,[INPUT],{})
        self.assertNotIn(seen["id"],str(values))
        self.assertIn("{uuid}",str(values))

    async def test_cleanup_on_exception(self):
        for fail in (False,True):
            pool=SimpleNamespace(fetchval=AsyncMock(return_value=True),execute=AsyncMock())
            from contextlib import asynccontextmanager
            @asynccontextmanager
            async def acquire():
                yield None
            pool.acquire=acquire
            panel=SimpleNamespace(metadata=AsyncMock(return_value=[INPUT]),
                probe=AsyncMock(side_effect=ValueError("broken snapshot")),
                cleanup=AsyncMock(side_effect=TimeoutError() if fail else None))
            with patch.object(worker.conn_templates,"client_stream_map",return_value={}), \
                 patch.object(worker.xray_api,"get_overrides_map",return_value={}):
                with self.assertRaises(TimeoutError if fail else ValueError):
                    await worker.refresh(pool,2,panel,None,"a")
            panel.cleanup.assert_awaited_once()
            self.assertEqual(pool.execute.await_count,0 if fail else 1)

    async def test_bulk_flow_and_skips(self):
        state={}
        writes=[]
        async def handler(req):
            name=req.url.path.split("/clients/")[-1]
            if name.startswith("get/"):
                return ok(state.get(name[4:]))
            writes.append(name)
            data=json.loads(req.content)
            if name=="bulkCreate":
                for item in data:
                    client=item["client"]
                    self.assertEqual(client["group"],"sub_9")
                    self.assertNotIn("totalGB",client)
                    state[client["email"]]=item
            elif name=="bulkDel":
                for email in data["emails"]:
                    state.pop(email)
            elif name in ("bulkEnable","bulkDisable"):
                for email in data["emails"]:
                    state[email]["client"]["enable"]=name=="bulkEnable"
            return ok({"skipped":[{"email":"e1","reason":"busy"}] if name=="bulkDisable" else []})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            panel=instance(client)
            for op in ("upsert","disable","upsert","delete"):
                changes=[Change("e"+str(i),CREDS,[(4,outbound())],4,123,op,9) for i in [1,2]]
                self.assertEqual(await panel.apply_batch(changes),{"e1":"bulk_skipped"} if op=="disable" else {})
        self.assertEqual(writes,["bulkCreate","bulkDisable","bulkEnable","bulkDel"])

    async def test_no_false_success_on_pending(self):
        async def handler(req):
            return ok({"nodePending":True,"nodeResults":[{"status":"pending"}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaisesRegex(PanelError,"node_pending"):
                await instance(client).request("/panel/api/clients/bulkCreate",[])
