"""Transactional local node simulator shared by the web and rotation worker."""
from dataclasses import dataclass

from core.device_access import client_spec


@dataclass(frozen=True)
class LocalNodes:
    unavailable: frozenset[str] = frozenset()

    async def sync(self, conn, access, device) -> tuple[list[dict], bool]:
        """Replace the old UUID per node, or revoke. Retry missed nodes without rekeying peers."""
        profiles = []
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
            # Deliberately non-routable JSON for local clients. No subscriptions fetched remotely.
            profiles.append({
                "remarks": f"VPN Imperia · {node}",
                "outbounds": [{"tag": "proxy", "protocol": "vless", "settings": {"vnext": [{
                    "address": f"{node}.invalid", "port": 443,
                    "users": [{"id": str(key), "encryption": "none"}],
                }]}}],
            })
        return profiles, complete
