"""Разовый бэкфилл devices.last_online_at из панелей (POST /clients/lastOnline).

Запуск (prod) — через systemd, чтобы config.py получил секреты из credstore
(прямой `venv/bin/python -m scripts.backfill_last_online` упадёт на валидации
секретов — standalone-CLI не видит credstore):
  # один раз установить шаблон:
  sudo cp scripts/systemd/sihabackfill@.service /etc/systemd/system/ && \
    sudo systemctl daemon-reload
  # запуск:
  sudo systemctl start sihabackfill@backfill_last_online
  journalctl -u sihabackfill@backfill_last_online --since "1 min ago" --no-pager
НЕ гонять через `systemctl edit --runtime sihamigrate` + `systemctl revert` —
revert снесёт постоянные drop-in'ы sihamigrate (monorepo-cwd/session-secret).

Обычно last_online_at пишет часовой traffic_collector (`collect_traffic`).
Этот скрипт заполняет колонку СРАЗУ — после первого деплоя фичи/миграции,
не дожидаясь крона. Идемпотентен и безопасен: обновляет только ВПЕРЁД (берём
максимум last-online среди всех панелей, не откатываем назад).

Ничего не удаляет и не трогает трафик — только пишет devices.last_online_at.
Fail-soft: сервер, чья панель не ответила / старая версия без эндпоинта, —
просто пропускается (в логе).
"""

import asyncio
import logging
import sys
from pathlib import Path

# scripts/ → корень проекта на уровень выше (для импортов core/stores/panel).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core import db  # noqa: E402
from panel import xray_api  # noqa: E402
from stores import server_store  # noqa: E402
from workers.traffic_collector import last_online_updates  # noqa: E402


logging.basicConfig(
    level=config.LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("backfill_last_online")

# Тот же резолв email → device, что в traffic_collector.collect_for_server.
_RESOLVE_SQL = """
    SELECT d.id AS device_id, u.user_id,
           (u.user_short || '_' || d.device_short) AS email
      FROM devices d JOIN users u ON u.user_id = d.user_id
     WHERE u.user_short IS NOT NULL AND d.device_short IS NOT NULL
       AND (u.user_short || '_' || d.device_short) = ANY($1::text[])
"""

_UPDATE_SQL = """
    UPDATE devices AS d SET last_online_at = v.ts
      FROM (SELECT unnest($1::text[]) AS id,
                   unnest($2::timestamptz[]) AS ts) v
     WHERE d.id = v.id
       AND (d.last_online_at IS NULL OR d.last_online_at < v.ts)
"""


async def main() -> None:
    pool = await db.get_pool()
    total = 0
    servers = await server_store.get_active_servers()
    if not servers:
        log.info("Активных серверов нет — нечего бэкфиллить")
        await db.close_pool()
        return
    try:
        for s in servers:
            srv = dict(s)
            name = srv.get("name") or f"#{srv.get('id')}"
            try:
                last_online = await xray_api.get_last_online(srv)
                if not last_online:
                    log.info("server %s: lastOnline пуст (старая панель / нет "
                             "клиентов) — пропуск", name)
                    continue
                emails = list(last_online.keys())
                async with pool.acquire() as conn:
                    rows = await conn.fetch(_RESOLVE_SQL, emails)
                    e2d = {r["email"]: (r["device_id"], r["user_id"])
                           for r in rows}
                    updates = last_online_updates(last_online, e2d)
                    if updates:
                        await conn.execute(
                            _UPDATE_SQL,
                            [u[0] for u in updates],
                            [u[1] for u in updates],
                        )
                    log.info("server %s: обновлено %s устройств "
                             "(%s emails в lastOnline, %s наших)",
                             name, len(updates), len(last_online), len(e2d))
                    total += len(updates)
            except Exception as e:
                log.exception("server %s: %s", name, e)
    finally:
        await db.close_pool()
    print(f"\n=== backfill_last_online итог: обновлено {total} устройств ===")


if __name__ == "__main__":
    asyncio.run(main())
