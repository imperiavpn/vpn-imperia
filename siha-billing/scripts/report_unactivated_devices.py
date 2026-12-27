"""Разовый отчёт: подписки, созданные при СТАРОЙ модели (списание при создании),
но по которым клиент ни разу реально не подключался → кандидаты на ручной возврат.

Контекст — эпик «ленивая активация» (списываем при первом /sub, не при создании).
За уже созданные подписки деньги списали при создании; те, которыми не
воспользовались, владелец возвращает вручную, а сами подписки переводим в
pending (activated_at=NULL) → спишутся при первом /sub (новая модель).

Сигнал «не воспользовались»: `last_online_at IS NULL` — устройство ни разу не
выходило в сеть (персистентный на устройстве, в отличие от телеметрии /sub,
которая живёт лишь ретеншн-окно). Для прозрачности в отчёт добавляется счётчик
строк subscription_telemetry (сколько раз дёргали /sub за окно ретеншна).

Запуск (prod) — через systemd (иначе config.py не получит секреты из credstore):
  sudo cp scripts/systemd/sihabackfill@.service /etc/systemd/system/ && \
    sudo systemctl daemon-reload
  # DRY-RUN (только отчёт, ничего не меняет):
  sudo systemctl start sihabackfill@report_unactivated_devices
  journalctl -u sihabackfill@report_unactivated_devices --since "2 min ago" --no-pager
  # ПРИМЕНИТЬ (пометить pending, чтобы спишались при первом /sub) — передать env:
  sudo systemctl set-environment REPORT_APPLY=true   # на это окно
  sudo systemctl start sihabackfill@report_unactivated_devices
  sudo systemctl unset-environment REPORT_APPLY

Пометка pending затрагивает ТОЛЬКО платные (NOT is_bonus) активные подписки без
выходов в сеть; бонусные/триальные и debug не трогаем. Идемпотентно (повторный
прогон не сломает — уже-pending не выбираются). Ничего не удаляет и не возвращает
деньги сам (возврат — вручную владельцем по этому списку).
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
log = logging.getLogger("report_unactivated_devices")


# Активные (activated_at NOT NULL — созданы при старой модели), ни разу не
# выходившие в сеть (last_online_at IS NULL), не debug. Телеметрия /sub —
# best-effort (LEFT JOIN count), показывает активность /sub за окно ретеншна.
_SQL = """
SELECT d.id, d.device_short, d.user_id, u.user_short,
       COALESCE(p.name, '—') AS plan_name,
       COALESCE(p.billing_period, 'day') AS billing_period,
       COALESCE(d.is_bonus, FALSE) AS is_bonus,
       d.created_at,
       EXTRACT(DAY FROM (NOW() - d.created_at))::int AS age_days,
       (SELECT COUNT(*) FROM subscription_telemetry t WHERE t.sub_id = d.id)
         AS sub_hits
  FROM devices d
  JOIN users u ON u.user_id = d.user_id
  LEFT JOIN plans p ON p.id = d.plan_id
 WHERE d.activated_at IS NOT NULL
   AND d.last_online_at IS NULL
   AND COALESCE(d.is_debug, FALSE) = FALSE
 ORDER BY COALESCE(d.is_bonus, FALSE), d.created_at
"""

# Пометка pending — только платные (NOT is_bonus) из выборки выше. Бонус/триал и
# debug не трогаем (за них не списывали / отдельный жизненный цикл).
_SQL_APPLY = """
UPDATE devices SET activated_at = NULL
 WHERE activated_at IS NOT NULL
   AND last_online_at IS NULL
   AND COALESCE(is_debug, FALSE) = FALSE
   AND COALESCE(is_bonus, FALSE) = FALSE
RETURNING id
"""


async def main() -> None:
    apply = str(os.environ.get("REPORT_APPLY", "")).strip().lower() in ("1", "true", "yes", "on")
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(_SQL)
            paid = [r for r in rows if not r["is_bonus"]]
            bonus = [r for r in rows if r["is_bonus"]]
            log.info("Неиспользованные подписки (ни одного выхода в сеть): "
                     "всего %d (платных %d, бонус/триал %d). apply=%s",
                     len(rows), len(paid), len(bonus), apply)
            log.info("%-6s %-10s %-10s %-10s %-7s %-6s %-5s %s",
                     "short", "user_id", "user", "тариф", "период", "бонус",
                     "/sub", "создана")
            for r in rows:
                log.info("%-6s %-10s %-10s %-10s %-7s %-6s %-5s %s (%dд назад)",
                         r["device_short"] or r["id"][:6], r["user_id"],
                         r["user_short"] or "—", (r["plan_name"] or "")[:10],
                         r["billing_period"], "да" if r["is_bonus"] else "нет",
                         r["sub_hits"], r["created_at"], r["age_days"])
            log.info("→ Платные к возврату (владелец возвращает ВРУЧНУЮ): %d шт.",
                     len(paid))
            if apply:
                updated = await conn.fetch(_SQL_APPLY)
                log.info("ПРИМЕНЕНО: %d платных подписок переведено в pending "
                         "(activated_at=NULL) — спишутся при первом /sub.",
                         len(updated))
            else:
                log.info("DRY-RUN: ничего не менял. Для пометки pending — "
                         "REPORT_APPLY=true (см. docstring).")
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
