"""VPN Imperia. Local schema owned by imperia_owner, no imports from other installations."""

import asyncio
import logging
from hashlib import sha256
from pathlib import Path

import asyncpg

from core import config, imperia

log = logging.getLogger("migrate")
BASELINE = Path(__file__).with_name("001_imperia.sql")


async def _seed_plans(conn) -> None:
    await conn.execute(
        """INSERT INTO plans (name, price_per_day, description, is_active, sort_order)
           VALUES ('Standard', $1, 'Стандартный тариф — день одного устройства', TRUE, 0)""",
        config.PRICE_PER_DEVICE,
    )


async def migrate(conn):
    async with conn.transaction():
        if not await conn.fetchval(
            "SELECT current_database() = $1 AND current_user = $2 "
            "AND current_setting('imperia.profile', true) = $3",
            imperia.DATABASE, imperia.OWNER, imperia.PROFILE,
        ):
            raise RuntimeError("Not a VPN Imperia local migration connection")
        await conn.execute("SELECT pg_advisory_xact_lock(604183)")
        await conn.execute("""
            CREATE SCHEMA IF NOT EXISTS imperia_meta;
            CREATE TABLE IF NOT EXISTS imperia_meta.migrations (
                version integer PRIMARY KEY, digest text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT now()
            );
        """)
        sql = BASELINE.read_text(encoding="utf-8")
        digest = sha256(sql.encode()).hexdigest()
        applied = await conn.fetchval("SELECT digest FROM imperia_meta.migrations WHERE version=1")
        if applied is not None:
            if digest != applied:
                raise RuntimeError("Applied baseline changed. Add a new migration.")
            log.info("001 already applied")
            return
        if await conn.fetchval("SELECT EXISTS (SELECT FROM pg_tables WHERE schemaname='public')"):
            raise RuntimeError("Fresh, empty VPN Imperia database required")
        await conn.execute(sql)
        await _seed_plans(conn)
        await conn.execute("INSERT INTO imperia_meta.migrations(version, digest) VALUES(1, $1)", digest)
        await conn.execute("""
            REVOKE CREATE ON SCHEMA public FROM PUBLIC;
            GRANT USAGE ON SCHEMA public TO imperia_app;
            GRANT MAINTAIN ON user_traffic_total, user_topup_stats TO imperia_app;
            GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO imperia_app;
            GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO imperia_app;
        """)


async def main():
    password = imperia.secret("OWNER_PASSWORD")
    if not password:
        raise RuntimeError("Initialize local storage first")
    conn = await asyncpg.connect(
        host=imperia.HOST, port=imperia.PG_PORT, database=imperia.DATABASE,
        user=imperia.OWNER, password=password, ssl=False,
    )
    try:
        await migrate(conn)
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
