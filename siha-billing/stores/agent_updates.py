"""Bounded fleet updates. Only operator-bound destinations can receive the fixed update verb."""

import asyncio
from dataclasses import dataclass
from pathlib import Path
import re
from uuid import uuid4


@dataclass(frozen=True)
class AgentTarget:
    origin: str
    host: str
    port: int
    identity: Path
    known_hosts: Path
    release_origin: str

    def __post_init__(self):
        if not re.fullmatch(
            r"https://[a-z0-9.-]+(?::[0-9]{1,5})?(/[a-zA-Z0-9_-]+)*/?", self.release_origin
        ):
            raise ValueError("Invalid trusted HTTPS release origin")
        if not self.known_hosts.is_absolute() or not self.identity.is_absolute():
            raise ValueError("Explicit operator SSH identity and host pins required")

    async def update(self):
        # Import only on a provisioned target. Library discovery can spawn helpers on Linux.
        import asyncssh

        # The operator pins the release source. No shell text, URLs,
        # SSH credentials or host overrides come from the dashboard or legacy config.
        async with asyncssh.connect(
            self.host,
            port=self.port,
            username="imperia-update",
            config=None,
            known_hosts=str(self.known_hosts),
            client_keys=[str(self.identity)],
            agent_path=None,
            preferred_auth="publickey",
            connect_timeout=5,
        ) as connection:
            result = await connection.run(
                "update-agent " + self.release_origin, check=False, timeout=8
            )
            return result.exit_status == 0


async def dispatch(rows, bindings, *, parallel=10, timeout=12):
    gate = asyncio.Semaphore(parallel)

    async def one(row):
        if not row["enabled"]:
            return "disabled"
        target = bindings.get(row["id"])
        if row["origin"].endswith(".invalid"):
            return "simulated"
        if not target or target.origin != row["origin"]:
            return "isolated"
        async with gate:
            try:
                success = await asyncio.wait_for(target.update(), timeout)
                return "updated" if success else "failed"
            except TimeoutError:
                return "timeout"
            except Exception:
                # Do not place hostnames, raw SSH replies or paths in the audit response.
                return "failed"

    return await asyncio.gather(*(one(row) for row in rows))


async def latest(db, run_id=None):
    run = await db.fetchrow(
        """SELECT id,started_at,finished_at FROM imperia_agent_runs
           WHERE $1::uuid IS NULL OR id=$1 ORDER BY started_at DESC LIMIT 1""",
        run_id,
    )
    if not run:
        return {"run": None, "items": []}
    rows = await db.fetch(
        "SELECT node_id,label,outcome FROM imperia_agent_results WHERE run_id=$1 ORDER BY node_id",
        run["id"],
    )
    return {"run": dict(run), "items": [dict(row) for row in rows]}


async def cascade(db, items, bindings, operator):
    """Update primary targets, then relay the signed release via each configured exit."""
    from core import node_ssh
    from stores import node_runtime as runtime, node_orchestrator as plan

    results = {}
    for demo in (True, False):
        with runtime.session(db, items, operator, demo) as ctx:

            async def primary(s, demo=demo):
                if not s["enabled"]:
                    return "disabled"
                if not demo and not getattr(operator, "ssh", {}).get(s["id"]):
                    target = bindings.get(s["id"])
                    if (
                        not target
                        or target.host != (s["ssh_host"] or s["host"])
                        or target.port != (s["ssh_port"] or 22)
                    ):
                        return "isolated"
                    async with ctx.gate:
                        return (await dispatch([s], bindings))[0]
                release = runtime.config.NODE_DEPLOY_BASE_URL or (
                    "https://release.invalid" if demo else ""
                )
                if not release:
                    return "isolated"
                try:
                    r = await asyncio.wait_for(node_ssh.run(s, "update-agent", release), timeout=30)
                except TimeoutError:
                    return "timeout"
                if r.error == "isolated":
                    return "isolated"
                return ("simulated" if demo else "updated") if r.ok else "failed"

            async def relay(s, demo=demo):
                if results[s["id"]] not in ("simulated", "updated"):
                    return results[s["id"]]
                try:
                    if not s.get("via_exit", True) and -s["id"] in getattr(operator,"ssh",{}):
                        back = plan._bek_pseudo_server(s["id"],s["bek_host"],s["bek_ssh_port"])
                        result = await node_ssh.run(back, "update-agent", runtime.config.NODE_DEPLOY_BASE_URL)
                        return "updated" if result.ok else "failed"
                    r = await asyncio.wait_for(
                        plan.update_agent_bek(
                            s["bek_host"], s["bek_ssh_port"], via_exit_id=s["id"]
                        ),
                        timeout=65,
                    )
                except TimeoutError:
                    return "timeout"
                return ("simulated" if demo else "updated") if r["ok"] else "failed"

            primaries = await asyncio.gather(
                *(primary(s) for s in ctx.nodes.values()), return_exceptions=True
            )
            for k, v in zip(ctx.nodes, primaries, strict=True):
                results[k] = v if isinstance(v, str) else "failed"
            backs = [s for s in ctx.nodes.values() if s["bek_host"]]
            replies = await asyncio.gather(*(relay(s) for s in backs), return_exceptions=True)
            for s, v in zip(backs, replies, strict=True):
                results[-s["id"]] = v if isinstance(v, str) else "failed"
            await runtime.flush(ctx)
    return results


async def update_all(db, actor, bindings, operator=None):
    # Serialize admission only. Do not retain a pool connection during parallel updates.
    key = uuid4()
    async with db.acquire() as conn, conn.transaction():
        from stores import fleet, node_runtime

        await conn.execute(fleet.LOCK)
        await node_runtime.ensure_idle(conn)
        items = await node_runtime.inventory(conn)
        rows = list(items.values())
        rows.extend(
            dict(r, id=-r["id"], label=r["label"] + " → " + (r["profile"]["bek_name"] or "Бек"))
            for r in items.values()
            if r["profile"]["bek_host"]
        )
        if not rows:
            raise ValueError("No nodes")
        await conn.execute(
            """WITH expired AS (
                UPDATE imperia_agent_runs SET finished_at=clock_timestamp()
                WHERE finished_at IS NULL AND started_at < now() - interval '5 minutes' RETURNING id)
               UPDATE imperia_agent_results SET outcome='interrupted'
               WHERE run_id IN (SELECT id FROM expired) AND outcome='pending'"""
        )
        if await conn.fetchval(
            "SELECT EXISTS(SELECT FROM imperia_agent_runs WHERE finished_at IS NULL)"
        ):
            raise ValueError("Already running")
        await conn.execute("INSERT INTO imperia_agent_runs(id,actor) VALUES($1,$2)", key, actor)
        await conn.executemany(
            """INSERT INTO imperia_agent_results(run_id,node_id,revision,label,outcome)
               VALUES($1,$2,$3,$4,'pending')""",
            [(key, r["id"], r["revision"], r["label"]) for r in rows],
        )
    results = await cascade(db, items, bindings, operator)
    async with db.acquire() as conn, conn.transaction():
        await conn.executemany(
            """UPDATE imperia_agent_results AS r SET outcome=CASE WHEN EXISTS(
                  SELECT FROM imperia_nodes n WHERE n.id=abs(r.node_id) AND n.revision=r.revision)
                  THEN $3 ELSE 'changed' END WHERE run_id=$1 AND node_id=$2 AND outcome='pending'""",
            [(key, row["id"], results[row["id"]]) for row in rows],
        )
        await conn.execute(
            "UPDATE imperia_agent_runs SET finished_at=clock_timestamp() WHERE id=$1", key
        )
    return await latest(db, key)
