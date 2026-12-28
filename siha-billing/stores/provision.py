"""Operator bindings originate only from completed one-time installations."""

import asyncio
import base64
from dataclasses import dataclass
import ipaddress
import json
import re
from uuid import UUID

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_ssh_public_key

from core import config, imperia, node_ssh
from panel.subscription_json import Source
from stores import node_runtime as runtime

ROOT = imperia.ROOT / "provision"
SITE = "https://test.klac.website/node/v1"


def check_peer(host, pin, master):
    ip = ipaddress.IPv4Address(host)
    if not ip.is_global or ip.is_multicast or host == master:
        raise ValueError("Not a new public node")
    if not re.fullmatch(r"ssh-ed25519 [a-zA-Z0-9+/]{68}", pin):
        raise ValueError("Expected Ed25519")
    if not isinstance(load_ssh_public_key(pin.encode()), Ed25519PublicKey):
        raise ValueError("Expected Ed25519")


@dataclass(frozen=True)
class Peer:
    host: str
    port: int
    pin: str
    origin: str
    identity: str = ""
    backs: tuple = ()
    release: str = SITE

    def matches(self, server):
        if server["id"] < 0:
            return self.host == server["host"] and self.port == server["ssh_port"]
        return (
            server["origin"] == self.origin
            and server["host"] == self.host
            and (server["ssh_host"] or server["host"]) == self.host
            and (server["ssh_port"] or 22) == self.port
            and server["ssh_user"] == "root"
            and server["agent_profile"] == "imperia"
        )

    async def send(self, command, timeout):
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_unix_connection("/run/imperia-ssh/agent.sock")
            try:
                writer.write(
                    json.dumps(
                        dict(host=self.host, port=self.port, pin=self.pin, command=command)
                    ).encode()
                    + b"\n"
                )
                await writer.drain()
                data = await reader.read()
                if not data:
                    raise OSError("Agent unavailable")
                return data
            finally:
                writer.close()
                await writer.wait_closed()

    async def execute(self, command, timeout):
        data = node_ssh.parse_result((await self.send(command, timeout)).decode())
        data.pop("raw", None)
        ok = data.get("ok") is True
        data["msg"] = "OK" if ok else "Агент отклонил действие"
        return node_ssh.NodeResult(ok, 0, data, None if ok else "agent_failed")

    def transport(self):
        return PanelTransport(self)


class PanelTransport(httpx.AsyncBaseTransport):
    """No public panel listeners. HTTPS goes through a pinned, forced-command SSH agent."""

    def __init__(self, peer):
        self.peer = peer

    async def handle_async_request(self, request):
        path = request.url.path
        if request.url.host != self.peer.host or request.url.scheme != "https" or request.url.query:
            raise httpx.TransportError("Invalid endpoint")
        if request.url.port == 2096 and re.fullmatch(r"/json/[A-Za-z0-9_-]{1,128}", path):
            op = dict(path=path)
        elif request.url.port == 2053 and self.peer.identity:
            prefix = "/" + json.loads(self.peer.identity)[4] + "/"
            if not path.startswith(prefix):
                raise httpx.TransportError("Invalid panel path")
            op = dict(
                path=path,
                auth=request.headers.get("authorization", ""),
                body=request.content.decode(),
            )
        else:
            raise httpx.TransportError("Invalid panel origin")
        command = "panel-request " + base64.b64encode(json.dumps(op).encode()).decode()
        try:
            body = await self.peer.send(command, 12)
        except (OSError, ValueError) as exc:
            raise httpx.TransportError("Agent unavailable") from exc
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})


class Operator:
    release = back_release = SITE

    def __init__(self, master, public_key, checksum):
        self.master = master
        self.public_key = public_key
        self.checksum = checksum
        self.ssh = {}
        self.panels = {}
        self.probes = {}
        self.addresses = {master: [master]}

    def bind(self, key, spec):
        host = spec["host"]
        check_peer(host, spec["pin"], self.master)
        self.addresses[host] = [host]
        peer = Peer(host, spec["port"], spec["pin"], spec["origin"], spec.get("identity", ""))
        self.ssh[key] = peer
        if key > 0:
            self.panels[key] = peer
            src = Source(
                f"n{key}", "Проверка", peer.origin, spec["sub"], UUID(spec["uuid"]), node_id=key
            )
            self.probes[src.origin] = (src, peer.transport)
        return peer

    async def reload(self, db):
        updated = Operator(self.master, self.public_key, self.checksum)
        for row in await db.fetch(
            """SELECT name,settings FROM imperia_node_catalog WHERE kind='agent-pin'"""
        ):
            sealed = json.loads(row["settings"])["sealed"]
            spec = json.loads(runtime.unseal(bytes.fromhex(sealed), "pin/" + row["name"]))
            updated.bind(int(row["name"]), spec)
        self.ssh, self.panels, self.addresses = updated.ssh, updated.panels, updated.addresses
        self.probes.clear()
        self.probes.update(updated.probes)


async def start(app):
    if config.PROCESS != "admin" or not (ROOT / "operator.json").is_file():
        return
    operator = Operator(**json.loads((ROOT / "operator.json").read_text()))
    await operator.reload(app.state.db)
    app.state.node_operator = operator
    app.state.node_probes = operator.probes
