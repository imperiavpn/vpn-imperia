import asyncio
import os
import unittest
from unittest.mock import patch,AsyncMock
from types import SimpleNamespace
import httpx
from stores import edge_inventory as inv,edge_flow as flow,edge_dns as dns

V4="109.172.47.69"
V6="2a04:bac0:1000:f03::1"
D=dict(id=5,name="edge.example.invalid",proxied=False,follow_master=True,targets=[])


class EdgeTests(unittest.IsolatedAsyncioTestCase):
    def test_inventory(self):
        def link(dev,*ips):
            return dict(ifname=dev,addr_info=[dict(local=a,scope='global') for a in ips])
        links=[link('eth0', V4,V6,'127.0.0.1','10.0.0.2','172.16.0.1','192.168.8.8','100.64.1.1','fd00::1','fe80::1')]
        for key in ('deprecated','tentative'):
            links[0]['addr_info'].append(dict(local='2606:4700::1111',scope='global',**{key:True}))
        for prefix in ('br-','docker','veth','tun','ipip','wg'):
            links.append(link(prefix+'1','1.1.1.1'))
        self.assertEqual(inv.inventory(links),{V4:'eth0',V6:'eth0'})

    def test_lifecycle(self):
        found={V4:'eth0',V6:'eth0'}
        initial=inv.merge([],found,{V4,V6},False,[V4])
        self.assertEqual(inv.active(initial),[V4])
        initial[0].update(inbound=False,outbound=False)
        initial[1]['inbound']=True
        initial=inv.edits(initial,initial+[dict(ip='8.8.8.8',inbound=True,outbound=False)])
        changed=inv.merge(initial,{V4:'eth0','1.1.1.1':'eth1'},{'1.1.1.1'},False,[V4])
        self.assertEqual(inv.active(changed),['8.8.8.8'])
        self.assertFalse(changed[0]['outbound'])
        self.assertFalse(changed[1]['present'])
        again=inv.merge(changed,found,{V4,V6},True,[V4])
        self.assertEqual(inv.active(again),[V6,'8.8.8.8'])
        self.assertFalse(again[0]['outbound'])
        self.assertEqual(inv.targets(dict(D,follow_master=False),again),[])
        self.assertEqual(dns.split([V4,V6,V4]),{'A':[V4],'AAAA':[V6]})
        self.assertEqual(set(inv.active(inv.merge([],found,set(),True,[]))),set(found))

    def test_owned_only(self):
        rec=dict(name=D['name'],id='r',type='AAAA',content=V6,comment=dns.TAG+'5')
        _,batch=dns.plan(D,[V4],[rec])
        self.assertEqual(batch['posts'][0]['type'],'A')
        self.assertEqual(batch['deletes'],[{'id':'r'}])
        with self.assertRaises(ValueError):
            dns.plan(D,[V4],[dict(rec,comment='manual')])
        self.assertEqual(dns.plan(D,[],[dict(rec,comment='manual')],True)[1],{})

    async def test_403(self):
        calls=[]
        def handler(req):
            calls.append(req.method)
            return httpx.Response(403,json={'success':False})
        cf=dns.Provider(dict(CF_ACCOUNT_ID='a'*32,CF_INSTALL_TOKEN='test-only'),httpx.MockTransport(handler))
        cf.zone=AsyncMock(return_value='z')
        cf.records=AsyncMock(return_value=[dict(name=D['name'],id='r',type='AAAA',content=V6,comment=dns.TAG+'5')])
        with patch.object(dns,'provider',AsyncMock(return_value=cf)):
            with self.assertRaisesRegex(ValueError,'403'):
                await dns.apply(D,[V4],False)
        self.assertEqual(calls,['POST'])

    async def test_preflight_route(self):
        from contextlib import asynccontextmanager
        from api.admin import edge_domains as api
        @asynccontextmanager
        async def acquire():
            yield AsyncMock()
        req=SimpleNamespace(state=SimpleNamespace(owner_authenticated=True),client=None,headers={},
            app=SimpleNamespace(state=SimpleNamespace(db=SimpleNamespace(acquire=acquire))),
            json=AsyncMock(return_value={'domain_id':5}))
        t=dict(ip='8.8.8.8',server_id=2)
        state=dict(items=inv.merge([],{V4:'eth0'},{V4},False,[]))
        with patch.object(api.ed,'get_domain',AsyncMock(return_value=dict(D,purpose='site',targets=[t]))), \
             patch.object(inv,'sync',AsyncMock(return_value=state)), \
             patch.object(api.server_store,'list_servers',AsyncMock(return_value=[])), \
             patch.object(flow,'verify',AsyncMock()) as verify, \
             patch.object(api.audit_log,'log_action',AsyncMock()):
            self.assertTrue((await api.api_edge_domain_preflight(req))['summary']['all_ok'])
            self.assertEqual(verify.await_args.args[-1],V4)
            verify.side_effect=ValueError("via bek")
            self.assertFalse((await api.api_edge_domain_preflight(req))['summary']['all_ok'])

    async def test_renewal_delivery_retry(self):
        c=AsyncMock()
        with patch.object(flow.edge_cert,'issue',AsyncMock()) as issue, patch.object(flow,'deploy',AsyncMock()) as deploy:
            await flow.renew(c,dict(D,delivery_pending=True,edge_live=True),[],'')
            issue.assert_not_awaited()
            deploy.assert_awaited_once()

    async def test_block_publish_via_bek(self):
        c=AsyncMock()
        t=dict(ip='8.8.8.8',server_id=2)
        d=dict(D,follow_master=False,dns_provider='cloudflare',targets=[t],edge_live=True,bound_master=V4)
        state=dict(warning='',items=inv.merge([],{V4:'eth0'},{V4},False,[]))
        with patch.object(flow.ed,'get_domain',AsyncMock(return_value=d)),patch.object(inv,'sync',AsyncMock(return_value=state)),\
             patch.object(flow.server_store,'get_server',AsyncMock(return_value=dict(host=t['ip'],is_active=True))),\
             patch.object(flow.node_ssh,'run',AsyncMock(return_value=SimpleNamespace(ok=True,data=dict(source='1.1.1.1')))),\
             patch.object(dns,'apply',AsyncMock()) as apply:
            with self.assertRaisesRegex(ValueError,'маршрута'):
                await flow.run(c,5,'dns')
            apply.assert_not_awaited()
        proc=SimpleNamespace(returncode=0,communicate=AsyncMock(return_value=(b'imperia-edge 1.1.1.1',b'')))
        with patch.object(asyncio,'create_subprocess_exec',AsyncMock(return_value=proc)):
            with self.assertRaisesRegex(ValueError,'бэк'):
                await flow.probe(D['name'],t['ip'],t['ip'])

    @unittest.skipUnless(os.getenv('DB_NAME')=='imperia_presets_test','QA only')
    async def test_db(self):
        from core import db
        c=await db.connect()
        try:
            async with c.transaction():
                await c.execute("""create temp table servers(id int primary key,bek_host text,host text);
                    insert into servers values(2,'mock','8.8.8.8');
                    create temp table master_ips(ip text primary key,inbound boolean,outbound boolean,created_at timestamptz default now());
                    create temp table edge_domains(id int primary key);
                    create temp table edge_domain_targets(domain_id int,server_id int);""")
                schema=inv.SCHEMA.replace('CREATE TABLE','CREATE TEMP TABLE')
                await c.execute(schema)
                await c.execute(schema)
                await c.execute("""INSERT INTO servers VALUES(3,NULL,'192.0.2.3');
                    CREATE TEMP TABLE node_install(proxy_used bool,ip inet);
                    INSERT INTO node_install VALUES(true,'192.0.2.3');
                    INSERT INTO edge_domains(id,follow_master) VALUES(88,true),(89,false)""")
                with patch.object(inv,'scan',AsyncMock(return_value=({V4:'eth0',V6:'eth0'},{V4}))),\
                     patch.object(inv.audit_log,'log_action',AsyncMock()):
                    a=await inv.sync(c)
                    self.assertFalse(a['auto_new'] or a['auto_dns'])
                    for row in a['items']:
                        row.update(inbound=False,outbound=False)
                    await inv.sync(c,dict(a,ips=a['items']))
                    inv.scan.return_value=({'1.1.1.1':'eth0'},{'1.1.1.1'})
                    b=await inv.sync(c)
                    self.assertEqual([x['server_id'] for x in b['reviews']],[2,3])
                    self.assertIn('IPIP',b['reviews'][0]['reason'])
                    self.assertIn('3proxy',b['reviews'][1]['reason'])
                    self.assertTrue(await c.fetchval('select dns_pending from edge_domains where id=88'))
                    self.assertFalse(await c.fetchval('select dns_pending from edge_domains where id=89'))
                    self.assertGreaterEqual(inv.audit_log.log_action.await_count,3)
                    self.assertFalse(inv.active(b['items']))
        finally:
            await c.close()
