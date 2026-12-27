"""Разовый тест: создать N месячных СВОБОДА-ключей задним числом для проверки
продления + сброса трафика + переноса докупки.

Создаёт через штатный `device_service.add_device` (реальный провижн на origin +
списание по сетке), затем backdate'ит `expires_at`, чтобы продление наступило в
ближайший прогон sihabypass. По умолчанию:
  • USER_ID=5, COUNT=3, тариф — первый month+is_bypass (СВОБОДА), user_count=1;
  • expires_at = 2026-09-15 12:00 UTC (как «куплено 15 августа»): прогон 15-го в
    05:00 ещё keep (12:00 не наступил), прогон 16-го в 05:00 → renew (списание +
    сброс + перенос). Так виден точный якорь.

Переопределить: env TEST_USER_ID / TEST_COUNT / TEST_EXPIRES (ISO, напр.
2026-09-15T12:00:00+00:00).

Запуск (нужен credstore):
  sudo systemctl start sihabackfill@make_test_bypass_keys
  journalctl -u sihabackfill@make_test_bypass_keys --since "1 min ago" --no-pager
"""

import asyncio
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core import db  # noqa: E402
from stores import device_service, users_store  # noqa: E402

logging.basicConfig(level=config.LOG_LEVEL,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("make_test_bypass_keys")

_USER_ID = int(os.getenv("TEST_USER_ID") or 5)
_COUNT = int(os.getenv("TEST_COUNT") or 3)
_EXPIRES = os.getenv("TEST_EXPIRES") or "2026-09-15T12:00:00+00:00"


async def main() -> None:
    expires = datetime.fromisoformat(_EXPIRES)
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            plan = await conn.fetchrow(
                "SELECT id, name FROM plans "
                "WHERE COALESCE(billing_period,'day')='month' "
                "  AND COALESCE(is_bypass,FALSE)=TRUE AND is_active=TRUE "
                "ORDER BY id LIMIT 1")
            if not plan:
                print("Нет активного месячного is_bypass тарифа (СВОБОДА) — "
                      "нечего создавать.")
                return
            plan_id, plan_name = plan["id"], plan["name"]
            bal = await conn.fetchval(
                "SELECT (balance_main+balance_bonus)::float8 FROM users "
                "WHERE user_id=$1", _USER_ID)
        log.info("Тариф %s (id=%s), user=%s, баланс=%.2f, создаю %d ключ(а/ей), "
                 "expires_at=%s", plan_name, plan_id, _USER_ID, bal or 0.0,
                 _COUNT, expires.isoformat())

        created = []
        for i in range(1, _COUNT + 1):
            async with pool.acquire() as conn:
                res = await device_service.add_device(
                    conn, _USER_ID, name=f"ТЕСТ месяц {i}", os="Android",
                    plan_id=plan_id, user_count=1,
                )
                dev_id = res["device_id"]
                await conn.execute(
                    "UPDATE devices SET expires_at=$1 WHERE id=$2", expires, dev_id)
                row = await conn.fetchrow(
                    "SELECT u.user_short, d.device_short FROM devices d "
                    "JOIN users u ON u.user_id=d.user_id WHERE d.id=$1", dev_id)
            email = users_store.email_for_device(
                row["user_short"], row["device_short"])
            created.append((dev_id, email, res.get("sub_url")))
            log.info("создан #%d dev=%s email=%s expires=%s", i, dev_id, email,
                     expires.isoformat())
    finally:
        await db.close_pool()

    print("\n=== Созданы тест-ключи (месячные, backdated) ===")
    for i, (dev_id, email, url) in enumerate(created, 1):
        print(f"{i}. {email}  dev={dev_id}\n   sub: {url}")
    print(f"\nВсе expires_at={expires.isoformat()}. Продление ожидается в первый "
          "прогон sihabypass ПОСЛЕ этого времени (05:00). BYPASS_BILLING_ENABLED "
          f"= {config.BYPASS_BILLING_ENABLED}.")


if __name__ == "__main__":
    asyncio.run(main())
