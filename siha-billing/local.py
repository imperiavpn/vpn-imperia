"""Local-only storage and entry points for VPN Imperia (run from siha-billing)."""
import argparse
import asyncio
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

from core import imperia as env

DATA = env.HOME / "postgres"
KEYS = env.HOME / "secrets"
MARKER = env.HOME / "cluster-id"


def prepare():
    if env.HOME.resolve() != env.HOME:
        raise RuntimeError("Storage must be inside this checkout")
    env.HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    KEYS.mkdir(mode=0o700, exist_ok=True)
    if KEYS.resolve() != KEYS:
        raise ValueError("Invalid local credentials directory")
    for name in ("DB_PASS", "ADMIN_SECRET", "SESSION_SECRET", "ADMIN_PASSWORD",
                 "OWNER_PASSWORD", "REDIS_PASSWORD", "BOOTSTRAP_PASSWORD"):
        file = KEYS / name
        if not file.exists():
            with os.fdopen(os.open(file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
                print(secrets.token_hex(32), file=f)
        env.secret(name)
    redis_dir = env.HOME / "redis"
    redis_dir.mkdir(mode=0o700, exist_ok=True)
    if redis_dir.resolve() != redis_dir or (redis_dir / "redis.conf").is_symlink():
        raise ValueError("Invalid redis directory")
    # Run redis-server from redis_dir. No other redis.conf, database or persistence.
    (redis_dir / "redis.conf").write_text(
        f"bind {env.HOST}\nport {env.REDIS_PORT}\nprotected-mode yes\n"
        f"requirepass {env.secret('REDIS_PASSWORD')}\n"
        'databases 5\nsave ""\nappendonly no\ndbfilename imperia.rdb\n',
        encoding="ascii",
    )
    (redis_dir / "redis.conf").chmod(0o600)


def pg(binary, *args):
    pg_bin = os.getenv("IMPERIA_PG_BIN")
    exe = str(Path(pg_bin) / binary) if pg_bin else shutil.which(binary)
    if not exe:
        raise RuntimeError("Set IMPERIA_PG_BIN to the PostgreSQL 17 bin directory")
    clean = {k: v for k, v in os.environ.items() if not k.upper().startswith("PG")}
    subprocess.run([exe, "-D", str(DATA), *args], env=clean, check=True)


def check_cluster():
    if DATA.resolve() != DATA or not MARKER.is_file() or MARKER.read_text() != env.DATABASE:
        raise RuntimeError("Not a VPN Imperia cluster. Initialize a new local cluster first.")


def start():
    check_cluster()
    pg("pg_ctl", "-l", str(env.HOME / "postgres.log"), "-w", "start")


def stop():
    check_cluster()
    pg("pg_ctl", "-m", "fast", "-w", "stop")


async def bootstrap():
    import asyncpg

    for key in list(os.environ):
        if key.upper().startswith("PG"):
            os.environ.pop(key)
    conn = await asyncpg.connect(host=env.HOST, port=env.PG_PORT, ssl=False,
                                 database="postgres", user="imperia_bootstrap",
                                 password=env.secret("BOOTSTRAP_PASSWORD"))
    try:
        if Path(await conn.fetchval("SHOW data_directory")).resolve() != DATA:
            raise RuntimeError("Unexpected cluster")
        for role, key in [(env.OWNER, "OWNER_PASSWORD"), (env.APP_ROLE, "DB_PASS")]:
            # Constants and validated hex only. Do not print SQL containing passwords.
            await conn.execute(f"CREATE ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                               f"PASSWORD '{env.secret(key)}'")
        await conn.execute(f"CREATE DATABASE {env.DATABASE} OWNER {env.OWNER}")
        await conn.execute(f"REVOKE ALL ON DATABASE {env.DATABASE} FROM public")
        await conn.execute(f"GRANT CONNECT ON DATABASE {env.DATABASE} TO {env.APP_ROLE}")
        await conn.execute(f"ALTER DATABASE {env.DATABASE} SET imperia.profile = '{env.PROFILE}'")
    finally:
        await conn.close()


def initialize():
    if DATA.exists() or MARKER.exists():
        raise RuntimeError("Refusing to overwrite an existing cluster")
    prepare()
    pg("initdb", "-U", "imperia_bootstrap", "-A", "scram-sha-256",
       "--pwfile=" + str(KEYS / "BOOTSTRAP_PASSWORD"), "--encoding=UTF8", "--locale=C")
    with (DATA / "postgresql.conf").open("a", encoding="utf-8") as conf:
        conf.write(f"\nlisten_addresses = '{env.HOST}'\nport = {env.PG_PORT}\n"
                   "timezone = 'UTC'\nunix_socket_directories = ''\n")
    MARKER.write_text(env.DATABASE)
    start()
    try:
        asyncio.run(bootstrap())
    finally:
        stop()


async def verify_pg():
    from core import db

    conn = await db.connect()
    try:
        row = await conn.fetchrow("""
            SELECT current_user AS role, current_database() AS database,
                   current_setting('imperia.profile', true) AS profile,
                   has_schema_privilege('public', 'CREATE') AS can_create,
                   rolsuper, rolcreatedb, rolcreaterole
            FROM pg_roles WHERE rolname = current_user
        """)
        if tuple(row) != (env.APP_ROLE, env.DATABASE, env.PROFILE, False, False, False, False):
            raise RuntimeError("Wrong application role or permissions")
        for table in ("imperia_operations", "imperia_node_profiles", "imperia_node_catalog", "imperia_pools", "imperia_allocations", "imperia_agent_runs", "imperia_nodes", "users", "servers", "master_ips", "domain_pool",
                      "edge_domains", "cdn_fronts", "node_tokens",
                      "subscriptions", "subscription_periods", "subscription_orders", "subscription_checkouts",
                      "subscription_payments", "referral_entries", "subscription_access",
                      "subscription_devices", "simulated_device_clients",
                      "draw_awards", "draw_contacts", "draw_contact_events",
                      "imperia_admins", "imperia_admin_sessions", "imperia_admin_events",
                      "imperia_identity_links", "imperia_launches", "imperia_support_payloads", "support_threads",
                      "support_messages", "support_sessions"):
            if await conn.fetchval(f"SELECT EXISTS (SELECT FROM {table})"):
                raise RuntimeError(f"Expected an empty table: {table}")
        for name in ("plans", "devices", "payments", "transactions", "user_topup_stats", "promo_codes"):
            if await conn.fetchval("SELECT has_table_privilege($1::text, 'SELECT,INSERT,UPDATE,DELETE')", name):
                raise RuntimeError(f"Unexpected access to retired table: {name}")
        if await conn.fetchval("SELECT has_table_privilege('tariffs', 'INSERT')"):
            raise RuntimeError("Application role can publish tariffs")
        tx = conn.transaction()
        await tx.start()
        try:
            await conn.execute("INSERT INTO users (user_id) VALUES (123456)")
            await conn.execute("UPDATE users SET is_frozen = true WHERE user_id = 123456")
            await conn.execute("DELETE FROM users WHERE user_id = 123456")
        finally:
            await tx.rollback()
        print("Verified local PostgreSQL role, grants, empty registries and retired billing permissions.")
    finally:
        await conn.close()


async def verify_redis():
    from redis.asyncio import Redis

    for index in range(5):
        async with Redis(host=env.HOST, port=env.REDIS_PORT, db=index,
                         password=env.secret("REDIS_PASSWORD")) as client:
            if not await client.ping() or await client.dbsize():
                raise RuntimeError(f"Expected empty Redis DB {index}")
    print("Verified dedicated Redis and five empty databases.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["simulate", "prepare", "init", "start", "stop", "redis",
                                           "migrate", "check-pg", "check-redis", "web", "admin", "worker"])
    cmd = parser.parse_args().command
    if cmd == "simulate":
        from core import offline
        offline.install(isolated=True)
        os.environ["IMPERIA_PROCESS"] = "simulate"
        from core.simulation import exercise
        asyncio.run(exercise())
        return
    if cmd == "prepare":
        prepare()
        return
    if cmd in {"init", "start", "stop"}:
        {"init": initialize, "start": start, "stop": stop}[cmd]()
        return
    if cmd == "redis":
        prepare()
        if (env.HOME / "redis" / "imperia.rdb").exists():
            raise RuntimeError("Refusing to import a Redis snapshot")
        subprocess.run(["redis-server", "redis.conf"], cwd=env.HOME / "redis", check=True)
        return
    os.environ["IMPERIA_PROCESS"] = cmd
    if cmd != "check-redis":
        check_cluster()
    if not (KEYS / "REDIS_PASSWORD").is_file():
        parser.error("Initialize local storage first")
    from core import offline
    offline.install()
    if cmd == "migrate":
        from scripts import migrate
        asyncio.run(migrate.main())
    elif cmd == "check-pg":
        asyncio.run(verify_pg())
    elif cmd == "check-redis":
        asyncio.run(verify_redis())
    elif cmd in {"web", "admin"}:
        import uvicorn
        app = "api.web:app" if cmd == "web" else "api.admin_app:app"
        uvicorn.run(app, host=env.HOST, port=env.WEB_PORT + int(cmd == "admin"),
                    loop="asyncio", proxy_headers=False, access_log=(cmd == "admin"))
    elif cmd == "worker":
        from arq import run_worker
        from workers.arq_worker import WorkerSettings
        run_worker(WorkerSettings, handle_signals=sys.platform != "win32")


if __name__ == "__main__":
    main()
