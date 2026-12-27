"""Transactional local node simulator shared by the web and rotation worker."""
from dataclasses import dataclass
from hashlib import sha256

import httpx

from panel.subscription_json import Source

from core.device_access import client_spec


@dataclass(frozen=True)
class LocalNodes:
    unavailable: frozenset[str] = frozenset()

    async def sync(self, conn, access, device) -> tuple[list[Source], bool]:
        """Replace the old UUID per node, or revoke. Retry missed nodes without rekeying peers."""
        sources = []
        complete = True
        sid, number = access["subscription_id"], device["device_num"]
        client = client_spec(access, number)
        for node in ("alpha", "beta"):
            if node in self.unavailable:
                complete = False
                continue
            if device["state"] != "active":
                await conn.execute(
                    """DELETE FROM simulated_device_clients
                       WHERE subscription_id=$1 AND device_num=$2 AND node=$3""", sid, number, node,
                )
                continue
            await conn.execute(
                """INSERT INTO simulated_device_clients AS c
                   (subscription_id, device_num, node, email, limit_ip, generation)
                   VALUES ($1,$2,$3,$4,$5,$6)
                   ON CONFLICT (subscription_id,device_num,node) DO UPDATE SET
                       generation=excluded.generation, client_uuid=gen_random_uuid()
                   WHERE c.generation < excluded.generation""",
                sid, number, node, client["email"], client["limitIp"], device["generation"],
            )
            key = await conn.fetchval(
                """SELECT client_uuid FROM simulated_device_clients
                   WHERE subscription_id=$1 AND device_num=$2 AND node=$3 AND generation=$4""",
                sid, number, node, device["generation"],
            )
            if key is None:
                raise RuntimeError("Unexpected client generation")
            # Synthetic panel subId, separate from the shared URL and device UUID.
            sub_id = sha256(key.bytes).hexdigest()[:24]
            sources.append(Source(node, f"VPN Imperia · {node}", f"https://{node}.invalid",
                                  sub_id, key))
        return sources, complete

    def transport(self, sources: list[Source]) -> httpx.MockTransport:
        """Full 3x-ui-style responses; these hosts never reach DNS or a network socket."""
        routes = {source.url: source for source in sources}

        def reply(request):
            source = routes.get(str(request.url))
            if request.method != "GET" or not source:
                return httpx.Response(404)
            return httpx.Response(200, json=[{
                "remarks": "Simulated panel",
                "inbounds": [{"tag": "panel-only", "protocol": "http"}],
                "routing": {"domainStrategy": "AsIs"},
                "outbounds": [
                    {"tag": "proxy", "protocol": "vless", "settings": {
                        "address": f"{source.node}.invalid", "port": 443,
                        "id": str(source.client_uuid), "encryption": "none",
                    }, "streamSettings": {"network": "tcp"}},
                    {"tag": "direct", "protocol": "freedom"},
                    {"tag": "block", "protocol": "blackhole"},
                ],
            }])

        return httpx.MockTransport(reply)
