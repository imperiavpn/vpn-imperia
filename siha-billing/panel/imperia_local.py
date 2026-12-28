"""Transactional local node simulator shared by the web and rotation worker."""

from dataclasses import dataclass
from hashlib import sha256

import httpx
import json

from panel.subscription_json import Source

from core.device_access import client_spec
from stores import conn_templates, fleet


@dataclass(frozen=True)
class LocalNodes:
    unavailable: frozenset[str] = frozenset()

    async def sync(self, conn, access, device, period, at) -> tuple[list[Source], bool]:
        """Replace the old UUID per node, or revoke. Retry missed nodes without rekeying peers."""
        sources = []
        complete = True
        sid, number = access["subscription_id"], device["device_num"]
        client = client_spec(access, number)
        if device["state"] != "active" or not period:
            await fleet.revoke(conn, sid, number)
            await conn.execute(
                "DELETE FROM simulated_device_clients WHERE subscription_id=$1 AND device_num=$2",
                sid,
                number,
            )
            return [], True
        assignment = await fleet.allocate(
            conn,
            period["id"],
            period["tariff_id"],
            at,
            number,
            device["generation"],
            self.unavailable,
        )
        if assignment is None:
            targets = {"alpha": "VPN Imperia · alpha", "beta": "VPN Imperia · beta"}
        else:
            targets, expected = assignment
            complete = len(targets) == expected
        await conn.execute(
            """DELETE FROM simulated_device_clients WHERE subscription_id=$1 AND device_num=$2
               AND NOT (node=ANY($3::text[]))""",
            sid,
            number,
            list(targets),
        )
        available = [node for node in targets if node not in self.unavailable]
        complete = complete and len(available) == len(targets)
        # One database round trip to install all clients and one to read the current keys.
        await conn.execute(
            """INSERT INTO simulated_device_clients AS c
               (subscription_id, device_num, node, email, limit_ip, generation)
               SELECT $1,$2,n,$4,$5,$6 FROM unnest($3::text[]) AS n
               ON CONFLICT (subscription_id,device_num,node) DO UPDATE SET
                   generation=excluded.generation, client_uuid=gen_random_uuid()
               WHERE c.generation < excluded.generation""",
            sid,
            number,
            available,
            client["email"],
            client["limitIp"],
            device["generation"],
        )
        keys = dict(
            await conn.fetch(
                """SELECT node,client_uuid FROM simulated_device_clients
               WHERE subscription_id=$1 AND device_num=$2 AND generation=$3""",
                sid,
                number,
                device["generation"],
            )
        )
        options = {}
        if assignment is not None:
            rows = await conn.fetch(
                """SELECT n.id,n.revision,p.revision AS pool_revision,p.settings AS rules,
                          q.settings AS profile, r.settings AS routing, q.state->>'bridge_template' AS bridge_template,
                          ARRAY(SELECT e.id FROM imperia_nodes e
                            JOIN imperia_node_profiles ep ON ep.node_id=e.id
                            WHERE e.enabled AND NOT (ep.settings->>'is_origin')::bool
                            AND e.status NOT IN ('failed','isolated','disabled')
                            AND q.state->'links'->>e.id::text=coalesce(nullif(ep.settings->>'client_host',''),ep.settings->>'host')
                            AND ((q.settings->>'all_exits')::bool OR EXISTS(
                                SELECT FROM imperia_exits x WHERE x.origin_id=n.id AND x.exit_id=e.id))
                            ORDER BY e.id) AS active_exits
                   FROM imperia_allocations a JOIN imperia_nodes n ON a.node_id=n.id
                   JOIN imperia_pools p ON a.pool_id=p.id
                   LEFT JOIN imperia_node_profiles q ON q.node_id=n.id
                   LEFT JOIN imperia_node_catalog r ON r.kind='routing' AND r.name=p.settings->>'routing_ref'
                   WHERE a.period_id=$1 AND a.device_num=$2""",
                period["id"],
                number,
            )
            templates = await conn_templates.client_templates(conn)
            for row in rows:
                rules = json.loads(row["rules"])
                if row["routing"]:
                    rules["routing"] = json.loads(row["routing"])
                profile = json.loads(row["profile"] or "{}")
                profile["templates"] = templates
                if profile.get("is_origin"):
                    profile["active_exits"] = row["active_exits"]
                    profile["bridge_template"] = row["bridge_template"]
                options[f'n{row["id"]}'] = dict(
                    node_id=row["id"],
                    password=sha256(keys[f'n{row["id"]}'].bytes).hexdigest(),
                    profile=profile,
                    pool=rules,
                    versions=(row["revision"], row["pool_revision"]),
                )
        for node in available:
            label = targets[node]
            key = keys.get(node)
            if key is None:
                raise RuntimeError("Unexpected client generation")
            # Synthetic panel subId, separate from the shared URL and device UUID.
            sub_id = sha256(key.bytes).hexdigest()[:24]
            sources.append(
                Source(node, label, f"https://{node}.invalid", sub_id, key, **options.get(node, {}))
            )
        return sources, complete

    async def lifeline(self, conn, at):
        """One reserved simulated listener, never a regular device account or a real SSH key."""
        from uuid import uuid4
        from core.node_selection import select_nodes
        from panel.subscription_json import aggregate

        row = await conn.fetchrow("""
            SELECT p.label,p.settings,ARRAY(
              SELECT m.node_id FROM imperia_pool_members m
                JOIN imperia_node_profiles q ON q.node_id=m.node_id
                JOIN imperia_nodes n ON n.id=m.node_id
              WHERE m.pool_id=p.id AND q.state->>'make-lifeline'='true'
                AND n.origin LIKE 'https://%.invalid' AND EXISTS(
                  SELECT FROM jsonb_array_elements(p.settings->'connections') c
                   WHERE (c->>'server_id')::bigint=m.node_id AND (c->>'enabled')::bool))
              AS members FROM imperia_pools p WHERE p.settings->>'pool_kind'='lifeline'
              AND p.settings->>'lifeline_enabled'='true' ORDER BY p.id LIMIT 1""")
        if not row:
            return []
        eligible = [k for k in row["members"] if f"n{k}" not in self.unavailable]
        key = select_nodes({1: eligible}, await fleet.loads(conn, at), {}).get(1)
        if not key:
            return []
        source = Source(
            f"service{key}",
            row["label"],
            f"https://service{key}.invalid",
            "lifeline",
            uuid4(),
            node_id=key,
            pool=json.loads(row["settings"]),
            profile={"inbounds": [dict(id=1, protocol="vless", network="ws", path="/lifeline")]},
        )
        profiles = await aggregate([source], transport=self.transport([source]))
        if len(profiles) != 2:
            return []
        restricted = profiles[1]
        proxy = restricted["outbounds"][0]
        restricted["outbounds"].append(dict(tag="deny", protocol="blackhole", settings={}))
        restricted["routing"] = {
            "rules": [
                dict(type="field", domain=["geosite:telegram"], outboundTag=proxy["tag"]),
                dict(type="field", ip=["geoip:telegram"], outboundTag=proxy["tag"]),
                dict(type="field", network="tcp,udp", outboundTag="deny"),
            ]
        }
        return [restricted]

    def transport(self, sources: list[Source]) -> httpx.MockTransport:
        """Full 3x-ui-style responses; these hosts never reach DNS or a network socket."""
        routes = {source.url: source for source in sources}

        def reply(request):
            source = routes.get(str(request.url))
            if request.method != "GET" or not source:
                return httpx.Response(404)
            profile = source.profile
            outputs = []
            entries = profile.get("inbounds", [])
            if profile.get("is_origin"):
                entries = [
                    dict(id=k, network="xhttp", path=f"/exit-{k}") for k in profile["active_exits"]
                ]
            elif not entries:
                entries = [dict(id=1, network="tcp")]
            for item in entries:
                if not item.get("enabled", True):
                    continue
                key = item["id"]
                proto = item.get("protocol", "vless")
                stream = {"network": item["network"]}
                if item.get("security"):
                    stream["security"] = item["security"]
                if item.get("path"):
                    stream[item["network"] + "Settings"] = {"path": item["path"]}
                creds = (
                    {"id": str(source.client_uuid), "encryption": "none"}
                    if proto in ("vless", "vmess")
                    else {"password": source.password}
                )
                outputs.append(
                    {
                        "remarks": "Simulated panel",
                        "inboundId": key,
                        "inbounds": [{"tag": "panel-only", "protocol": "http"}],
                        "routing": {"domainStrategy": "AsIs"},
                        "outbounds": [
                            {
                                "tag": "proxy",
                                "protocol": proto,
                                "settings": {
                                    "address": f"{source.node}.invalid",
                                    "port": item.get("panel_port") or 443,
                                    **creds,
                                },
                                "streamSettings": stream,
                            },
                            {"tag": "direct", "protocol": "freedom"},
                            {"tag": "block", "protocol": "blackhole"},
                        ],
                    }
                )
            return httpx.Response(200, json=outputs)

        return httpx.MockTransport(reply)
