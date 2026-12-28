from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import httpx
import pytest

from core import node_ssh
from core.node_profile import Profile
from panel import node_control
from stores import node_runtime as runtime

ROOT = Path(__file__).resolve().parents[2] / "node-agent" / "deploy"


def test_release_requires_signature_and_exact_body(tmp_path):
    api = runpy.run_path(str(ROOT / "release.py"))
    signer = Ed25519PrivateKey.generate()
    blob = api["build"](ROOT, signer)
    checked = api["verify"](blob, signer.public_key())
    assert len(checked) == 13
    assert b"StrictHostKeyChecking=no" not in checked["node-agent.sh"]
    with pytest.raises(InvalidSignature):
        api["verify"](blob + b"!", signer.public_key())
    with pytest.raises(InvalidSignature):
        api["verify"](blob, Ed25519PrivateKey.generate().public_key())
    root = tmp_path / "node"
    (root / "deploy").mkdir(parents=True)
    api["install"](blob, signer.public_key(), root)
    assert (root / "deploy/node-agent.sh").read_bytes() == checked["node-agent.sh"]
    assert (root / "release.bin").read_bytes() == blob


def row():
    p = Profile(host="panel.example", ssh_port=2345, auth_type="token").public()
    return dict(id=1, origin="https://sub.example", profile=p, enabled=True, label="Demo", state={})


@pytest.mark.asyncio
async def test_real_transport_is_bound_to_profile_port_identity_and_pins(tmp_path, monkeypatch):
    s = row()
    assert not (await node_ssh.run(s, "status")).ok
    binding = node_ssh.Binding(
        s["origin"],
        "panel.example",
        2345,
        "imperia-agent",
        "default",
        tmp_path / "identity",
        tmp_path / "pins",
        "https://release.example",
    )
    execute = AsyncMock(side_effect=[ConnectionResetError(), node_ssh.NodeResult(True)])
    monkeypatch.setattr(node_ssh.Binding, "execute", execute)
    op = SimpleNamespace(ssh={1: binding})
    with runtime.session(None, {1: s}, op, False, 1) as ctx:
        node = ctx.nodes[1]
        assert (await node_ssh.run(node, "status")).ok
        assert not (await node_ssh.run(node, "update-agent", "https://other.example")).ok
        for changes in [
            dict(ssh_port=22),
            dict(ssh_host="other.example"),
            dict(ssh_user="root"),
            dict(agent_profile="other"),
            dict(origin="https://other.example"),
        ]:
            assert not (await node_ssh.run(node | changes, "status")).ok
        assert execute.await_count == 2


@pytest.mark.asyncio
async def test_control_panel_uses_pinned_transport_without_redirects():
    s = row()
    identity = runtime.panel_identity(1, s["profile"])
    db = SimpleNamespace(fetchval=AsyncMock(side_effect=[runtime.seal("fixture", identity), None]))

    def send(req):
        assert req.headers["authorization"] == "Bearer fixture"
        assert str(req.url) == "https://panel.example:2053/panel/api/inbounds/list"
        return httpx.Response(
            200, json={"success": True, "obj": [{"id": 1, "port": 10443, "settings": "sensitive"}]}
        )

    panel = SimpleNamespace(
        identity=identity, origin=s["origin"], transport=lambda: httpx.MockTransport(send)
    )
    with runtime.session(db, {1: s}, SimpleNamespace(panels={1: panel}), False, 1) as ctx:
        result = await node_control.inspect_panel(ctx.nodes[1])
        assert result["ok"] and "sensitive" not in str(result)
        panel.origin = "https://other.example"
        with pytest.raises(PermissionError):
            await node_control.inspect_panel(ctx.nodes[1])


@pytest.mark.asyncio
async def test_pool_selection_for_manual_and_auto_profiles():
    from uuid import uuid4
    from panel.subscription_json import Source, aggregate

    key = uuid4()
    connection = {"server_id": 7, "conn_type": "vless-ws", "conn_type2": "vless-tcp"}
    settings = {"pool_kind": "split", "connections": [connection], "split_primary": "tcp"}
    src = Source(
        "n7",
        "NL",
        "https://nl.invalid",
        "fixture",
        key,
        node_id=7,
        profile={"client_host": "public.invalid"},
        pool=settings,
    )

    def feed(req):
        return httpx.Response(
            200,
            json=[
                {
                    "outbounds": [
                        {
                            "tag": "proxy",
                            "protocol": "vless",
                            "settings": {
                                "id": str(key),
                                "address": "internal.invalid",
                                "port": 443,
                            },
                            "streamSettings": {"network": net},
                        }
                        for net in ("grpc", "ws", "tcp")
                    ]
                }
            ],
        )

    auto, manual = await aggregate([src], transport=httpx.MockTransport(feed))
    assert auto["remarks"] == "Автовыбор" and len(auto["outbounds"]) == 2
    assert [r["network"] for r in manual["routing"]["rules"]] == ["tcp", "udp"]
    assert [p["streamSettings"]["network"] for p in manual["outbounds"]] == ["tcp", "ws"]
    assert all(p["settings"]["address"] == "public.invalid" for p in manual["outbounds"])
    settings.update(pool_kind="connection")
    assert len((await aggregate([src], transport=httpx.MockTransport(feed)))[1]["outbounds"]) == 1
    settings.update(pool_kind="server", balancer_strategy="roundRobin", policy_uplink_only=8)
    auto, manual = await aggregate([src], transport=httpx.MockTransport(feed))
    assert manual["routing"]["balancers"][0]["strategy"]["type"] == "roundRobin"
    assert auto["routing"]["balancers"][0]["strategy"]["type"] == "leastPing"
    assert manual["policy"]["levels"]["0"]["uplinkOnly"] == 8


@pytest.mark.asyncio
async def test_back_gateway_failure_leaves_exit_untouched(monkeypatch):
    from stores import node_orchestrator as plan
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def acquire():
        yield None

    s = row()
    s["profile"].update(host="8.8.8.8", bek_host="1.1.1.1", via_exit=False)
    calls = []

    async def run(server, verb, *args):
        calls.append(verb)
        return node_ssh.NodeResult(verb != "egress-gw")

    monkeypatch.setattr(node_ssh, "run", run)
    with runtime.session(SimpleNamespace(acquire=acquire), {1: s}, None, False, 1):
        preview = await plan.push_egress_back(1)
        assert preview["ok"], preview.get("error")
        assert not calls
        assert not (await plan.push_egress_back(1, dry_run=False))["ok"]
        assert calls == ["egress-gw"]
        calls.clear()
        assert not (await plan.push_egress_back(1, dry_run=False, remove=True))["ok"]
        assert calls == ["egress-via", "egress-gw"]
