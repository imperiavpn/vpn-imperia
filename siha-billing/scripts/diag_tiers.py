"""ДИАГНОСТИКА СЛОТОВ (HWID) И СЕТКИ ЦЕН ТАРИФОВ (READ-ONLY, дек-2026).

Ничего НЕ меняет. Печатает боевое состояние перед правкой сетки цен и выдачей
«2 устройства» подневным/ПРОМО/бонусным тарифам:

  1) конфиг HWID (включён ли замок, блок без x-hwid, enforce) и флаги активации;
  2) тарифы: период, цена, bonus_role, сетка цен/квот, сколько подписок и в
     каких статусах, распределение `devices.user_count` (= тир);
  3) слоты: сколько подписок несут легаси-hwid (`devices.hwid`) и сколько строк
     в `device_hwids` — чтобы видеть, что покажет «Подключено N из M» после
     подъёма кап'а;
  4) /sub без заголовка `x-hwid` за сутки (по телеметрии) — КОГО отрежет блок;
  5) по целевому тарифу (DIAG_PLAN): устройства, их тир, фактические списания
     ЭТОГО месяца (по UTC) и расчёт разницы к возврату по НОВОЙ сетке
     (DIAG_TIERS), плюс проверка, какие используемые тиры исчезнут из сетки;
  6) по ОДНОЙ подписке (DIAG_DEVICE=<short|id>): занятые слоты (device_hwids +
     легаси devices.hwid), активные блокировки и журнал уведомлений о слотах
     («активирована» / «добавлено устройство») — отвечает на вопрос «почему не
     пришло уведомление» и «почему устройство числится подключённым».

Запуск (prod, через systemd — нужен credstore):
  sudo cp scripts/systemd/sihabackfill@.service /etc/systemd/system/ && sudo systemctl daemon-reload
  sudo systemctl start sihabackfill@diag_tiers
  journalctl -u sihabackfill@diag_tiers --since "3 min ago" --no-pager

Опц.: DIAG_PLAN=74                      — тариф для разбора (по умолч. все месячные с сеткой)
      DIAG_TIERS="2:200,3:300,4:400,5:500,6:600"  — НОВАЯ сетка для расчёта возврата
      DIAG_LIMIT=60                     — сколько устройств печатать на тариф
      DIAG_DEVICE=2B65                  — разбор ОДНОЙ подписки (раздел 6)
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config, db, utils  # noqa: E402
from stores import bypass, hwid_connections  # noqa: E402

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("diag_tiers")

SEP = "=" * 78


def _parse_new_grid(raw: str) -> dict:
    """"2:200,3:300" → {"2": 200.0, ...}. Пусто/мусор → {}."""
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


def _fmt_money(x) -> str:
    return f"{float(x or 0):.2f}"


async def main() -> None:
    plan_filter = (os.getenv("DIAG_PLAN") or "").strip()
    limit = int(os.getenv("DIAG_LIMIT", "60") or 60)
    new_grid = _parse_new_grid(os.getenv("DIAG_TIERS", "2:200,3:290,4:370,5:440,6:500"))
    # Окно поиска списаний — ШИРЕ календарного месяца: месячный период часто
    # оплачен в ПРОШЛОМ месяце (создана 27.11, истекает 28.12), и «списано в этом
    # месяце» было бы 0 → возврат не посчитался бы. Как в plan_regrid_once.py.
    diag_days = int(os.getenv("DIAG_DAYS") or 45)

    pool = await db.create_pool()
    async with pool.acquire() as conn:
        # ── 1) конфиг ────────────────────────────────────────────────────────
        log.info(SEP)
        log.info("1) КОНФИГ HWID/АКТИВАЦИИ (как его видит ЭТОТ процесс)")
        log.info("   SUB_HWID_ENABLED            = %s  (мастер-переключатель замка)",
                 config.SUB_HWID_ENABLED)
        log.info("   SUB_BLOCK_NO_HWID           = %s  (нет x-hwid → фейковый конфиг)",
                 config.SUB_BLOCK_NO_HWID)
        log.info("   SUB_HWID_ENFORCE            = %s  (чужой hwid → блок)",
                 config.SUB_HWID_ENFORCE)
        log.info("   SUB_HWID_BYPASS_SECRET      = %s  (секрет-заголовок для curl владельца)",
                 "задан" if config.SUB_HWID_BYPASS_SECRET else "НЕ задан")
        log.info("   SUB_HWID_DELETE_COOLDOWN_H  = %s", config.SUB_HWID_DELETE_COOLDOWN_H)
        log.info("   DEFERRED_ACTIVATION_ENABLED = %s", config.DEFERRED_ACTIVATION_ENABLED)
        log.info("   DAILY_DEVICE_SLOTS          = %s  (минимум устройств у ПОДНЕВНЫХ тарифов)",
                 config.DAILY_DEVICE_SLOTS)
        log.info("   NOTIFY_FREE_SLOTS_ENABLED   = %s  (нуджи «есть свободные места»)",
                 getattr(config, "NOTIFY_FREE_SLOTS_ENABLED", None))
        from stores import sub_cache as _sc
        log.info("   TTL кэша /sub (сек)         = %s  (правка слотов/сетки долетит до клиента не позже)", _sc._resp_cache_ttl())

        # ── 2) тарифы ────────────────────────────────────────────────────────
        log.info(SEP)
        log.info("2) ТАРИФЫ (сетка цен/квот + сколько подписок)")
        plans = await conn.fetch(
            """SELECT p.id, p.name, COALESCE(p.billing_period,'day') AS bp,
                      p.price_per_day, COALESCE(p.is_bypass,FALSE) AS is_bypass,
                      p.bonus_role, COALESCE(p.is_active,FALSE) AS is_active,
                      p.device_slots,
                      p.data_quota_gb, p.price_tiers::text AS price_tiers,
                      p.quota_tiers::text AS quota_tiers,
                      (SELECT COUNT(*) FROM devices d WHERE d.plan_id = p.id) AS devs,
                      (SELECT COUNT(*) FROM devices d WHERE d.plan_id = p.id
                         AND d.activated_at IS NOT NULL
                         AND NOT COALESCE(d.is_paused,FALSE)) AS act,
                      (SELECT COUNT(*) FROM devices d WHERE d.plan_id = p.id
                         AND d.activated_at IS NULL) AS pend,
                      (SELECT COUNT(*) FROM devices d WHERE d.plan_id = p.id
                         AND COALESCE(d.is_paused,FALSE)) AS paused
                 FROM plans p ORDER BY p.id"""
        )
        counts = await conn.fetch(
            """SELECT plan_id, COALESCE(user_count,1) AS n, COUNT(*) AS c
                 FROM devices GROUP BY 1,2 ORDER BY 1,2"""
        )
        by_plan: dict = {}
        for r in counts:
            by_plan.setdefault(r["plan_id"], []).append((int(r["n"]), int(r["c"])))
        for p in plans:
            flags = []
            if p["is_bypass"]:
                flags.append("обход")
            if p["bonus_role"]:
                flags.append(f"bonus_role={p['bonus_role']}")
            if not p["is_active"]:
                flags.append("ВЫКЛ")
            log.info("   • #%-3s %-26s %-5s день=%-6s %s",
                     p["id"], (p["name"] or "")[:26], p["bp"],
                     _fmt_money(p["price_per_day"]), (" ".join(flags) or ""))
            log.info("        подписок=%s (активных=%s, не активир.=%s, на паузе=%s)",
                     p["devs"], p["act"], p["pend"], p["paused"])
            # У МЕСЯЧНОГО число устройств новой подписки = БАЗОВЫЙ тир сетки
            # (bypass.tier_for_new — то же, что считают add_device/add_quote),
            # а не 1: иначе отчёт врал бы «будет 1» у тарифа с сеткой от 2.
            _grid = bypass.effective_tier_prices(p["price_tiers"]) or {}
            _uc_new = bypass.tier_for_new(None, _grid) if p["bp"] == "month" else 1
            log.info("        слотов (устройств) на подписку: device_slots=%s → у НОВОЙ подписки будет %s",
                     p["device_slots"] if p["device_slots"] is not None else "— (не задан)",
                     hwid_connections.cap_for(p["bp"], _uc_new, plan_slots=p["device_slots"],
                                              daily_default=config.DAILY_DEVICE_SLOTS))
            log.info("        price_tiers=%s", p["price_tiers"] or "—")
            log.info("        quota_tiers=%s  data_quota_gb=%s",
                     p["quota_tiers"] or "—", p["data_quota_gb"])
            dist = by_plan.get(p["id"]) or []
            if dist:
                log.info("        тиры (user_count): %s",
                         ", ".join(f"{n} устр.→{c} шт." for n, c in dist))

        # ── 3) слоты/hwid ────────────────────────────────────────────────────
        log.info(SEP)
        log.info("3) СЛОТЫ HWID по тарифам (легаси devices.hwid vs device_hwids)")
        slots = await conn.fetch(
            """SELECT d.plan_id,
                      COUNT(*) AS devs,
                      COUNT(*) FILTER (WHERE d.hwid IS NOT NULL) AS legacy,
                      COALESCE(SUM((SELECT COUNT(*) FROM device_hwids h
                                      WHERE h.device_id = d.id)),0) AS rows_nhwid,
                      COUNT(*) FILTER (WHERE d.hwid IS NULL
                          AND NOT EXISTS (SELECT 1 FROM device_hwids h
                                            WHERE h.device_id = d.id)) AS never_connected
                 FROM devices d GROUP BY d.plan_id ORDER BY d.plan_id"""
        )
        names = {p["id"]: p["name"] for p in plans}
        for s in slots:
            log.info("   • #%-3s %-26s подписок=%-5s легаси-hwid=%-5s строк device_hwids=%-5s ни разу не подключались=%s",
                     s["plan_id"], (names.get(s["plan_id"]) or "—")[:26], s["devs"],
                     s["legacy"], s["rows_nhwid"], s["never_connected"])

        # ── 4) /sub без x-hwid ───────────────────────────────────────────────
        log.info(SEP)
        log.info("4) /sub БЕЗ заголовка x-hwid за последние 24 ч (телеметрия)")
        try:
            tot = await conn.fetchrow(
                """SELECT COUNT(*) AS total,
                          COUNT(*) FILTER (WHERE raw_headers::text ILIKE '%x-hwid%') AS with_hwid
                     FROM subscription_telemetry
                    WHERE created_at > NOW() - INTERVAL '24 hours'"""
            )
            log.info("   всего запросов=%s, с x-hwid=%s, БЕЗ x-hwid=%s",
                     tot["total"], tot["with_hwid"], int(tot["total"]) - int(tot["with_hwid"]))
            uas = await conn.fetch(
                """SELECT COALESCE(NULLIF(user_agent,''),'(пусто)') AS ua,
                          COUNT(*) AS c, COUNT(DISTINCT sub_id) AS subs
                     FROM subscription_telemetry
                    WHERE created_at > NOW() - INTERVAL '24 hours'
                      AND raw_headers::text NOT ILIKE '%x-hwid%'
                    GROUP BY 1 ORDER BY 2 DESC LIMIT 12"""
            )
            if uas:
                log.info("   ТОП клиентов БЕЗ hwid (их отрежет SUB_BLOCK_NO_HWID):")
                for u in uas:
                    log.info("     %-6s запросов, подписок=%-4s UA=%s",
                             u["c"], u["subs"], (u["ua"] or "")[:70])
            else:
                log.info("   запросов без x-hwid нет (или телеметрия пуста/выключена)")
        except Exception as e:  # noqa: BLE001
            log.warning("   телеметрия недоступна: %s: %s", type(e).__name__, e)

        # ── 5) целевой тариф: списания месяца и расчёт возврата ──────────────
        log.info(SEP)
        log.info("5) РАЗБОР ТАРИФА(ОВ): фактические списания ЭТОГО месяца и возврат")
        log.info("   НОВАЯ сетка для расчёта (DIAG_TIERS): %s",
                 ", ".join(f"{k} устр.={_fmt_money(v)}" for k, v in sorted(new_grid.items(), key=lambda x: int(x[0]))) or "—")
        if plan_filter:
            targets = [p for p in plans if str(p["id"]) == plan_filter]
        else:
            targets = [p for p in plans if p["bp"] == "month" and (p["price_tiers"] or "") not in ("", "null", "None")]
        if not targets:
            log.info("   нет подходящих тарифов (укажи DIAG_PLAN=<id>)")
        # Начало ТЕКУЩЕГО месяца по UTC (NOW() — timestamptz, поэтому один
        # AT TIME ZONE даёт локальное naive-время; показываем UTC).
        log.info("   окно поиска списаний: последние %s дн. (DIAG_DAYS), режим возврата "
                 "capped = min(списано, СТАРАЯ цена тира) − НОВАЯ цена; только АКТИВНЫМ",
                 diag_days)
        for p in targets:
            old_grid = bypass.effective_tier_prices(p["price_tiers"])
            log.info("-" * 78)
            log.info("   ТАРИФ #%s «%s» (%s)", p["id"], p["name"], p["bp"])
            log.info("   ТЕКУЩАЯ сетка: %s",
                     ", ".join(f"{k} устр.={_fmt_money(v)}" for k, v in sorted(old_grid.items(), key=lambda x: int(x[0]))) or "—")
            missing = bypass.tiers_missing_for_devices(
                new_grid, [n for n, _c in (by_plan.get(p["id"]) or [])])
            log.info("   тиры, которые ИСПОЛЬЗУЮТСЯ подписками, но отсутствуют в НОВОЙ сетке: %s",
                     missing or "нет (сохранение сетки пройдёт)")
            devs = await conn.fetch(
                f"""SELECT d.id, d.device_short, d.user_id,
                           COALESCE(d.user_count,1) AS n,
                           COALESCE(d.is_paused,FALSE) AS paused,
                           COALESCE(d.auto_renew,TRUE) AS auto_renew,
                           COALESCE(d.is_bonus,FALSE) AS is_bonus,
                           d.activated_at AS act_raw,
                           TO_CHAR(d.created_at AT TIME ZONE 'UTC', 'DD.MM.YYYY HH24:MI') AS created,
                           TO_CHAR(d.activated_at AT TIME ZONE 'UTC', 'DD.MM.YYYY HH24:MI') AS activated,
                           TO_CHAR(d.expires_at AT TIME ZONE 'UTC', 'DD.MM.YYYY HH24:MI') AS expires,
                           (SELECT COALESCE(SUM(-t.amount_num),0) FROM transactions t
                             WHERE t.user_id = d.user_id AND t.type = 'expense'
                               AND t.created_at >= NOW() - ({diag_days}::int * INTERVAL '1 day')
                               AND (EXISTS (SELECT 1 FROM transaction_items i
                                             WHERE i.transaction_id = t.id AND i.device_id = d.id)
                                    OR t.description ILIKE '%'||COALESCE(d.device_short,'~~~~')||'%')
                           ) AS spent_month
                      FROM devices d
                     WHERE d.plan_id = $1
                     ORDER BY d.created_at DESC
                     LIMIT $2""",
                p["id"], limit,
            )
            total_refund = 0.0
            counted = 0
            for d in devs:
                n = int(d["n"])
                target = bypass.tier_for_new(n, new_grid)      # ниже базы → база
                new_price = new_grid.get(str(target))
                spent = float(d["spent_month"] or 0)
                active = (d["act_raw"] is not None) and not d["paused"]
                refund = (bypass.tier_refund_amount(
                    spent=spent, new_price=new_price,
                    old_price=old_grid.get(str(n)), mode="capped")
                    if (new_price is not None and active and not d["is_bonus"]) else 0.0)
                if refund > 0:
                    total_refund += refund
                    counted += 1
                log.info("     %-4s uid=%-6s тир=%s %-9s создана=%s активир.=%s истекает=%s",
                         d["device_short"] or "—", d["user_id"], n,
                         ("ПАУЗА" if d["paused"] else "активна") + ("" if d["auto_renew"] else " ✗автопродл"),
                         d["created"] or "—", d["activated"] or "—", d["expires"] or "—")
                log.info("          тир %s→%s | списано за окно=%s ₽ | была %s → станет %s | "
                         "К ВОЗВРАТУ=%s ₽",
                         n, target, _fmt_money(spent),
                         _fmt_money(old_grid.get(str(n)) or 0),
                         (_fmt_money(new_price) if new_price is not None else "ТИРА НЕТ В СЕТКЕ"),
                         _fmt_money(refund))
            log.info("   ИТОГО по тарифу #%s: подписок в выборке=%s, к возврату %s ₽ у %s подписок",
                     p["id"], len(devs), _fmt_money(total_refund), counted)
            log.info("   ⚠️ «списано за окно» — сумма ВСЕХ expense юзера, совпавших с подпиской")
            log.info("      (по transaction_items.device_id ИЛИ по упоминанию short в описании);")
            log.info("      режим capped режет её по СТАРОЙ цене тира, поэтому лишнего не вернём.")

        # ── 6) разбор ОДНОЙ подписки: слоты, блоки, уведомления ─────────────
        dev_filter = (os.getenv("DIAG_DEVICE") or "").strip()
        if dev_filter:
            log.info(SEP)
            log.info("6) ПОДПИСКА %s: слоты, блокировки, уведомления", dev_filter)
            d = await conn.fetchrow(
                "SELECT d.id, d.device_short, d.user_id, d.hwid AS legacy_hwid, "
                "       COALESCE(d.user_count, 1) AS n, d.is_paused, "
                f"      TO_CHAR(d.activated_at AT TIME ZONE 'UTC', 'DD.MM.YYYY HH24:MI') AS activated, "
                f"      TO_CHAR(d.hwid_bound_at AT TIME ZONE 'UTC', 'DD.MM.YYYY HH24:MI') AS hwid_bound, "
                "       COALESCE(p.billing_period, 'day') AS bp, p.device_slots, "
                "       COALESCE(p.name, '') AS plan_name, u.tg_id "
                "  FROM devices d LEFT JOIN plans p ON p.id = d.plan_id "
                "  LEFT JOIN users u ON u.user_id = d.user_id "
                " WHERE d.device_short = $1 OR d.id = $1", dev_filter)
            if not d:
                log.info("   подписка не найдена (ищу по device_short и по id)")
            else:
                cap = hwid_connections.cap_for_device(
                    {"billing_period": d["bp"], "user_count": d["n"],
                     "device_slots": d["device_slots"]})
                log.info("   id=%s uid=%s tg_id=%s тариф=«%s» (%s) куплено мест=%s "
                         "минимум тарифа=%s → CAP=%s",
                         d["id"], d["user_id"], d["tg_id"] or "— (нет Telegram)",
                         d["plan_name"], d["bp"], d["n"],
                         d["device_slots"] if d["device_slots"] is not None else "—", cap)
                log.info("   активирована=%s  на паузе=%s",
                         d["activated"] or "— (pending)", d["is_paused"])
                log.info("   SUB_CONNECT_NOTIFY_ENABLED = %s  (уведомления о подключении)",
                         config.SUB_CONNECT_NOTIFY_ENABLED)
                log.info("   легаси devices.hwid = %s (привязан %s)",
                         d["legacy_hwid"] or "—", d["hwid_bound"] or "—")
                slots = await conn.fetch(
                    "SELECT hwid, app_name, device_model, "
                    f"      TO_CHAR(first_seen AT TIME ZONE 'UTC', 'DD.MM HH24:MI') AS added, "
                    f"      TO_CHAR(last_seen AT TIME ZONE 'UTC', 'DD.MM HH24:MI') AS seen "
                    "  FROM device_hwids WHERE device_id = $1 ORDER BY first_seen",
                    d["id"])
                log.info("   device_hwids: %s строк(и)", len(slots))
                for r in slots:
                    log.info("     • %s… %s / %s | добавлен %s | активность %s",
                             (r["hwid"] or "")[:12], r["app_name"] or "—",
                             r["device_model"] or "—", r["added"] or "—", r["seen"] or "—")
                blocks = await conn.fetch(
                    "SELECT hwid, permanent, reason, "
                    f"      TO_CHAR(blocked_until AT TIME ZONE 'UTC', 'DD.MM HH24:MI') AS until, "
                    f"      TO_CHAR(created_at AT TIME ZONE 'UTC', 'DD.MM HH24:MI') AS created "
                    "  FROM device_hwid_blocks WHERE device_id = $1 ORDER BY created_at DESC",
                    d["id"])
                log.info("   блокировки: %s строк(и) (блок = /sub этому hwid ОТКАЗЫВАЕТ)",
                         len(blocks))
                for r in blocks:
                    log.info("     • %s… %s | до %s | причина=%s | поставлен %s",
                             (r["hwid"] or "")[:12],
                             "НАВСЕГДА" if r["permanent"] else "кулдаун",
                             r["until"] or "—", r["reason"] or "—", r["created"] or "—")
                notes = await conn.fetch(
                    "SELECT kind, ref_key, channel, "
                    f"      TO_CHAR(sent_at AT TIME ZONE 'UTC', 'DD.MM HH24:MI') AS sent "
                    "  FROM notification_log WHERE user_id = $1 "
                    "   AND kind IN ('sub_device_added', 'sub_activated') "
                    " ORDER BY sent_at DESC LIMIT 20", d["user_id"])
                log.info("   журнал уведомлений о слотах (последние %s):", len(notes))
                for r in notes:
                    log.info("     • %s | %s | канал=%s | ref=%s",
                             r["sent"] or "—", r["kind"], r["channel"] or "—",
                             r["ref_key"] or "—")
                if not notes:
                    log.info("     (пусто — уведомление НЕ отправлялось; смотри в логе "
                             "sihaweb строки «/sub HWID-слот dev=%s» и «connect-notify»)",
                             d["device_short"] or d["id"])

        log.info(SEP)
        log.info("Готово (read-only, ничего не изменено).")
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
