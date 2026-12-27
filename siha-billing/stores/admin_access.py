"""Database-backed Telegram grants and opaque sessions for the VPN Imperia admin app."""
from hashlib import sha256
import secrets

from core.admin_access import FULL, READ_ONLY, Principal


async def consume_launch(conn, launch_hash: bytes) -> bool:
    await conn.execute("DELETE FROM imperia_launches WHERE expires_at <= now()")
    return bool(await conn.fetchval(
        """INSERT INTO imperia_launches(launch_hash) VALUES ($1)
           ON CONFLICT DO NOTHING RETURNING true""", launch_hash,
    ))


async def open_session(conn, user: int, launch_hash: bytes) -> tuple[str, str] | None:
    token = "tg." + secrets.token_hex(32)
    async with conn.transaction():
        role = await conn.fetchval(
            "SELECT role FROM imperia_admins WHERE telegram_id=$1 FOR SHARE", user,
        )
        if not role or not await consume_launch(conn, launch_hash):
            return None
        await conn.execute("DELETE FROM imperia_admin_sessions WHERE expires_at <= now()")
        created = await conn.fetchval(
            """INSERT INTO imperia_admin_sessions(telegram_id,token_hash,launch_hash)
               VALUES ($1,$2,$3) ON CONFLICT (launch_hash) DO NOTHING RETURNING true""",
            user, sha256(token.encode()).digest(), launch_hash,
        )
        return (token, role) if created else None


async def identify(conn, token: str) -> Principal | None:
    row = await conn.fetchrow(
        """SELECT a.telegram_id, a.role FROM imperia_admin_sessions s
           JOIN imperia_admins a USING (telegram_id)
           WHERE s.token_hash=$1 AND s.expires_at > clock_timestamp()""", sha256(token.encode()).digest(),
    )
    return Principal(**row) if row else None


async def logout(conn, token: str):
    await conn.execute(
        "UPDATE imperia_admin_sessions SET telegram_id=NULL WHERE token_hash=$1",
        sha256(token.encode()).digest(),
    )


async def members(conn):
    rows = await conn.fetch(
        """SELECT telegram_id::text, role, changed_at FROM imperia_admins
           ORDER BY changed_at DESC, imperia_admins.telegram_id"""
    )
    return [dict(row) for row in rows]


async def change(conn, actor: Principal, target: int, old: str | None, new: str | None):
    """Serialize access edits, recheck the actor and reject stale edits from another window."""
    if actor.role != FULL or target == actor.telegram_id:
        raise PermissionError
    if old == new or any(role not in (None, FULL, READ_ONLY) for role in (old, new)):
        raise ValueError("Invalid change")
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(604183, 7)")
        lookup = "SELECT role FROM imperia_admins WHERE telegram_id=$1 FOR UPDATE"
        if actor.telegram_id is not None and await conn.fetchval(lookup, actor.telegram_id) != FULL:
            raise PermissionError
        if await conn.fetchval(lookup, target) != old:
            raise ValueError("Stale change")
        if new is None:
            # ON DELETE SET NULL prevents old sessions from becoming valid after a new grant.
            await conn.execute("DELETE FROM imperia_admins WHERE telegram_id=$1", target)
        elif old is None:
            await conn.execute("INSERT INTO imperia_admins(telegram_id,role) VALUES($1,$2)", target, new)
        else:
            if new == FULL:
                # A session issued with reduced privileges must never inherit elevation.
                await conn.execute(
                    "UPDATE imperia_admin_sessions SET telegram_id=NULL WHERE telegram_id=$1", target,
                )
            await conn.execute(
                "UPDATE imperia_admins SET role=$2,changed_at=clock_timestamp() WHERE telegram_id=$1",
                target, new,
            )
        await conn.execute(
            """INSERT INTO imperia_admin_events(actor_id,telegram_id,old_role,new_role)
               VALUES ($1,$2,$3,$4)""", actor.telegram_id, target, old, new,
        )
