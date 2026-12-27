"""ВОЗВРАТ РАЗНИЦЫ ПРИ СНИЖЕНИИ ЦЕНЫ ТИРА (dry-run по умолчанию, дек-2026).

Зачем: сетку цен тарифа снизили (напр. 2 места стоили 350 ₽, стали 200 ₽) — тем,
кто УЖЕ оплатил текущий период по старой цене, надо вернуть переплату.

Правило возврата — чистая `bypass.tier_refund_amount` (тест=бой), два режима:
  • REFUND_MODE=actual (деф., безопасный) — вернуть «фактически списано за период
    минус новая цена тира». Считаем по ДЕНЬГАМ: кто платил по ещё более старой
    сетке или закрыл часть бонусом, получит ровно свою переплату;
  • REFUND_MODE=grid — вернуть разницу ПО ТАБЛИЦЕ (REFUND_OLD_TIERS минус новая
    сетка) всем подпискам тира, не глядя на фактические списания.

Начисление — существующей `users_store.add_balance` (основной баланс + запись
в историю), уведомление — существующей `notifications.notify_user`
(category="transactional": деньги → ЛК + Telegram + почта). Повторный запуск
НЕ задваивает: перед начислением берём атомарный claim в `notification_log`
(kind='tier_refund', ref_key='<device_id>:<ГГГГ-ММ>'; UNIQUE не даст второй раз).

Запуск (prod, через systemd — нужен credstore):
  sudo cp scripts/systemd/sihabackfill@.service /etc/systemd/system/ && sudo systemctl daemon-reload
  # 1) ПОСМОТРЕТЬ (ничего не меняет):
  sudo systemctl set-environment REFUND_PLAN=74
  sudo systemctl start sihabackfill@refund_tier_diff
  journalctl -u sihabackfill@refund_tier_diff --since "3 min ago" --no-pager
  # 2) ПРИМЕНИТЬ (после проверки отчёта):
  sudo systemctl set-environment REFUND_APPLY=true
  sudo systemctl start sihabackfill@refund_tier_diff
  sudo systemctl unset-environment REFUND_PLAN REFUND_APPLY

Переменные:
  REFUND_PLAN=<id тарифа>            — обязательно
  REFUND_TIERS="2:200,3:300,..."     — НОВАЯ сетка; пусто → берём текущую plans.price_tiers
  REFUND_OLD_TIERS="2:350,3:450,..." — СТАРАЯ сетка (нужна только для REFUND_MODE=grid)
  REFUND_MODE=actual|grid            — деф. actual
  REFUND_DAYS=<N>                    — окно поиска списаний; деф. с начала месяца (МСК)
  REFUND_MIN=1                       — не возвращать мелочь меньше N ₽
  REFUND_MAX=5000                    — ПРЕДОХРАНИТЕЛЬ: суммарный возврат больше → отказ
  REFUND_NOTIFY=true|false           — уведомлять юзера (деф. true)
  REFUND_APPLY=true                  — ПРИМЕНИТЬ (без неё — только отчёт)
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config, db, utils  # noqa: E402
from stores import bypass, notifications, users_store  # noqa: E402

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("refund_tier_diff")

SEP = "=" * 78
CLAIM_KIND = "tier_refund"
NOTIFY_KIND = "tier_refund_notify"


def _parse_grid(raw: str) -> dict:
    out: dict = {}
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        k, v = part.split(":", 1)
        try:
            out[str(int(k.strip()))] = float(v.strip())
        except (TypeError, ValueError):
            continue
    return out


def _money(x) -> str:
    return f"{float(x or 0):.2f}"


async def _claim(conn, user_id: int, ref_key: str) -> bool:
    """Атомарный claim «этой подписке возврат уже сделан» (как greeting_daily):
    UNIQUE(user_id, kind, ref_key) не даст вернуть дважды при повторном запуске."""
    got = await conn.fetchval(
        """INSERT INTO notification_log (user_id, kind, ref_key, channel, ok)
           VALUES ($1, $2, $3, 'refund', TRUE)
           ON CONFLICT (user_id, kind, ref_key) DO NOTHING
           RETURNING 1""",
        int(user_id), CLAIM_KIND, ref_key)
    return bool(got)


async def main() -> None:
    plan_id = (os.getenv("REFUND_PLAN") or "").strip()
    if not plan_id.isdigit():
        log.error("REFUND_PLAN=<id тарифа> не задан — нечего считать.")
        return
    plan_id = int(plan_id)
    mode = (os.getenv("REFUND_MODE") or "actual").strip().lower()
    if mode not in ("actual", "grid"):
        log.error("REFUND_MODE должен быть actual или grid, получено %r", mode)
        return
    apply_now = (os.getenv("REFUND_APPLY") or "").strip().lower() in ("1", "true", "yes")
    notify = (os.getenv("REFUND_NOTIFY") or "true").strip().lower() not in ("0", "false", "no")
    try:
        min_amount = float(os.getenv("REFUND_MIN", "1") or 1)
        max_total = float(os.getenv("REFUND_MAX", "5000") or 5000)
    except ValueError:
        log.error("REFUND_MIN/REFUND_MAX должны быть числами")
        return
    days = (os.getenv("REFUND_DAYS") or "").strip()
    new_grid_env = _parse_grid(os.getenv("REFUND_TIERS", ""))
    old_grid_env = _parse_grid(os.getenv("REFUND_OLD_TIERS", ""))

    pool = await db.create_pool()
    try:
        await _run(pool, plan_id=plan_id, mode=mode, apply_now=apply_now, notify=notify,
                   min_amount=min_amount, max_total=max_total, days=days,
                   new_grid_env=new_grid_env, old_grid_env=old_grid_env)
    finally:
        await pool.close()


async def _run(pool, *, plan_id, mode, apply_now, notify, min_amount, max_total,
               days, new_grid_env, old_grid_env) -> None:
    async with pool.acquire() as conn:
        plan = await conn.fetchrow(
            """SELECT id, name, COALESCE(billing_period,'day') AS bp,
                      price_tiers::text AS price_tiers
                 FROM plans WHERE id = $1""", plan_id)
        if not plan:
            log.error("Тариф #%s не найден", plan_id)
            return
        new_grid = new_grid_env or bypass.effective_tier_prices(plan["price_tiers"])
        if not new_grid:
            log.error("Нет НОВОЙ сетки: ни REFUND_TIERS, ни plans.price_tiers у тарифа #%s", plan_id)
            return
        if mode == "grid" and not old_grid_env:
            log.error("REFUND_MODE=grid требует REFUND_OLD_TIERS (старую сетку)")
            return

        if days.isdigit():
            window_sql = f"{utils.msk('t.created_at')} >= {utils.msk('NOW()')} - INTERVAL '{int(days)} days'"
            window_txt = f"последние {int(days)} дн."
        else:
            # Начало ТЕКУЩЕГО месяца по МСК (NOW() — timestamptz: один AT TIME ZONE
            # даёт локальное naive-время; колонки конвертим utils.msk).
            window_sql = (f"{utils.msk('t.created_at')} >= "
                          f"date_trunc('month', NOW() AT TIME ZONE '{utils.DISPLAY_TZ}')")
            window_txt = "с начала текущего месяца (МСК)"

        log.info(SEP)
        log.info("ТАРИФ #%s «%s» (%s) | режим=%s | окно=%s",
                 plan["id"], plan["name"], plan["bp"], mode, window_txt)
        log.info("НОВАЯ сетка: %s", ", ".join(
            f"{k}→{_money(v)}" for k, v in sorted(new_grid.items(), key=lambda x: int(x[0]))))
        if mode == "grid":
            log.info("СТАРАЯ сетка: %s", ", ".join(
                f"{k}→{_money(v)}" for k, v in sorted(old_grid_env.items(), key=lambda x: int(x[0]))))
        log.info("РЕЖИМ: %s", "ПРИМЕНЯЕМ (деньги будут начислены)" if apply_now
                 else "только отчёт (dry-run, ничего не меняем)")
        log.info(SEP)

        rows = await conn.fetch(
            f"""SELECT d.id, d.device_short, d.user_id,
                       COALESCE(d.user_count,1) AS n,
                       COALESCE(d.is_paused,FALSE) AS paused,
                       d.activated_at,
                       (SELECT COALESCE(SUM(-t.amount_num),0) FROM transactions t
                         WHERE t.user_id = d.user_id AND t.type = 'expense'
                           AND {window_sql}
                           AND (EXISTS (SELECT 1 FROM transaction_items i
                                         WHERE i.transaction_id = t.id AND i.device_id = d.id)
                                OR t.description ILIKE '%'||COALESCE(d.device_short,'~~~~')||'%')
                       ) AS spent
                  FROM devices d
                 WHERE d.plan_id = $1
                 ORDER BY d.user_id, d.created_at""",
            plan_id)

        plan_rows: list[dict] = []
        skipped_tier: list[str] = []
        for r in rows:
            n = int(r["n"])
            new_price = new_grid.get(str(n))
            if new_price is None:
                skipped_tier.append(f"{r['device_short']}(тир {n})")
                continue
            amount = bypass.tier_refund_amount(
                spent=r["spent"], new_price=new_price,
                old_price=old_grid_env.get(str(n)), mode=mode,
                min_amount=min_amount)
            log.info("  %-4s uid=%-6s тир=%s %-8s списано=%s ₽ новая цена=%s → возврат %s ₽",
                     r["device_short"] or "—", r["user_id"], n,
                     "ПАУЗА" if r["paused"] else "активна",
                     _money(r["spent"]), _money(new_price), _money(amount))
            if amount > 0:
                plan_rows.append({"device_id": r["id"], "short": r["device_short"],
                                  "user_id": int(r["user_id"]), "n": n, "amount": amount})

        total = round(sum(x["amount"] for x in plan_rows), 2)
        log.info(SEP)
        log.info("ИТОГО: подписок к возврату %s, сумма %s ₽ (из %s проверенных)",
                 len(plan_rows), _money(total), len(rows))
        if skipped_tier:
            log.warning("ПРОПУЩЕНЫ (их тира НЕТ в новой сетке — разобрать руками): %s",
                        ", ".join(skipped_tier))
        if total > max_total:
            log.error("ОТКАЗ: сумма %s ₽ больше предохранителя REFUND_MAX=%s ₽. "
                      "Проверь сетку; если сумма верна — подними REFUND_MAX.",
                      _money(total), _money(max_total))
            return
        if not apply_now:
            log.info("Это был dry-run. Применить: REFUND_APPLY=true (см. шапку скрипта).")
            return

        # ── применяем ────────────────────────────────────────────────────────
        month_tag = await conn.fetchval(
            f"SELECT TO_CHAR(NOW() AT TIME ZONE '{utils.DISPLAY_TZ}', 'YYYY-MM')")
        done = skipped = 0
        for it in plan_rows:
            ref_key = f"{it['device_id']}:{month_tag}"
            try:
                # claim и начисление — в ОДНОЙ транзакции: если начисление упадёт,
                # отметка «уже возвращали» тоже откатится (иначе деньги не вернулись
                # бы никогда, а повтор прогона считал бы подписку обработанной).
                async with conn.transaction():
                    if not await _claim(conn, it["user_id"], ref_key):
                        skipped += 1
                        log.info("  %-4s уже возвращали в этом месяце — пропуск", it["short"])
                        continue
                    title = f"Перерасчёт тарифа «{plan['name']}»"
                    desc = (f"Возврат разницы по подписке {it['short']}: тариф на "
                            f"{it['n']} устр. стал дешевле.")
                    await users_store.add_balance(
                        conn, it["user_id"], it["amount"], title, desc)
                done += 1
                log.info("  %-4s uid=%-6s ВОЗВРАЩЕНО %s ₽ на основной баланс",
                         it["short"], it["user_id"], _money(it["amount"]))
            except Exception as e:  # noqa: BLE001 — один сбой не должен ронять прогон
                log.error("  %-4s uid=%s ОШИБКА возврата: %s: %s",
                          it["short"], it["user_id"], type(e).__name__, e)
                continue
            if notify:
                try:
                    await notifications.notify_user(
                        it["user_id"], NOTIFY_KIND, ref_key=ref_key,
                        tg_text=(f"💸 <b>Перерасчёт тарифа</b>\n\n"
                                 f"Тариф «{plan['name']}» на {it['n']} устр. стал дешевле — "
                                 f"разницу <b>{_money(it['amount'])} ₽</b> вернули на ваш баланс."),
                        email_subject="Возврат разницы на баланс",
                        email_body=(f"Тариф «{plan['name']}» на {it['n']} устр. стал дешевле. "
                                    f"Разницу {_money(it['amount'])} ₽ вернули на ваш баланс."),
                        category="transactional")
                except Exception as e:  # noqa: BLE001 — деньги уже вернули, уведомление не критично
                    log.warning("  %-4s уведомление не ушло: %s: %s",
                                it["short"], type(e).__name__, e)
        log.info(SEP)
        log.info("ГОТОВО: возвращено подпискам %s, пропущено (уже возвращали) %s", done, skipped)


if __name__ == "__main__":
    asyncio.run(main())
