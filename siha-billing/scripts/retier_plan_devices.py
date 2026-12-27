"""ПЕРЕВОД ПОДПИСОК ТАРИФА С ОДНОГО ТИРА НА ДРУГОЙ (dry-run по умолчанию, дек-2026).

Зачем: сетку цен меняют так, что тир исчезает («1 человек» убрали, теперь минимум
2 места за те же деньги). Подписки, оставшиеся на исчезающем тире, нельзя бросать:
админка не даст убрать тир, который они используют (`bypass.tiers_missing_for_devices`),
а продление упало бы `tier_unavailable`. Этот скрипт переводит их на новый тир.

Перевод делает ШТАТНАЯ `device_service.change_user_count` — та же, что кнопка
«Докупить место» в боте/ЛК: она считает доплату по ТЕКУЩЕЙ сетке, переставляет
квоту трафика на origin IN-PLACE (без обнуления счётчика), пишет запись в историю
и флашит кэш /sub. Второй формулы/пути не заводим.

⚠️ ПРЕДОХРАНИТЕЛЬ: технический перевод НЕ должен стоить клиенту денег. Скрипт
считает доплату по текущей сетке и ОТКАЗЫВАЕТСЯ, если она больше
`RETIER_MAX_SURCHARGE` (деф. 0 ₽). То есть сначала выравниваем цену нового тира в
карточке тарифа (напр. «2 места = 200 ₽», как стоил старый тир), и только потом
переводим — тогда доплата 0.

Запуск (prod, через systemd — нужен credstore):
  sudo cp scripts/systemd/sihabackfill@.service /etc/systemd/system/ && sudo systemctl daemon-reload
  # 1) ПОСМОТРЕТЬ:
  sudo systemctl set-environment RETIER_PLAN=74 RETIER_FROM=1 RETIER_TO=2
  sudo systemctl start sihabackfill@retier_plan_devices
  journalctl -u sihabackfill@retier_plan_devices --since "3 min ago" --no-pager
  # 2) ПРИМЕНИТЬ:
  sudo systemctl set-environment RETIER_APPLY=true
  sudo systemctl start sihabackfill@retier_plan_devices
  sudo systemctl unset-environment RETIER_PLAN RETIER_FROM RETIER_TO RETIER_APPLY

Переменные: RETIER_PLAN, RETIER_FROM, RETIER_TO (обязательные),
            RETIER_MAX_SURCHARGE=0 (макс. допустимая доплата на подписку, ₽),
            RETIER_APPLY=true (применить).
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config, db  # noqa: E402
from stores import bypass, bypass_settings, device_service, users_store  # noqa: E402

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("retier_plan_devices")

SEP = "=" * 78


def _env_int(name: str) -> int | None:
    v = (os.getenv(name) or "").strip()
    return int(v) if v.isdigit() else None


async def main() -> None:
    plan_id = _env_int("RETIER_PLAN")
    src = _env_int("RETIER_FROM")
    dst = _env_int("RETIER_TO")
    if not plan_id or not src or not dst:
        log.error("Нужны RETIER_PLAN=<id>, RETIER_FROM=<тир>, RETIER_TO=<тир>")
        return
    if src == dst:
        log.error("RETIER_FROM и RETIER_TO совпадают — нечего делать")
        return
    try:
        max_surcharge = float(os.getenv("RETIER_MAX_SURCHARGE", "0") or 0)
    except ValueError:
        log.error("RETIER_MAX_SURCHARGE должен быть числом")
        return
    apply_now = (os.getenv("RETIER_APPLY") or "").strip().lower() in ("1", "true", "yes")

    pool = await db.create_pool()
    try:
        async with pool.acquire() as conn:
            plan = await conn.fetchrow(
                """SELECT id, name, COALESCE(billing_period,'day') AS bp,
                          price_tiers, quota_tiers, data_quota_gb
                     FROM plans WHERE id = $1""", plan_id)
            if not plan:
                log.error("Тариф #%s не найден", plan_id)
                return
            if plan["bp"] != "month":
                log.error("Тариф #%s не месячный — тиров у него нет", plan_id)
                return
            grid = bypass.effective_tier_prices(
                users_store._parse_price_tiers(plan["price_tiers"]),
                bypass_settings.tier_prices())
            p_src = bypass.bypass_price(src, grid)
            p_dst = bypass.bypass_price(dst, grid)
            qt = users_store._parse_price_tiers(plan["quota_tiers"])
            gb_src = bypass.tier_quota_gb(src, qt, plan["data_quota_gb"])
            gb_dst = bypass.tier_quota_gb(dst, qt, plan["data_quota_gb"])

            log.info(SEP)
            log.info("ТАРИФ #%s «%s»: перевод тира %s → %s", plan["id"], plan["name"], src, dst)
            log.info("ТЕКУЩАЯ сетка: %s", ", ".join(
                f"{k}→{float(v):.2f}" for k, v in sorted(grid.items(), key=lambda x: int(x[0]))) or "—")
            log.info("цена тира %s = %s | цена тира %s = %s",
                     src, "—" if p_src is None else f"{float(p_src):.2f}",
                     dst, "—" if p_dst is None else f"{float(p_dst):.2f}")
            log.info("квота трафика: тир %s = %s ГБ → тир %s = %s ГБ%s",
                     src, gb_src, dst, gb_dst,
                     "" if gb_dst == gb_src else "  (будет переставлена на origin in-place)")
            if p_dst is None:
                log.error("ОТКАЗ: цена тира %s в сетке тарифа НЕ задана — сначала добавь её "
                          "в карточку тарифа, иначе перевод упадёт tier_unavailable.", dst)
                return
            surcharge = 0.0
            if p_src is not None and float(p_dst) > float(p_src):
                surcharge = round(float(p_dst) - float(p_src), 2)
            log.info("ДОПЛАТА с клиента по текущей сетке: %.2f ₽ (предел RETIER_MAX_SURCHARGE=%.2f)",
                     surcharge, max_surcharge)
            if surcharge > max_surcharge:
                log.error("ОТКАЗ: технический перевод списал бы с каждого клиента %.2f ₽. "
                          "Сначала выровняй цену тира %s в карточке тарифа (сделай её равной "
                          "прежней цене тира %s), затем повтори.", surcharge, dst, src)
                return

            rows = await conn.fetch(
                """SELECT d.id, d.device_short, d.user_id,
                          COALESCE(d.is_paused,FALSE) AS paused, d.activated_at
                     FROM devices d
                    WHERE d.plan_id = $1 AND COALESCE(d.user_count,1) = $2
                    ORDER BY d.user_id""",
                plan_id, src)
            log.info("ПОДПИСОК на тире %s: %s", src, len(rows))
            for r in rows:
                log.info("   %-4s uid=%-6s %s%s", r["device_short"] or "—", r["user_id"],
                         "ПАУЗА" if r["paused"] else "активна",
                         "" if r["activated_at"] else " · не активирована")
            if not rows:
                log.info("Переводить нечего — тир %s свободен, его можно убирать из сетки.", src)
                return
            log.info(SEP)
            if not apply_now:
                log.info("Это был dry-run. Применить: RETIER_APPLY=true (см. шапку скрипта).")
                return

            done = failed = 0
            for r in rows:
                try:
                    res = await device_service.change_user_count(
                        conn, int(r["user_id"]), r["id"], dst)
                    done += 1
                    log.info("   %-4s uid=%-6s → тир %s (списано %.2f ₽)",
                             r["device_short"] or "—", r["user_id"],
                             res.get("user_count"), float(res.get("charged") or 0))
                except Exception as e:  # noqa: BLE001 — один сбой не валит прогон
                    failed += 1
                    log.error("   %-4s uid=%-6s ОШИБКА: %s: %s",
                              r["device_short"] or "—", r["user_id"], type(e).__name__, e)
            log.info(SEP)
            log.info("ГОТОВО: переведено %s, с ошибкой %s. Если ошибок нет — тир %s "
                     "можно убирать из сетки в карточке тарифа.", done, failed, src)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
