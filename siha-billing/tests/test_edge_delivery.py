import asyncio
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from pathlib import Path
import asyncssh
from api.admin import edge_domains as api
from core import node_ssh
from stores import edge_flow, edge_dns, master_realip, edge_renew


class Regression(unittest.IsolatedAsyncioTestCase):
    async def test_pinned_sessions_reuse_and_stdin(self):
        channel=SimpleNamespace(is_closed=lambda:False,close=Mock(),run=AsyncMock(
            return_value=SimpleNamespace(stdout='{"ok":true}',exit_status=0)))
        node=dict(id=12,host='192.0.2.3',ssh_port=2922)
        with tempfile.NamedTemporaryFile() as known, patch.dict(os.environ,IMPERIA_EDGE_KNOWN_HOSTS=known.name),\
             patch.object(node_ssh.config,'NODE_SSH_ENABLED',True),\
             patch.object(node_ssh.config,'NODE_SSH_KEY','dummy'),\
             patch.object(asyncssh,'import_private_key',return_value=object()),\
             patch.object(asyncssh,'connect',AsyncMock(return_value=channel)) as connect:
            for _ in range(8):
                self.assertTrue((await node_ssh.run(node,'edge-route','192.0.2.1')).ok)
            result=await node_ssh.run(node,'set-edge-site','fake-sentinel')
            self.assertTrue(result.ok)
            channel.run.assert_awaited_with('set-edge-site --stdin',input='fake-sentinel\n',check=False)
            connect.assert_awaited_once()
            self.assertEqual(connect.await_args.kwargs['known_hosts'],known.name)

    async def test_host_confirmation(self):
        c=AsyncMock()
        c.fetchrow.return_value=dict(host='1.1.1.1',ssh_port=2922)
        @asynccontextmanager
        async def acquire():
            yield c
        req=SimpleNamespace(state=SimpleNamespace(owner_authenticated=True),client=None,headers={},
            app=SimpleNamespace(state=SimpleNamespace(db=SimpleNamespace(acquire=acquire))),
            json=AsyncMock(return_value={'server_id':2}))
        key=asyncssh.generate_private_key('ssh-ed25519').convert_to_public()
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ,IMPERIA_OWNER_DIR=root),\
             patch.object(asyncssh,'get_server_host_key',AsyncMock(return_value=key)),\
             patch.object(api.audit_log,'log_action',AsyncMock()):
            preview=await api.api_edge_host_key(req)
            self.assertEqual(preview['fingerprint'],key.get_fingerprint('sha256'))
            req.json.return_value.update(host=preview['host'],port=2922,confirm='other')
            self.assertEqual((await api.api_edge_host_key(req))['status'],'error')
            self.assertFalse(list(Path(root).rglob('*.pub')))
            req.json.return_value.update(confirm=preview['fingerprint'])
            self.assertEqual((await api.api_edge_host_key(req))['status'],'ok')
            pins=asyncssh.read_known_hosts(node_ssh.edge_hosts('1.1.1.1',2922))
            self.assertIn(key,pins.match('1.1.1.1','1.1.1.1',2922)[0])

    async def test_realip_only_public_node_addresses(self):
        pool=AsyncMock()
        pool.fetch.return_value=[{'host':'1.1.1.1','bek_host':'8.8.8.8'},{'host':'10.0.0.4'},{'host':'invalid;'}]
        out=AsyncMock()
        out.write=Mock()
        out.close=Mock()
        inp=AsyncMock()
        inp.readline.return_value=b'CHANGED\n'
        with patch.dict(os.environ,IMPERIA_EDGE_SYNC='1'),patch.object(master_realip.config,'MASTER_REAL_IP_AUTOSYNC_ENABLED',True),\
             patch.object(master_realip.db,'get_pool',AsyncMock(return_value=pool)),\
             patch.object(asyncio,'open_unix_connection',AsyncMock(return_value=(inp,out))):
            self.assertTrue((await master_realip.sync_real_ip_conf())['ok'])
            import json
            self.assertEqual(json.loads(out.write.call_args.args[0]),{'op':'realip','trusted':['1.1.1.1'],'dry':False})
            inp.readline.return_value=b'ERROR\n'
            self.assertFalse((await master_realip.sync_real_ip_conf())['ok'])

    async def test_due_timer(self):
        c=AsyncMock()
        c.fetch.return_value=[dict(id=11)]
        @asynccontextmanager
        async def acquire():
            yield c
        with patch.object(edge_renew.db,'get_pool',AsyncMock(return_value=SimpleNamespace(acquire=acquire))),\
             patch.object(edge_renew.db,'close_pool',AsyncMock()),patch.object(edge_flow,'run',AsyncMock()) as run:
            self.assertEqual(await edge_renew.renew_due(),0)
            run.assert_awaited_once_with(c,11,'cert',actor='edge-renew')

    def test_create_and_remove_dual_stack(self):
        d=dict(id=8,name='edge.example.invalid',proxied=False)
        ips=['1.1.1.1','2606:4700:4700::1111']
        _,changes=edge_dns.plan(d,ips,[])
        self.assertEqual({r['type'] for r in changes['posts']},{'A','AAAA'})
        owned=[dict(r,id=str(i)) for i,r in enumerate(changes['posts'])]
        other=dict(owned[1],comment='unmanaged',id='3')
        _,delete=edge_dns.plan(d,[],owned+[other],True)
        self.assertEqual(delete,{'deletes':[{'id':'0'},{'id':'1'}]})
