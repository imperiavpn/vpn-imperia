"""Bulk SSH regressions. Use fake agents, ephemeral client keys and loopback only."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import asyncssh
import pytest

from core import node_ssh as ssh
from stores import egress_key, node_orchestrator as orch

NODE = dict(id=2, host="192.0.2.2", ssh_port=2922, is_active=True,
            bek_host="192.0.2.3", bek_ssh_port=2922)
OK = SimpleNamespace(stdout='{"ok":true}', exit_status=0)


@pytest.fixture
def pins(monkeypatch, tmp_path):
    known = tmp_path / "known_hosts"
    known.touch()
    monkeypatch.setenv("IMPERIA_OWNER_DIR", str(tmp_path))
    monkeypatch.setenv("IMPERIA_EDGE_KNOWN_HOSTS", str(known))
    monkeypatch.setattr(ssh.config, "NODE_SSH_ENABLED", True)
    monkeypatch.setattr(ssh.config, "NODE_SSH_KEY", "dummy")
    monkeypatch.setattr(ssh.config, "NODE_SSH_RETRIES", 6)
    return known


def connection():
    return SimpleNamespace(is_closed=Mock(return_value=False), close=Mock(),
                           run=AsyncMock(return_value=OK))


@pytest.fixture
def transport(monkeypatch, pins):
    monkeypatch.setattr(asyncssh, "import_private_key", Mock(return_value=object()))
    connect = AsyncMock(return_value=connection())
    monkeypatch.setattr(asyncssh, "connect", connect)
    return connect


@pytest.mark.asyncio
async def test_two_fast_bulk_cycles_and_concurrent_checks(monkeypatch, transport, pins):
    @asynccontextmanager
    async def acquire():
        yield object()
    monkeypatch.setattr(orch.db, "get_pool", AsyncMock(return_value=SimpleNamespace(acquire=acquire)))
    monkeypatch.setattr(orch.server_store, "list_servers", AsyncMock(return_value=[NODE]))
    monkeypatch.setattr(orch, "_exit_srv", AsyncMock(return_value=NODE))
    monkeypatch.setattr(orch.node_tokens, "get_agent_default", AsyncMock(return_value=None))
    monkeypatch.setattr(orch.node_tokens, "list_db", AsyncMock(return_value=[]))
    monkeypatch.setattr(orch.node_tokens, "agent_release", Mock(return_value="https://test.invalid/dummy"))
    monkeypatch.setattr(egress_key, "egress_private_openssh", Mock(return_value="fake"))
    monkeypatch.setattr(orch.config, "NODE_BEK_DEPLOY_BASE_URL", "")
    monkeypatch.setattr(orch.config, "NODE_DEPLOY_BASE_URL", "")
    calls = []
    busy = False

    async def send(cmd, **kwargs):
        nonlocal busy
        assert not busy
        busy = True
        calls.append(cmd.split()[0])
        if cmd.startswith("update-agent "):
            assert cmd == "update-agent --stdin"
            assert kwargs["input"] == "https://test.invalid/dummy\n"
        await asyncio.sleep(.001)
        busy = False
        return OK

    transport.return_value.run.side_effect = send

    async def cycle():
        assert (await orch.stabilize_net_all_nodes(dry_run=False))["ok_count"] == 2
        updated = await orch.update_all_agents()
        assert updated["updated"] == 1 and updated["bek_results"][0]["ok"]

    results = await asyncio.gather(cycle(), cycle(), ssh.run(NODE, "edge-route"),
        ssh.run({**NODE, "id": 20}, "ping"), ssh.run(NODE, "status"), ssh.run(NODE, "audit-ssh"),
        ssh.run(NODE, "harden-ssh", "fake"), ssh.run(NODE, "set-panel-proxy", "fake", bulk_panel=True))
    assert all(r.ok for r in results[2:])
    for verb in ("net-stabilize", "update-agent", "net-stabilize-bek", "update-agent-bek"):
        assert calls.count(verb) == 2
    assert calls.count("install-egress-key") == 4
    for i, verb in enumerate(calls):
        if verb.endswith("-bek"):
            assert calls[i-1] == "install-egress-key"
    transport.assert_awaited_once()
    assert transport.await_args.kwargs["known_hosts"] == str(pins)


@pytest.mark.asyncio
async def test_refused_before_send_only(monkeypatch, transport):
    assert ssh.UFW_WINDOW > 30
    assert orch._bulk_timeout() > ssh.UFW_WINDOW + ssh.config.NODE_SSH_CONNECT_TIMEOUT
    assert 2 * orch._bulk_timeout() < ssh.config.NODE_PROVISION_TIMEOUT
    conn = transport.return_value
    transport.side_effect = [ConnectionRefusedError(111, "refused"), conn]
    sleep = AsyncMock()
    monkeypatch.setattr(ssh.asyncio, "sleep", sleep)
    assert (await ssh.run(NODE, "update-agent", "url")).ok
    assert 30 < sleep.await_args.args[0] <= ssh.UFW_WINDOW
    assert transport.await_count == 2
    conn.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_backoff_survives_next_click(monkeypatch, transport):
    monkeypatch.setattr(ssh, "UFW_WINDOW", .08)
    transport.side_effect = [ConnectionRefusedError(111, "refused"), transport.return_value]
    start = asyncio.get_running_loop().time()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(.01):
            await ssh.run(NODE, "net-stabilize")
    assert transport.await_count == 1
    assert (await ssh.run(NODE, "audit-ssh")).ok
    assert asyncio.get_running_loop().time() - start >= .07


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ConnectionRefusedError(111,"refused"), ConnectionResetError(), TimeoutError()])
async def test_lost_reply_is_never_replayed(transport, failure):
    conn = transport.return_value
    conn.run.side_effect = failure
    result = await ssh.run(NODE, "install-egress-key", "redacted")
    assert not result.ok and "неизвестен" in result.error
    transport.assert_awaited_once()
    conn.run.assert_awaited_once()
    conn.close.assert_called_once()


@pytest.mark.asyncio
async def test_pin_change_missing_pin_and_idle_expiry(pins, transport, monkeypatch):
    first, second = connection(), connection()
    transport.side_effect = [first, second]
    monkeypatch.setattr(ssh, "_IDLE_SECONDS", .02)
    assert (await ssh.run(NODE, "ping")).ok
    pins.write_text("changed")
    assert (await ssh.run(NODE, "status")).ok
    first.close.assert_called_once()
    await asyncio.sleep(.04)
    second.close.assert_called_once()
    pins.unlink()
    assert not (await ssh.run(NODE, "update-agent", "url")).ok
    monkeypatch.delenv("IMPERIA_EDGE_KNOWN_HOSTS")
    monkeypatch.setattr(ssh.config, "NODE_SSH_KNOWN_HOSTS", None)
    assert not (await ssh.run(NODE, "install-egress-key", "fake")).ok
    assert transport.await_count == 2


@pytest.mark.asyncio
async def test_relay_window(monkeypatch):
    monkeypatch.setattr(ssh, "UFW_WINDOW", .08)
    start = asyncio.get_running_loop().time()
    for _ in range(6):
        await orch._reserve_relay(("192.0.2.3",2922))
    assert asyncio.get_running_loop().time() - start >= .07


@pytest.mark.asyncio
async def test_real_asyncssh_rejects_replaced_pin(pins, monkeypatch):
    connections = []
    commands = []

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return False

        def connection_made(self, conn):
            connections.append(conn)

    async def handler(process):
        commands.append(process.command)
        process.stdout.write('{"ok":true}\n')
        process.exit(0)

    key = asyncssh.generate_private_key("ssh-ed25519")
    other = asyncssh.generate_private_key("ssh-ed25519")
    monkeypatch.setattr(ssh.config,"NODE_SSH_KEY",other.export_private_key().decode())
    async with asyncssh.listen("127.0.0.1",0,server_factory=Server,server_host_keys=[key],
                               process_factory=handler) as server:
        port = server.get_port()
        node = dict(NODE,host="127.0.0.1",ssh_port=port)
        prefix = f"[127.0.0.1]:{port} ".encode()
        pins.write_bytes(prefix + key.export_public_key())
        assert (await ssh.run(node,"edge-route")).ok
        assert (await ssh.run(node,"audit-ssh")).ok
        assert len(connections) == 1
        pins.write_bytes(prefix + other.export_public_key())
        result = await ssh.run(node,"net-stabilize")
        assert not result.ok and "отпечаток" in result.error
        assert len(connections) == 2
        assert commands == ["edge-route","audit-ssh"]


@pytest.mark.asyncio
async def test_second_hop_refusal_delays_next_request_without_replay(monkeypatch, transport):
    monkeypatch.setattr(egress_key, "egress_private_openssh", Mock(return_value="fake"))
    monkeypatch.setattr(ssh, "UFW_WINDOW", .08)
    failed = SimpleNamespace(exit_status=1, stdout='{"ok":false,"rc":255,"tail":"Connection refused"}')
    conn = transport.return_value
    conn.run.side_effect = [OK, failed, OK, OK]
    spec = dict(bek_host=NODE["bek_host"], bek_ssh_port=2922)
    first = await orch._run_bek_verb_via_exit(NODE, "net-stabilize-bek", spec, timeout=1)
    assert not first["ok"] and conn.run.await_count == 2
    start = asyncio.get_running_loop().time()
    second = await orch._run_bek_verb_via_exit(NODE, "update-agent-bek", spec, timeout=1)
    assert second["ok"] and conn.run.await_count == 4
    assert asyncio.get_running_loop().time() - start >= .07
    transport.assert_awaited_once()
