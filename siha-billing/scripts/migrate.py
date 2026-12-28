"""VPN Imperia. Local schema owned by imperia_owner, no imports from other installations."""

import asyncio
import logging
from hashlib import sha256
from pathlib import Path

import asyncpg

from core import imperia, offline

offline.install()

log = logging.getLogger("migrate")
BASELINE = Path(__file__).with_name("001_imperia.sql")
MIGRATIONS = (
    BASELINE, BASELINE.with_name("002_subscriptions.sql"),
    BASELINE.with_name("003_checkout.sql"), BASELINE.with_name("004_billing.sql"),
    BASELINE.with_name("005_devices.sql"), BASELINE.with_name("006_draws.sql"),
    BASELINE.with_name("007_admin_access.sql"), BASELINE.with_name("008_api.sql"),
    BASELINE.with_name("009_retire_billing.sql"), BASELINE.with_name("010_identity.sql"),
    BASELINE.with_name("011_admin.sql"), BASELINE.with_name("012_fleet.sql"),
    BASELINE.with_name("013_orchestration.sql"),
)


def migration_scripts():
    for version, path in enumerate(MIGRATIONS, 1):
        sql = path.read_text(encoding="utf-8")
        yield version, sql, sha256(sql.encode()).hexdigest()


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
        rows = await conn.fetch("SELECT version, digest FROM imperia_meta.migrations ORDER BY version")
        if [row["version"] for row in rows] != list(range(1, len(rows) + 1)) or len(rows) > len(MIGRATIONS):
            raise RuntimeError("Unknown or incomplete migration history")
        for version, sql, digest in migration_scripts():
            if version <= len(rows):
                if rows[version - 1]["digest"] != digest:
                    raise RuntimeError(f"Applied migration {version:03} changed. Add a new migration.")
                continue
            if version == 1 and await conn.fetchval(
                "SELECT EXISTS (SELECT FROM pg_tables WHERE schemaname='public')"
            ):
                raise RuntimeError("Fresh, empty VPN Imperia database required")
            await conn.execute(sql)
            if version == 1:
                await conn.execute("""
                    REVOKE CREATE ON SCHEMA public FROM PUBLIC;
                    GRANT USAGE ON SCHEMA public TO imperia_app;
                    GRANT MAINTAIN ON user_traffic_total, user_topup_stats TO imperia_app;
                    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO imperia_app;
                    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO imperia_app;
                """)
            await conn.execute(
                "INSERT INTO imperia_meta.migrations(version, digest) VALUES($1, $2)", version, digest,
            )
            log.info("Applied migration %03d", version)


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
