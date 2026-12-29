"""П.10 v3: очистка и baseline-reset для device_traffic_snapshots.

Проблема:
  Старые снапшоты накопили double-count из предыдущих версий коллектора.
  Восстановить корректную историю нельзя — 3x-ui не хранит cron-friendly
  архив. Единственный правильный путь — обнулить и стартовать с чистого
  листа.

Что делает:
  1. TRUNCATE device_traffic_snapshots.
  2. Забирает текущие счётчики xray через bulk `/panel/api/clients/list`.
  3. Bulk COPY baseline-снапшотов (delta=0) для всех активных клиентов
     на всех серверах — так следующий cron будет считать дельту ОТ этого
     момента, а не от 0.
  4. REFRESH user_traffic_total.

Идемпотентно (повторный запуск обнулит всё что накопилось между).

Запуск (из корня репо):
  /opt/vpn_billing/backend/venv/bin/python -m scripts.reset_traffic_snapshots
"""

from core.time_utils import utc_now
import asyncio
import logging
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config       # noqa: E402
from core import db           # noqa: E402
from stores import server_store # noqa: E402
from panel import xray_api     # noqa: E402

logging.basicConfig(
    level=config.LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("reset_traffic")


async def _process_server(pool, server_dict, now):
    """Забирает clients/list с одного сервера и возвращает baseline records."""
    server_name = server_dict.get("name") or f"#{server_dict.get('id')}"
    server_id = int(server_dict["id"])
    try:
        clients = await xray_api.get_all_clients_bulk(server_dict)
    except Exception as e:
        log.warning("server %s: get_all_clients_bulk failed: %s",
                    server_name, e)
        return server_name, []
    if not clients:
        log.info("server %s: clients/list пустой", server_name)
        return server_name, []
    emails = [c["email"] for c in clients]
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT d.id AS device_id, u.user_id,
                      (u.user_short || '_' || d.device_short) AS email
                 FROM devices d JOIN users u ON u.user_id = d.user_id
                WHERE u.user_short IS NOT NULL AND d.device_short IS NOT NULL
                  AND (u.user_short || '_' || d.device_short) = ANY($1::text[])""",
            emails,
        )
    email_to_device = {r["email"]: (r["device_id"], r["user_id"]) for r in rows}
    records = []
    for c in clients:
        mapped = email_to_device.get(c["email"])
        if not mapped:
            continue
        device_id, user_id = mapped
        records.append((
            device_id, server_id, int(user_id), now,
            int(c["up"]), int(c["down"]),
            0, 0,   # baseline: delta=0
        ))
    return server_name, records


async def main():
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        agg_count = await conn.fetchval(
            "SELECT COUNT(*) FROM device_traffic_snapshots"
        )
        log.info("До reset: %s снапшотов", agg_count)

        # TRUNCATE.
        await conn.execute(
            "TRUNCATE TABLE device_traffic_snapshots RESTART IDENTITY CASCADE"
        )
        log.info("device_traffic_snapshots очищена")
        # REFRESH MV (после truncate = 0 строк).
        mv_exists = await conn.fetchval(
            "SELECT to_regclass('user_traffic_total')"
        )
        if mv_exists:
            await conn.execute("REFRESH MATERIALIZED VIEW user_traffic_total")

    # П.11 fix: raw SQL отдавал encrypted api_token 'f1:gAAAA...',
    # который xray_api вставлял в Bearer as-is → 404. get_active_servers()
    # уже прогоняет api_token/password через crypto.decrypt().
    servers = await server_store.get_active_servers()

    # Параллельно опрашиваем серверы.
    now = utc_now()
    results = await asyncio.gather(
        *(_process_server(pool, dict(s), now) for s in servers)
    )
    total_records = []
    for name, records in results:
        log.info("server %s: baseline+%s", name, len(records))
        total_records.extend(records)

    # Bulk COPY всех baseline'ов одним statement'ом.
    if total_records:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.copy_records_to_table(
                    "device_traffic_snapshots",
                    records=total_records,
                    columns=("device_id", "server_id", "user_id", "captured_at",
                             "up_bytes", "down_bytes",
                             "delta_up_bytes", "delta_down_bytes"),
                )
            if mv_exists:
                await conn.execute("REFRESH MATERIALIZED VIEW user_traffic_total")

    print()
    print("=== reset_traffic_snapshots итог ===")
    print(f"  удалено:            {agg_count}")
    print(f"  baseline записано:  {len(total_records)}")
    print()
    print("Следующий cron traffic_collector зачтёт трафик с этого момента.")
    print("user_traffic_total обнулён — трафик в админке начнёт расти от 0.")


if __name__ == "__main__":
    asyncio.run(main())
