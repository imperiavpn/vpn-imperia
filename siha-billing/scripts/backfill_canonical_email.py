"""REG-049: backfill users.canonical_email для существующих юзеров.

Запуск (на prod, из корня репо):
  /opt/vpn_billing/backend/venv/bin/python -m scripts.backfill_canonical_email

Что делает:
  1. Проходит по всем users WHERE email IS NOT NULL AND canonical_email IS NULL.
  2. Считает canonical через email_normalize.get_canonical_email.
  3. UPDATE users SET canonical_email = ... WHERE user_id = ...
  4. Параллельно собирает группы дубликатов по canonical_email — выводит
     список (user_id, original_email, canonical) для каждой группы > 1.

После работы скрипта:
  • Если дубликатов нет — выполнить:
      ALTER TABLE users ADD CONSTRAINT users_canonical_email_unique
        UNIQUE (canonical_email);
  • Если есть — Мухаммад разруливает вручную (soft_delete лишних, merge,
    etc.). Скрипт ничего не удаляет.

Идемпотентность: повторный запуск не пересчитывает уже заполненные строки.
Если нужно пересчитать после правки email_rules.json — сделать
  UPDATE users SET canonical_email = NULL;  -- осторожно!
и запустить заново.
"""

import asyncio
import logging
import sys
from collections import defaultdict
from pathlib import Path

# Скрипт лежит в scripts/, корень проекта на уровень выше — добавляем
# в sys.path чтобы импорты db/config/email_normalize работали.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core import db      # noqa: E402
from core.email_normalize import get_canonical_email  # noqa: E402


logging.basicConfig(
    level=config.LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("backfill_canonical_email")


async def main():
    pool = await db.get_pool()
    updated = 0
    skipped = 0
    by_canonical: dict[str, list[tuple[int, str]]] = defaultdict(list)

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT user_id, email FROM users
               WHERE email IS NOT NULL
                 AND email != ''
                 AND canonical_email IS NULL"""
        )
        log.info("К обработке: %d юзера(ов) с пустым canonical_email", len(rows))

        for r in rows:
            uid = r["user_id"]
            email = r["email"]
            canonical = get_canonical_email(email)
            if not canonical or "@" not in canonical:
                log.warning(
                    "Юзер %s: email %r → пустой canonical, пропускаем",
                    uid, email,
                )
                skipped += 1
                continue
            await conn.execute(
                "UPDATE users SET canonical_email = $1 WHERE user_id = $2",
                canonical, uid,
            )
            updated += 1

        # Собираем дубликаты по canonical_email из всей таблицы (включая
        # уже ранее обновлённые строки).
        all_filled = await conn.fetch(
            """SELECT user_id, email, canonical_email
               FROM users
               WHERE canonical_email IS NOT NULL"""
        )
        for r in all_filled:
            by_canonical[r["canonical_email"]].append(
                (int(r["user_id"]), r["email"])
            )

    duplicates = {c: items for c, items in by_canonical.items() if len(items) > 1}
    print()
    print("=== backfill_canonical_email итог ===")
    print(f"  обновлено: {updated}")
    print(f"  пропущено (невалидный email): {skipped}")
    print(f"  групп дубликатов canonical_email: {len(duplicates)}")

    if duplicates:
        print()
        print("ДУБЛИКАТЫ — разрулить вручную ПЕРЕД добавлением UNIQUE constraint:")
        for canonical, group in sorted(duplicates.items()):
            print(f"\n  canonical = {canonical}")
            for uid, email in group:
                print(f"    • user_id={uid:>10}  email={email}")
        print()
        print("После разрешения (soft_delete/merge лишних) выполни:")
        print("  ALTER TABLE users ADD CONSTRAINT users_canonical_email_unique")
        print("    UNIQUE (canonical_email);")
    else:
        print()
        print("Дубликатов нет. Можно безопасно добавить UNIQUE constraint:")
        print("  sudo -u postgres psql -d sihavpn -c \\")
        print("    'ALTER TABLE users ADD CONSTRAINT users_canonical_email_unique \\")
        print("       UNIQUE (canonical_email);'")


if __name__ == "__main__":
    asyncio.run(main())
