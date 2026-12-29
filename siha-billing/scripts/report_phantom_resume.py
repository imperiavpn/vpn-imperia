"""Разовый отчёт + возврат ОШИБОЧНЫХ ДВОЙНЫХ списаний активации/возобновления
(эпик «ленивая активация», инцидент 2026-10-12).

Контекст бага (исправлен коммитом «возобновление паузы/стопа — по /sub»):
  1. Топап/правка баланса МГНОВЕННО возобновляли приостановленную/pending подписку
     («Возобновление месячной подписки»), а затем первый /sub списывал её ЕЩЁ раз
     («Активирована подписка») → месячная списывалась дважды (200₽+200₽).
  2. Отчёт `report_unactivated_devices` (REPORT_APPLY) сбрасывал в pending уже
     активированные, но «не выходившие в сеть» подписки (last_online_at IS NULL) —
     следующий /sub активировал их ПОВТОРНО (ещё одна «Активирована подписка»).

Сигнатура фантома (обе причины): у ОДНОЙ подписки (device_short) в УЗКОМ окне есть
≥2 списания из набора {«Активирована подписка <short>», «Возобновление месячной
подписки» (short в описании)}. Корректным считаем ОДИН (наибольший по сумме — он
покрывает больше: полный день / месяц), остальное — к возврату: Σ − max.

Окно (анти-false-positive): считаем двойным только если ВСЕ списания подписки
укладываются в `PHANTOM_WINDOW_HOURS` (деф. 24ч) И созданы не раньше `PHANTOM_AFTER`
(деф. 2026-10-11). Так легитимная пара «активация давно + кнопка Возобновить спустя
недели» (разнесены по времени) НЕ попадает под возврат.

Одиночные «Возобновление месячной подписки» в окне (напр. топап возобновил РЕАЛЬНО
приостановленную месячную без второго заряда) — НЕ возвращаем автоматически, лишь
выводим в секцию «на ручную проверку» (оставил юзер подписку или нет — решает владелец).

Запуск (prod) — через systemd (иначе config.py не получит секреты из credstore):
  sudo cp scripts/systemd/sihabackfill@.service /etc/systemd/system/ && \
    sudo systemctl daemon-reload
  # DRY-RUN (только отчёт, ничего не возвращает):
  sudo systemctl start sihabackfill@report_phantom_resume
  journalctl -u sihabackfill@report_phantom_resume --since "2 min ago" --no-pager
  # ВЕРНУТЬ (зачислить возврат на основной баланс) — передать env:
  sudo systemctl set-environment REPORT_APPLY=true
  sudo systemctl start sihabackfill@report_phantom_resume
  sudo systemctl unset-environment REPORT_APPLY

Идемпотентность: перед возвратом проверяем, что у юзера ещё НЕТ транзакции
«Возврат ошибочного списания» в окне (>= PHANTOM_AFTER) — повторный прогон НЕ
зачислит второй раз. Возврат идёт на ОСНОВНОЙ баланс (реальные деньги), отдельной
записью type='income' с перечнем подписок в описании. Ничего не удаляет.
"""

import asyncio
import logging
import os
import sys
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

# scripts/ → корень проекта на уровень выше.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core import db  # noqa: E402
from stores import users_store  # noqa: E402


