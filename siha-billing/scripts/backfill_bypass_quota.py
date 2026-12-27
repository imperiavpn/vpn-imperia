"""Разовый пересчёт totalGB у проданных БС/обход-устройств (СВОБОДА и др.).

Зачем: после появления per-тир override квоты (`plans.quota_tiers`) и правила
«квота только на origin» уже проданным устройствам надо привести totalGB на
origin-мосту к актуальному значению = tier_quota_gb(user_count, quota_tiers,
data_quota_gb) + data_quota_gb_bonus (докупка). Идёт delete+recreate клиента
на origin (uuid = device_id сохраняется — подписка не рвётся), как в add_gb.

Только origin-серверы (is_origin) — на обычных нодах лимита нет (не трогаем).
Fail-soft: сбой панели по одному устройству изолирован, проход не падает.

Запуск (prod, через systemd — нужен credstore):
  sudo cp scripts/systemd/sihabackfill@.service /etc/systemd/system/ && \
    sudo systemctl daemon-reload
  sudo systemctl start sihabackfill@backfill_bypass_quota
  journalctl -u sihabackfill@backfill_bypass_quota --since "1 min ago" --no-pager

Работает только при SUB_CDN_ENABLED и при наличии origin-нод; иначе no-op.
"""

import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core import db  # noqa: E402
from panel import xray_api  # noqa: E402
from stores import bypass  # noqa: E402
from stores import server_store  # noqa: E402
from stores import users_store  # noqa: E402


logging.basicConfig(level=config.LOG_LEVEL,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("backfill_bypass_quota")

# Все живые БС-устройства с данными для email + расчёта квоты.
_SQL = """
    SELECT d.id AS device_id, d.plan_id, d.name AS plan_tariff,
           COALESCE(d.user_count, 1) AS user_count,
           COALESCE(d.data_quota_gb_bonus, 0) AS bonus,
           d.assigned_server_ids,
           u.user_short, d.device_short,
           p.name AS plan_name, p.data_quota_gb, p.quota_tiers
      FROM devices d
      JOIN users u ON u.user_id = d.user_id
      JOIN plans p ON p.id = d.plan_id
     WHERE COALESCE(p.is_bypass, FALSE) = TRUE
       AND u.user_short IS NOT NULL AND d.device_short IS NOT NULL
"""


async def main() -> None:
    if not config.SUB_CDN_ENABLED:
        print("SUB_CDN_ENABLED=false — обход выключен, пересчитывать нечего.")
        return
    pool = await db.get_pool()
    done = failed = 0
    try:
        async with pool.acquire() as conn:
            origin_ids = await server_store.origin_server_ids(conn)
            if not origin_ids:
                print("origin-нод (is_origin) нет — нечего пересчитывать.")
                return
            rows = [dict(r) for r in await conn.fetch(_SQL)]
            # Полный набор серверов тарифа (origin + exit'ы) — чтобы СНЯТЬ
            # ошибочный лимит и с обычных нод (не только origin). Резолвим один
            # раз на plan_id (устройства часто делят тариф).
            plan_targets: dict = {}
            for r in rows:
                pid = r["plan_id"]
                if pid not in plan_targets:
                    ids = await server_store.resolve_servers_for_plan(conn, pid)
                    plan_targets[pid] = set(ids) | set(origin_ids)
        log.info("backfill_bypass_quota: устройств=%d origin=%s",
                 len(rows), sorted(origin_ids))
        for r in rows:
            base_gb = bypass.tier_quota_gb(
                r["user_count"],
                users_store._parse_price_tiers(r["quota_tiers"]),
                r["data_quota_gb"],
            )
            # limits несут квоту; add_client_to_all_servers сам применит её ТОЛЬКО
            # на origin (_limits_for_server), а на обычных нодах выставит totalGB=0
            # (дефолт payload) — так снимается ошибочный старый лимит.
            limits = bypass.bypass_limits(base_gb, r["bonus"])
            email = users_store.email_for_device(r["user_short"], r["device_short"])
            targets = plan_targets.get(r["plan_id"]) or set(origin_ids)
            tariff = r["plan_name"] or "Standard"
            # Обход: exit-серверы устройства — чтобы на origin клиент сел только на
            # нужные from-cdn входы (авто-дубли + СВОБОДА), а не на все.
            bypass_exits = {int(x) for x in (r.get("assigned_server_ids") or [])} \
                - set(origin_ids)
            try:
                await xray_api.remove_client_by_email(email, servers_filter=targets)
                await xray_api.add_client_to_all_servers(
                    r["device_id"], email, tariff=tariff,
                    servers_filter=targets, limits=limits,
                    bypass_assigned_exits=bypass_exits,
                )
                done += 1
                log.info("dev=%s email=%s origin totalGB=%dГБ (тариф %d + докупка "
                         "%d), лимит снят с %d обычных нод",
                         r["device_id"], email, base_gb + int(r["bonus"]),
                         base_gb, r["bonus"], len(targets - set(origin_ids)))
            except Exception as e:
                failed += 1
                log.warning("dev=%s email=%s пересчёт FAIL: %s",
                            r["device_id"], email, e)
    finally:
        await db.close_pool()
    print(f"\n=== backfill_bypass_quota: пересчитано {done}, ошибок {failed} ===")


if __name__ == "__main__":
    asyncio.run(main())
