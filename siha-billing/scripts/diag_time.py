"""Диагностика ВРЕМЕНИ (ТОЛЬКО ЧТЕНИЕ): в какой зоне лежат timestamp'ы в БД.

Зачем: колонки объявлены `TIMESTAMP` (без зоны), поэтому «что в них лежит»
определяется зоной СЕССИИ Postgres в момент записи (`CURRENT_TIMESTAMP`/`NOW()`
приводятся к ней) — и это невозможно понять по схеме. Код показывает время
ДВУМЯ способами: часть SQL делает `AT TIME ZONE 'UTC' AT TIME ZONE
'Europe/Moscow'` (считая, что в БД UTC), часть печатает колонку как есть.
Если в БД на самом деле МСК — первые дают +3 часа, если UTC — вторые дают −3.

Скрипт сравнивает СВЕЖИЕ записи ключевых таблиц с текущим временем и говорит,
какая трактовка верна. Ничего не меняет.

Запуск:
    sudo systemctl start sihabackfill@diag_time
    journalctl -u sihabackfill@diag_time --since "2 min ago" --no-pager
"""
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


def _verdict(delta_sec: float) -> str:
    """Свежая запись минус текущий UTC → трактовка (МСК = UTC+3).

    Окно узкое (±20 мин) НАМЕРЕННО: при ±1 ч запись, сделанная 4 часа назад,
    попадала в «UTC−3» и выглядела как баг (боевая ложная тревога на
    `audit_log`). Для редко пишущих таблиц вердикт честнее не выносить —
    сделай действие в админке и перезапусти скрипт.
    """
    win = 20 * 60
    age_h = -delta_sec / 3600          # насколько запись старше «сейчас по UTC»
    if abs(delta_sec) <= win:
        return "UTC  ✅ (совпадает с UTC-временем)"
    if abs(delta_sec - 3 * 3600) <= win:
        return "МСК  ⚠️ (опережает UTC на 3 часа)"
    if abs(delta_sec + 3 * 3600) <= win:
        return "UTC−3 ⚠️ (отстаёт от UTC на 3 часа)"
    return f"запись старая ({age_h:.1f} ч назад) — вердикт не выносим"


async def main() -> None:
    print("═══ Диагностика времени (только чтение) ═══")
    now_utc = datetime.now(UTC)
    print(f"Процесс (Python): TZ={time.tzname} "
          f"now()={datetime.now():%Y-%m-%d %H:%M:%S} "
          f"utcnow()={now_utc.replace(tzinfo=None):%Y-%m-%d %H:%M:%S}")
    print(f"Сейчас по МСК:    {(now_utc + timedelta(hours=3)).replace(tzinfo=None):%Y-%m-%d %H:%M:%S}")

    pool = await db.get_pool()
    async with pool.acquire() as conn:
        tz = await conn.fetchval("SHOW TimeZone")
        row = await conn.fetchrow(
            "SELECT now() AS tstz, now()::timestamp AS naive_session, "
            "(now() AT TIME ZONE 'UTC') AS naive_utc")
        print(f"\nPostgres: TimeZone сессии = {tz}")
        print(f"  now()                      = {row['tstz']}")
        print(f"  now()::timestamp (как пишет CURRENT_TIMESTAMP в TIMESTAMP-колонку) = "
              f"{row['naive_session']}")
        print(f"  now() AT TIME ZONE 'UTC'   = {row['naive_utc']}")
        print("\nСвежие записи (колонка → во что её трактовать):")
        for table, col in _TARGETS:
            try:
                val = await conn.fetchval(
                    f"SELECT MAX({col}) FROM {table}")       # noqa: S608 — наши литералы
            except Exception as e:                           # noqa: BLE001
                print(f"   • {table}.{col}: пропущено ({type(e).__name__})")
                continue
            if val is None:
                print(f"   • {table}.{col}: таблица пуста")
                continue
            naive = val.replace(tzinfo=None) if val.tzinfo else val
            delta = (naive - now_utc.replace(tzinfo=None)).total_seconds()
            print(f"   • {table}.{col}: последняя = {naive:%Y-%m-%d %H:%M:%S} → {_verdict(delta)}")

    print("\nВердикт выносится только по записям не старше ~20 минут — для редких "
          "таблиц сделай действие (платёж/вход в админку) и запусти скрипт снова.")
    print("Как читать: если ВСЕ свежие строки = «UTC ✅», то конвенция соблюдена и чинить "
          "надо места БЕЗ `AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Moscow'` (они показывают "
          "на 3 часа раньше). Если «МСК ⚠️» — наоборот: лишняя конверсия даёт +3 часа. "
          "Смешанный результат = часть путей пишет время не так, как остальные.")
    await db.close_pool()


if __name__ == "__main__":
    os.environ.setdefault("SIHA_DIAG", "1")
    asyncio.run(main())