logging.basicConfig(
    level=config.LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("report_phantom_resume")


_REFUND_TITLE = "Возврат ошибочного списания"

# Списания активации/возобновления в окне. amount_num отрицателен (expense).
_SQL = """
SELECT t.id, t.user_id, COALESCE(u.user_short, '—') AS user_short,
       t.title, COALESCE(t.description, '') AS description,
       t.amount_num::float8 AS amt, t.created_at
  FROM transactions t
  JOIN users u ON u.user_id = t.user_id
 WHERE t.type = 'expense'
   AND t.created_at >= $1
   AND ( t.title LIKE 'Активирована подписка %'
         OR t.title = 'Возобновление месячной подписки' )
 ORDER BY t.user_id, t.created_at
"""


def _device_short(title: str, description: str) -> str:
    """device_short из транзакции: у «Активирована подписка <short>» — последнее
    слово заголовка; у «Возобновление месячной подписки» — первое слово описания
    (`<short> — тариф ...`). Фолбэк — пусто (в группировку не попадёт)."""
    t = (title or "").strip()
    if t.startswith("Активирована подписка"):
        parts = t.split()
        return parts[-1] if len(parts) >= 3 else ""
    if t == "Возобновление месячной подписки":
        d = (description or "").strip()
        return d.split()[0] if d else ""
    return ""


def phantom_refund(charges: list[dict], window_hours: float) -> float:
    """Σ − max по магнитудам списаний подписки, ЕСЛИ их ≥2 и все укладываются в
    окно (span ≤ window_hours). Иначе 0 (одиночное / разнесённые = легитимно).
    charges — [{amt<0, created_at}]. Чистая (тест = бой)."""
    if len(charges) < 2:
        return 0.0
    times = [c["created_at"] for c in charges]
    span_h = (max(times) - min(times)).total_seconds() / 3600.0
    if span_h > window_hours:
        return 0.0
    mags = sorted(abs(float(c["amt"] or 0)) for c in charges)
    return round(sum(mags) - mags[-1], 2)   # оставляем наибольший заряд


async def main() -> None:
    apply = str(os.environ.get("REPORT_APPLY", "")).strip().lower() in (
        "1", "true", "yes", "on")
    after_raw = os.environ.get("PHANTOM_AFTER", "2026-10-11")
    # ⚠️ transactions.created_at — TIMESTAMP (БЕЗ tz, наивный UTC: CURRENT_TIMESTAMP
    # пишется наивно). Параметр asyncpg для timestamp-колонки ОБЯЗАН быть НАИВНЫМ
    # datetime (строку / tz-aware asyncpg отвергает) → парсим и снимаем tz, если есть.
    try:
        after = datetime.fromisoformat(after_raw)
    except ValueError:
        after = datetime(2026, 10, 11)
    after = after.astimezone(UTC) if after.tzinfo else after.replace(tzinfo=UTC)
    window_h = float(os.environ.get("PHANTOM_WINDOW_HOURS", "24"))

    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            rows = [dict(r) for r in await conn.fetch(_SQL, after)]
            log.info("Списаний активации/возобновления с %s: %d (окно двойного %gч)",
                     after_raw, len(rows), window_h)

            # Группируем по (user_id, device_short).
            groups: dict[tuple, list[dict]] = defaultdict(list)
            for r in rows:
                short = _device_short(r["title"], r["description"])
                if not short:
                    continue
                groups[(r["user_id"], short)].append(r)

            per_user_refund: dict[int, float] = defaultdict(float)
            per_user_detail: dict[int, list[str]] = defaultdict(list)
            per_user_short: dict[int, str] = {}
            review: list[dict] = []   # одиночные «Возобновление месячной» (ручная проверка)

            for (uid, short), chs in sorted(groups.items()):
                per_user_short[uid] = chs[0]["user_short"]
                refund = phantom_refund(chs, window_h)
                if refund > 0:
                    per_user_refund[uid] += refund
                    kinds = ", ".join(
                        f"{c['created_at']:%d.%m %H:%M} {abs(float(c['amt'] or 0)):.2f}₽"
                        for c in chs)
                    per_user_detail[uid].append(f"{short}: {kinds} → возврат {refund:.2f}₽")
                elif (len(chs) == 1
                      and chs[0]["title"] == "Возобновление месячной подписки"):
                    review.append({"user_id": uid, "user_short": chs[0]["user_short"],
                                   "short": short, "amt": abs(float(chs[0]["amt"] or 0)),
                                   "at": chs[0]["created_at"]})

            # ── Отчёт: двойные списания (к возврату) ──
            total = round(sum(per_user_refund.values()), 2)
            log.info("─" * 60)
            log.info("ДВОЙНЫЕ списания (к возврату): юзеров %d, сумма %.2f₽",
                     len(per_user_refund), total)
            for uid in sorted(per_user_refund):
                log.info("  uid=%s (%s): возврат %.2f₽", uid, per_user_short.get(uid, "—"),
                         round(per_user_refund[uid], 2))
                for d in per_user_detail[uid]:
                    log.info("      %s", d)

            # ── Секция «на ручную проверку»: одиночные месячные возобновления ──
            if review:
                log.info("─" * 60)
                log.info("Одиночные «Возобновление месячной подписки» в окне "
                         "(НЕ возвращаем авто — решает владелец): %d", len(review))
                for v in review:
                    log.info("      uid=%s (%s) %s: %.2f₽ @ %s",
                             v["user_id"], v["user_short"], v["short"], v["amt"],
                             f"{v['at']:%d.%m %H:%M}")

            # ── Применение возврата ──
            if not apply:
                log.info("─" * 60)
                log.info("DRY-RUN: ничего не зачислено. Для возврата — REPORT_APPLY=true.")
                return

            refunded_users = 0
            refunded_sum = 0.0
            for uid in sorted(per_user_refund):
                amt = round(per_user_refund[uid], 2)
                if amt <= 0:
                    continue
                # Идемпотентность: уже возвращали в этом окне → пропуск.
                already = await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM transactions WHERE user_id=$1 "
                    "AND title=$2 AND created_at >= $3)",
                    uid, _REFUND_TITLE, after)
                if already:
                    log.info("  uid=%s: возврат уже был (пропуск, идемпотентно)", uid)
                    continue
                desc = "; ".join(per_user_detail[uid])[:900]
                await users_store.add_balance(
                    conn, int(uid), amt, _REFUND_TITLE,
                    f"Двойное списание активации/возобновления (10.12): {desc}")
                refunded_users += 1
                refunded_sum = round(refunded_sum + amt, 2)
                log.info("  uid=%s: возвращено %.2f₽ на основной баланс", uid, amt)
            log.info("ПРИМЕНЕНО: возвращено %d юзерам на сумму %.2f₽",
                     refunded_users, refunded_sum)
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
