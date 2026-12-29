"""Read-only diagnostic of UTC connection and column types."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core import db  # noqa: E402

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("diag_time")

# (таблица, колонка) — смотрим САМУЮ СВЕЖУЮ запись: она заведомо «только что».
_TARGETS = [
    ("payments", "created_at"),
    ("transactions", "created_at"),
    ("devices", "created_at"),
    ("users", "created_at"),
    ("audit_log", "ts"),
    ("subscription_telemetry", "created_at"),
    ("notification_log", "sent_at"),
]


async def main() -> None:
    print(f"UTC {datetime.now(UTC).isoformat()}")
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        tz = await conn.fetchval("SHOW TimeZone")
        print(f"PostgreSQL {tz}")
        for table, col in _TARGETS:
            row = await conn.fetchrow(
                f"SELECT pg_typeof(MAX({col}))::text AS kind, MAX({col}) AS latest FROM {table}")
            if row["kind"] != "timestamp with time zone":
                log.warning("Unexpected type %s.%s %s", table, col, row["kind"])
            value = row["latest"]
            print(f"{table}.{col} {row['kind']} {value.isoformat() if value else '—'}")
    await db.close_pool()


if __name__ == "__main__":
    os.environ.setdefault("SIHA_DIAG", "1")
    asyncio.run(main())
