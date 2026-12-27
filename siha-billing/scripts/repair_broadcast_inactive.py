"""Разовый ремонт: снять ЛОЖНЫЙ is_inactive, выставленный БАГОМ рассылки.

Контекст (боевой баг окт-2026): `workers/broadcast.py` слал Telegram `chat_id =
users.user_id` (ВНУТРЕННИЙ ключ, компактнут 1..N — см. compact_user_ids), а не
`users.tg_id` (реальный Telegram-id). Telegram отвечал «chat not found» КАЖДОМУ,
а код считал это «фатальным» → `mark_inactive` пометил РЕАЛЬНЫХ живых юзеров как
is_inactive. Из-за этого в рассылке «осталось» лишь несколько свежих юзеров
(ещё не помеченных), и они тоже выкашивались.

Фикс в коде уже: шлём в tg_id, а «chat not found» больше НЕ метит is_inactive
(`notifications.classify_tg_send_error` → 'unreachable'). Этот скрипт лечит УЖЕ
нанесённый урон: сбрасывает `is_inactive=FALSE` + `broadcast_failures=0` у всех
НЕ удалённых юзеров С tg_id. Следующая (уже исправленная) рассылка их переоценит:
кто реально заблокировал бота → снова is_inactive (корректно, по 403 'blocked');
валидные → получат сообщение.

Идемпотентно (повторный прогон просто не найдёт is_inactive=TRUE). Затрагивает
ТОЛЬКО юзеров с tg_id (кому вообще шлётся ТГ-рассылка); email/google-only не
трогает. Балансы/устройства/платежи не трогает.

Запуск (prod) — через systemd (иначе config.py не получит секреты из credstore):
  sudo cp scripts/systemd/sihabackfill@.service /etc/systemd/system/ && \
    sudo systemctl daemon-reload
  # DRY-RUN (только посчитать, ничего не менять):
  sudo systemctl start sihabackfill@repair_broadcast_inactive
  journalctl -u sihabackfill@repair_broadcast_inactive --since "2 min ago" --no-pager
  # ПРИМЕНИТЬ (снять ложный is_inactive):
  sudo systemctl set-environment REPAIR_APPLY=true
  sudo systemctl start sihabackfill@repair_broadcast_inactive
  sudo systemctl unset-environment REPAIR_APPLY
"""

import asyncio
import logging
import os
import sys
from pathlib import Path

# scripts/ → корень проекта на уровень выше.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core import db  # noqa: E402


logging.basicConfig(
    level=config.LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("repair_broadcast_inactive")

# Кандидаты — живые (не удалены) юзеры С tg_id, помеченные inactive.
_SQL_COUNT = """
SELECT COUNT(*) FROM users
 WHERE is_deleted = FALSE AND tg_id IS NOT NULL AND is_inactive = TRUE
"""

_SQL_APPLY = """
UPDATE users
   SET is_inactive = FALSE, broadcast_failures = 0
 WHERE is_deleted = FALSE AND tg_id IS NOT NULL AND is_inactive = TRUE
RETURNING user_id
"""


async def main() -> None:
    apply = str(os.environ.get("REPAIR_APPLY", "")).strip().lower() in (
        "1", "true", "yes", "on",
    )
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            n = await conn.fetchval(_SQL_COUNT)
            log.info("Юзеров с tg_id, помеченных is_inactive: %d. apply=%s", n, apply)
            if apply:
                rows = await conn.fetch(_SQL_APPLY)
                log.info("ПРИМЕНЕНО: снят is_inactive + обнулён broadcast_failures "
                         "у %d юзеров. Запусти рассылку — дойдёт до живых, "
                         "реально заблокировавшие снова станут inactive по 403.",
                         len(rows))
            else:
                log.info("DRY-RUN: ничего не менял. Для применения — REPAIR_APPLY=true "
                         "(см. docstring).")
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
