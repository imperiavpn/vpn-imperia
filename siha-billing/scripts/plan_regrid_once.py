"""РАЗОВЫЙ ПЕРЕХОД ТАРИФА НА НОВУЮ СЕТКУ (dry-run по умолчанию, дек-2026).

Что делает ОДНИМ атомарным прогоном (в одной транзакции):
  1) пишет в тариф НОВУЮ сетку цен и квот (plans.price_tiers / quota_tiers);
  2) поднимает подписки, чей тир НИЖЕ нового БАЗОВОГО тира, до базового —
     БЕЗ списания (у ПРЕМИУМ дек-2026: «тир 1 = 1 место» стал «база = 2 места»,
     цена базы та же 200 ₽ → клиент просто получает лишний слот);
  3) возвращает АКТИВНЫМ подпискам переплату за текущий период (цена тира
     снизилась) на основной баланс + уведомление.

Почему всё вместе: убрать тир из сетки РАНЬШЕ, чем подписки с него уедут,
нельзя (`bypass_price → None` → «Тариф недоступен» на продлении/активации), а
поднять тир РАНЬШЕ смены сетки — значит на время окна продать его по СТАРОЙ
(дорогой) цене. Поэтому сетка и подписки меняются в одной транзакции.

Правило возврата — чистая `bypass.tier_refund_amount` (тест=бой):
  • REGRID_REFUND_MODE=capped (деф., безопасный) — `min(списано, СТАРАЯ цена
    тира) − НОВАЯ цена тира`. Окно поиска списаний шире календарного месяца
    (REGRID_DAYS), поэтому период, оплаченный в прошлом месяце, тоже найдётся;
    два периода в окне не дают двойного возврата; кто не платил (подарок/бонус)
    получает 0;
  • REGRID_REFUND_MODE=grid — «по таблице» (СТАРАЯ цена − НОВАЯ) всем активным
    подпискам тира, не глядя на фактические списания;
  • REGRID_REFUND_MODE=none — только сетка и слоты, без денег.

Повторный запуск НЕ задваивает деньги: перед начислением берётся атомарный
claim в `notification_log` (kind='tier_refund', ref_key='<device_id>:<ГГГГ-ММ>'
— тот же, что у `scripts/refund_tier_diff.py`).

Квота на origin: пушим ТОЛЬКО ПОВЫШЕНИЕ (REGRID_PUSH_QUOTA=up, деф.) и только
активным обход-подпискам. Понижение квоты в середине оплаченного периода НЕ
пушим (клиент, уже израсходовавший больше новой квоты, мгновенно остался бы без
VPN) — новая, меньшая квота встанет сама при следующем месячном продлении.

Запуск (prod, через systemd — нужен credstore):
  sudo cp scripts/systemd/sihabackfill@.service /etc/systemd/system/ && sudo systemctl daemon-reload
  # 1) ПОСМОТРЕТЬ (ничего не меняет):
  sudo systemctl set-environment REGRID_PLAN=74 \
      REGRID_TIERS=2:200,3:290,4:370,5:440,6:500 \
      REGRID_QUOTAS=2:25,3:35,4:45,5:55,6:65
  sudo systemctl start sihabackfill@plan_regrid_once
  journalctl -u sihabackfill@plan_regrid_once --since "3 min ago" --no-pager
  # 2) ПРИМЕНИТЬ (после проверки отчёта):
  sudo systemctl set-environment REGRID_APPLY=true
  sudo systemctl start sihabackfill@plan_regrid_once
  sudo systemctl unset-environment REGRID_PLAN REGRID_TIERS REGRID_QUOTAS REGRID_APPLY

Переменные:
  REGRID_PLAN=<id тарифа>              — обязательно
  REGRID_TIERS="2:200,3:290,…"         — НОВАЯ сетка цен (обязательно)
  REGRID_QUOTAS="2:25,3:35,…"          — НОВАЯ сетка квот (ГБ); пусто → не трогаем
  REGRID_REFUND_MODE=capped|grid|none  — деф. capped
  REGRID_DAYS=45                       — окно поиска списаний (дней)
  REGRID_MIN=1                         — не возвращать мелочь меньше N ₽
  REGRID_MAX=5000                      — ПРЕДОХРАНИТЕЛЬ: сумма больше → отказ
  REGRID_PUSH_QUOTA=up|off             — деф. up (только повышение квоты)
  REGRID_NOTIFY=true|false             — уведомлять о ВОЗВРАТЕ (деф. true)
  REGRID_NOTIFY_BUMP=false|true        — уведомлять о лишнем слоте (деф. false)
  REGRID_APPLY=true                    — ПРИМЕНИТЬ (без неё — только отчёт)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config, db, utils  # noqa: E402
from stores import bypass, notifications, sub_cache, users_store  # noqa: E402

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("plan_regrid_once")

SEP = "=" * 78
CLAIM_KIND = "tier_refund"          # тот же claim, что у refund_tier_diff.py
NOTIFY_KIND = "tier_refund_notify"
BUMP_NOTIFY_KIND = "tier_slots_bump"


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name)
    return default if not raw else raw.lower() in ("1", "true", "yes", "on")


def _env_num(name: str, default: float) -> float:
    try:
        return float(_env(name) or default)
    except ValueError:
        return default


def _money(v) -> str:
    try:
        return f"{float(v):.2f}"
    except (TypeError, ValueError):
        return "0.00"


async def _claim(conn, user_id: int, kind: str, ref_key: str) -> bool:
    """Атомарная отметка «уже делали» (UNIQUE user_id+kind+ref_key)."""
    got = await conn.fetchval(
        """INSERT INTO notification_log (user_id, kind, ref_key, channel, ok)
           VALUES ($1, $2, $3, 'refund', TRUE)
           ON CONFLICT (user_id, kind, ref_key) DO NOTHING
           RETURNING 1""",
        int(user_id), kind, ref_key)
    return bool(got)


async def _run(pool) -> None:
    plan_id = int(_env("REGRID_PLAN") or 0)
    new_grid = bypass.parse_tier_grid(_env("REGRID_TIERS"))
    new_qtiers = bypass.parse_tier_grid(_env("REGRID_QUOTAS"))
    mode = (_env("REGRID_REFUND_MODE", "capped") or "capped").lower()
    days = int(_env_num("REGRID_DAYS", 45))
    min_amount = _env_num("REGRID_MIN", 1.0)
    max_total = _env_num("REGRID_MAX", 5000.0)
    push_quota = (_env("REGRID_PUSH_QUOTA", "up") or "up").lower()
    notify = _env_bool("REGRID_NOTIFY", True)
    notify_bump = _env_bool("REGRID_NOTIFY_BUMP", False)
    apply_now = _env_bool("REGRID_APPLY", False)

    if not plan_id:
        log.error("Не задан REGRID_PLAN=<id тарифа>. См. шапку скрипта.")
        return
    if not new_grid:
        log.error("Не задан REGRID_TIERS=\"2:200,3:290,…\" (новая сетка цен).")
        return
    if mode not in ("capped", "grid", "none"):
        log.error("REGRID_REFUND_MODE должен быть capped|grid|none.")
        return

    async with pool.acquire() as conn:
        plan = await conn.fetchrow(
            """SELECT id, name, COALESCE(billing_period,'day') AS bp,
                      COALESCE(is_bypass,FALSE) AS is_bypass,
                      price_tiers, quota_tiers, data_quota_gb
                 FROM plans WHERE id = $1""", plan_id)
        if not plan:
            log.error("Тариф #%s не найден.", plan_id)
            return
        if plan["bp"] != "month":
            log.error("Тариф #%s не месячный (%s) — сетка тиров к нему не применяется.",
                      plan_id, plan["bp"])
            return

        old_grid = bypass.effective_tier_prices(plan["price_tiers"])
        old_qtiers = users_store._parse_price_tiers(plan["quota_tiers"]) or {}
        base = bypass.min_tier(new_grid)
        qt_for_new = new_qtiers or old_qtiers

        log.info(SEP)
        log.info("ТАРИФ #%s «%s» | режим возврата=%s | окно списаний=%s дн.",
                 plan["id"], plan["name"], mode, days)
        log.info("СЕТКА ЦЕН  было: %s", ", ".join(
            f"{k}→{_money(v)}" for k, v in sorted(old_grid.items(), key=lambda x: int(x[0]))) or "—")
        log.info("СЕТКА ЦЕН станет: %s   (БАЗОВЫЙ тир = %s)", ", ".join(
            f"{k}→{_money(v)}" for k, v in sorted(new_grid.items(), key=lambda x: int(x[0]))), base)
        log.info("КВОТЫ      было: %s", ", ".join(
            f"{k}→{v} ГБ" for k, v in sorted(old_qtiers.items(), key=lambda x: int(x[0]))) or "—")
        log.info("КВОТЫ    станет: %s", (", ".join(
            f"{k}→{v} ГБ" for k, v in sorted(new_qtiers.items(), key=lambda x: int(x[0])))
            if new_qtiers else "НЕ МЕНЯЕМ (REGRID_QUOTAS пусто)"))
        log.info("РЕЖИМ: %s", "ПРИМЕНЯЕМ (сетка, слоты и деньги)" if apply_now
                 else "только отчёт (dry-run, ничего не меняем)")
        log.info(SEP)

        rows = await conn.fetch(
            """SELECT d.id, d.device_short, d.short_id, d.user_id,
                      COALESCE(d.user_count,1) AS uc,
                      COALESCE(d.is_paused,FALSE) AS paused,
                      COALESCE(d.is_bonus,FALSE) AS is_bonus,
                      d.activated_at,
                      COALESCE(d.data_quota_gb_bonus,0) AS bonus_gb,
                      u.user_short,
                      (SELECT COALESCE(SUM(-t.amount_num),0) FROM transactions t
                        WHERE t.user_id = d.user_id AND t.type = 'expense'
                          AND t.created_at >= NOW() - ($2::int * INTERVAL '1 day')
                          AND (EXISTS (SELECT 1 FROM transaction_items i
                                        WHERE i.transaction_id = t.id AND i.device_id = d.id)
                               OR t.description ILIKE '%'||COALESCE(d.device_short,'~~~~')||'%')
                      ) AS spent
                 FROM devices d
                 JOIN users u ON u.user_id = d.user_id
                WHERE d.plan_id = $1
                ORDER BY d.user_id, d.created_at""",
            plan_id, days)

        bumps: dict[int, list[dict]] = {}        # целевой тир → подписки
        refunds: list[dict] = []
        orphans: list[str] = []
        quota_up: list[dict] = []
        quota_down: list[str] = []

        for r in rows:
            uc = int(r["uc"])
            target = bypass.tier_for_new(uc, new_grid)
            new_price = new_grid.get(str(target))
            active = (r["activated_at"] is not None) and not r["paused"]
            short = r["device_short"] or r["short_id"] or str(r["id"])[:8]
            if new_price is None:                # тир выше максимума / в пропуске
                orphans.append(f"{short}(тир {uc})")
                log.warning("  %-4s uid=%-6s тир=%s — НЕТ в новой сетке, пропуск "
                            "(разобрать руками)", short, r["user_id"], uc)
                continue

            refund = 0.0
            if mode != "none" and active and not r["is_bonus"]:
                refund = bypass.tier_refund_amount(
                    spent=r["spent"], new_price=new_price,
                    old_price=old_grid.get(str(uc)), mode=mode,
                    min_amount=min_amount)

            old_q = bypass.tier_quota_gb(uc, old_qtiers, plan["data_quota_gb"])
            new_q = bypass.tier_quota_gb(target, qt_for_new, plan["data_quota_gb"])

            log.info("  %-4s uid=%-6s %-8s тир %s→%-2s цена %s→%s квота %s→%s ГБ "
                     "списано=%s → возврат %s ₽",
                     short, r["user_id"], "активна" if active else
                     ("ПАУЗА" if r["paused"] else "не активир."),
                     uc, target, _money(old_grid.get(str(uc)) or 0), _money(new_price),
                     old_q, new_q, _money(r["spent"]), _money(refund))

            if target != uc:
                bumps.setdefault(target, []).append({"id": r["id"], "short": short,
                                                     "user_id": int(r["user_id"]), "uc": uc})
            if refund > 0:
                refunds.append({"id": r["id"], "short": short, "user_id": int(r["user_id"]),
                                "tier": target, "amount": refund})
            if new_q > old_q and active and plan["is_bypass"] and r["user_short"]:
                quota_up.append({"email": users_store.email_for_device(
                    r["user_short"], r["device_short"] or r["short_id"]),
                    "short": short, "gb": new_q, "bonus_gb": float(r["bonus_gb"] or 0)})
            elif new_q < old_q:
                quota_down.append(f"{short}({old_q}→{new_q} ГБ)")

        total = round(sum(x["amount"] for x in refunds), 2)
        bump_n = sum(len(v) for v in bumps.values())
        log.info(SEP)
        log.info("ИТОГО: подписок %s | поднять тир до базы: %s | вернуть деньги: %s "
                 "подпискам на %s ₽ | поднять квоту на origin: %s",
                 len(rows), bump_n, len(refunds), _money(total), len(quota_up))
        if orphans:
            log.warning("ТИРА НЕТ В НОВОЙ СЕТКЕ (пропущены, разобрать руками): %s",
                        ", ".join(orphans))
        if quota_down:
            log.warning("КВОТА СНИЗИТСЯ (на origin НЕ трогаем — встанет при следующем "
                        "продлении): %s", ", ".join(quota_down))
        if orphans and not _env_bool("REGRID_FORCE_ORPHANS", False):
            log.error("ОТКАЗ: у %s подписок тир ОТСУТСТВУЕТ в новой сетке (см. список "
                      "выше). Применив сетку, ты оставишь их без цены тира: продление "
                      "упало бы «Тариф недоступен», а активация списала бы 0 ₽. Сначала "
                      "добавь эти тиры в сетку ИЛИ переведи подписки "
                      "(sihabackfill@retier_plan_devices). Осознанно игнорировать — "
                      "REGRID_FORCE_ORPHANS=true.", len(orphans))
            return
        if total > max_total:
            log.error("ОТКАЗ: сумма возврата %s ₽ больше предохранителя REGRID_MAX=%s ₽. "
                      "Проверь сетку; если сумма верна — подними REGRID_MAX.",
                      _money(total), _money(max_total))
            return
        if not apply_now:
            log.info("Это был dry-run. Применить: REGRID_APPLY=true (см. шапку скрипта).")
            return

        # ── применяем: сетка + слоты + деньги в ОДНОЙ транзакции ────────────
        # МСК — тот же месяц-тег, что у scripts/refund_tier_diff.py: claim-ключи
        # (kind='tier_refund') двух скриптов обязаны совпадать, иначе возврат
        # мог бы уйти дважды.
        month_tag = await conn.fetchval(
            f"SELECT TO_CHAR(NOW() AT TIME ZONE '{utils.DISPLAY_TZ}', 'YYYY-MM')")
        refunded = skipped = 0
        try:
            async with conn.transaction():
                # Пишем ТЕМИ ЖЕ нормализаторами, что форма админки (один формат
                # JSONB; normalize_quota_tiers сохраняет дробные ГБ).
                await conn.execute(
                    "UPDATE plans SET price_tiers = $1::jsonb"
                    + (", quota_tiers = $3::jsonb" if new_qtiers else "")
                    + " WHERE id = $2",
                    *([json.dumps(bypass.normalize_price_tiers(new_grid)), plan_id]
                      + ([json.dumps(bypass.normalize_quota_tiers(new_qtiers))]
                         if new_qtiers else [])))
                for target, items in sorted(bumps.items()):
                    await conn.execute(
                        "UPDATE devices SET user_count = $1 WHERE id = ANY($2::text[])",
                        target, [x["id"] for x in items])
                    log.info("  тир → %s: поднято подписок %s", target, len(items))
                for it in refunds:
                    ref_key = f"{it['id']}:{month_tag}"
                    if not await _claim(conn, it["user_id"], CLAIM_KIND, ref_key):
                        skipped += 1
                        log.info("  %-4s уже возвращали в этом месяце — пропуск", it["short"])
                        continue
                    await users_store.add_balance(
                        conn, it["user_id"], it["amount"],
                        f"Перерасчёт тарифа «{plan['name']}»",
                        f"Возврат разницы по подписке {it['short']}: "
                        f"{bypass.devices_label(it['tier'])} стали дешевле.")
                    refunded += 1
                    log.info("  %-4s uid=%-6s ВОЗВРАЩЕНО %s ₽ на основной баланс",
                             it["short"], it["user_id"], _money(it["amount"]))
        except Exception as e:  # noqa: BLE001 — всё или ничего, «половины» не бывает
            log.error("ОТКАТ: НИЧЕГО НЕ ПРИМЕНЕНО (%s: %s) — сетка, тиры и деньги "
                      "меняются одной транзакцией. Исправь причину и запусти снова.",
                      type(e).__name__, e)
            raise
        log.info("СЕТКА ТАРИФА ОБНОВЛЕНА; подписок поднято %s; возвращено %s (пропущено %s)",
                 bump_n, refunded, skipped)

        # ── вне транзакции: квота на origin (только ПОВЫШЕНИЕ), кэш, пуши ──
        if push_quota == "up" and quota_up:
            from panel import xray_api
            from stores import server_store
            ok = bad = 0
            try:
                origin_ids = await server_store.origin_server_ids(conn)
            except Exception as e:  # noqa: BLE001
                origin_ids = []
                log.warning("origin_server_ids недоступны: %s: %s", type(e).__name__, e)
            for q in quota_up:
                if not origin_ids:
                    break
                try:
                    await xray_api.update_client_limits_on_all_servers(
                        q["email"], bypass.bypass_limits(q["gb"], q["bonus_gb"]),
                        servers_filter=origin_ids)
                    ok += 1
                except Exception as e:  # noqa: BLE001 — не критично, встанет при продлении
                    bad += 1
                    log.warning("  %-4s квота на origin не обновилась: %s: %s",
                                q["short"], type(e).__name__, e)
            log.info("КВОТА на origin повышена: ок %s, ошибок %s", ok, bad)

        for items in bumps.values():            # cap слотов читается из БД, но
            for it in items:                    # тело /sub могло закэшироваться
                try:
                    await sub_cache.mark_stale_response(it["id"])
                except Exception:  # noqa: BLE001
                    pass

        if notify:
            for it in refunds:
                try:
                    await notifications.notify_user(
                        it["user_id"], NOTIFY_KIND, ref_key=f"{it['id']}:{month_tag}",
                        tg_text=(f"💸 <b>Перерасчёт тарифа</b>\n\n"
                                 f"Тариф «{plan['name']}» на "
                                 f"{bypass.devices_label(it['tier'])} стал дешевле — "
                                 f"разницу <b>{_money(it['amount'])} ₽</b> вернули "
                                 f"на ваш баланс."),
                        email_subject="Возврат разницы на баланс",
                        email_body=(f"Тариф «{plan['name']}» на "
                                    f"{bypass.devices_label(it['tier'])} стал дешевле. "
                                    f"Разницу {_money(it['amount'])} ₽ вернули на "
                                    f"ваш баланс."),
                        category="transactional")
                except Exception as e:  # noqa: BLE001 — деньги уже вернули
                    log.warning("  %-4s уведомление о возврате не ушло: %s: %s",
                                it["short"], type(e).__name__, e)
        if notify_bump:
            for target, items in bumps.items():
                for it in items:
                    try:
                        await notifications.notify_user(
                            it["user_id"], BUMP_NOTIFY_KIND,
                            ref_key=f"{it['id']}:{month_tag}",
                            tg_text=(f"🎉 <b>В подписке {it['short']} стало больше "
                                     f"мест</b>\n\nТеперь к ней можно подключить "
                                     f"{bypass.devices_label(target)} — цена не "
                                     f"изменилась."),
                            category="promo")
                    except Exception as e:  # noqa: BLE001
                        log.warning("  %-4s уведомление о слоте не ушло: %s: %s",
                                    it["short"], type(e).__name__, e)
        log.info(SEP)
        log.info("ГОТОВО.")


async def main() -> None:
    pool = await db.create_pool()
    try:
        await _run(pool)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
