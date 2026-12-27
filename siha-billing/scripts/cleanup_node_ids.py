"""ЧИСТКА клиентов на нодах — WRITE-версия `diag_short_uuid.py` (ноя-2026).

DRY-RUN по умолчанию (только отчёт, НИЧЕГО не меняет). Для записи нужен МАСТЕР-флаг
`CLEANUP_APPLY=true` + отдельный флаг на КАЖДУЮ операцию (все opt-in, разнесены специально,
чтобы можно было удалить неактивных, НЕ трогая `(old)`):
  1. **Немигрированные БЕЗДЕЙСТВУЮЩИЕ** — `CLEANUP_DELETE_INACTIVE=true`. `client_uuid=NULL`,
     нет онлайна / создано давно И нет будущего оплаченного периода (порог
     `CLEANUP_INACTIVE_DAYS`=30) → ПОЛНОЕ удаление подписки через `device_service.delete_device`
     (ноды + БД + история + инвалидация кэша). Мигрированные тут НЕ трогаем.
  2. **(old)** — `CLEANUP_DELETE_OLD=true`. Сносит ВСЕ `<email>(old)` клиенты с нод (длинный id
     не-обновивших участников мульти). ⚠️ Оборвёт ещё не обновившие приложение устройства
     мульти-подписок — делать ТОЛЬКО когда участники сошлись на короткий (их `(old)` создаёт
     `heal_short_uuid_nodes.py`; сразу после heal — рано). Осознанный форс.
  3. **ORPHAN** — `CLEANUP_ORPHANS=true`. Per-device email на ноде, которого НЕТ в БД (нет
     записи → онлайн не проверить). По умолчанию только отчёт.
`CLEANUP_APPLY=true` без операций → ничего не делает (выход с предупреждением).

🔒 Трогаем ТОЛЬКО per-device emails (`node_cleanup.classify_email`) и их `(old)`.
lifeline / bridge-vision / TEST / любой ручной клиент → `other` → НЕ трогаем (skip-список
по построению, а не перечислением).

РАССИНХРОН (мигрированное устройство, повешенное на ноду под ДЛИННЫМ id) этот скрипт НЕ
лечит — для него отдельный `heal_short_uuid_nodes.py` (воспроизводит пост-миграционную
раскладку short + email(old)). Здесь дрифт только СЧИТАЕТСЯ в отчёте с подсказкой
«сначала прогони heal». Порядок: задеплой фикс реактивации → heal → этот cleanup.

Решения — чистый `stores/node_cleanup.py` (тест=бой): ни git, ни БД, ни панелей.

Запуск (prod, через systemd — нужен credstore):
  sudo cp scripts/systemd/sihabackfill@.service /etc/systemd/system/ && sudo systemctl daemon-reload
  # DRY-RUN (только отчёт):
  sudo systemctl start sihabackfill@cleanup_node_ids
  journalctl -u sihabackfill@cleanup_node_ids --since "3 min ago" --no-pager
  # ПРИМЕНИТЬ (пример: удалить ТОЛЬКО неактивных, (old) не трогать):
  sudo systemctl set-environment CLEANUP_APPLY=true CLEANUP_DELETE_INACTIVE=true
  sudo systemctl start sihabackfill@cleanup_node_ids
  sudo systemctl unset-environment CLEANUP_APPLY CLEANUP_DELETE_INACTIVE
  journalctl -u sihabackfill@cleanup_node_ids --since "3 min ago" --no-pager
  # Позже, когда мульти сошлись на короткий — снести (old):
  #   set-environment CLEANUP_APPLY=true CLEANUP_DELETE_OLD=true → start → unset-environment …
Опц.: CLEANUP_INACTIVE_DAYS=30, CLEANUP_SHOW=50 (детально в логе).
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core import db, http_client  # noqa: E402
from panel import xray_api  # noqa: E402
from stores import device_service, node_cleanup, server_store  # noqa: E402

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("cleanup_node_ids")


def _env_flag(name: str) -> bool:
    return str(os.environ.get(name, "")).strip().lower() in ("1", "true", "yes", "on")


async def _panel_ids(client, server) -> dict[str, str] | None:
    """{email: vless_id} всех клиентов панели ноды (settings.clients[].id). None — сбой
    (сервер пропускаем, НЕ трогаем — недоступную ноду чистить нельзя)."""
    try:
        base_url = xray_api._base_url(server)
        auth = await xray_api.get_auth_kwargs(client, server)
        if not auth:
            return None
        inbounds = await xray_api._fetch_inbounds(client, base_url, auth, server["name"])
    except Exception as e:  # noqa: BLE001
        log.warning("панель %s недоступна: %s", server.get("name"), e)
        return None
    out: dict[str, str] = {}
    for inb in inbounds or []:
        settings = xray_api._parse_json_field(inb.get("settings")) or {}
        for c in settings.get("clients") or []:
            email, cid = c.get("email"), c.get("id")
            if email and cid:
                out[str(email)] = str(cid)
    return out


async def main() -> None:
    apply = _env_flag("CLEANUP_APPLY")
    # Операции РАЗДЕЛЕНЫ по флагам (все opt-in): можно удалить неактивных, не трогая (old).
    # ⚠️ (old) держит длинный id живым для не-обновивших мульти-участников (их создаёт heal):
    # сносить только КОГДА участники сошлись на короткий (или осознанно форс-обрубить).
    del_inactive = _env_flag("CLEANUP_DELETE_INACTIVE")
    del_old = _env_flag("CLEANUP_DELETE_OLD")
    do_orphans = _env_flag("CLEANUP_ORPHANS")
    inactive_days = int(os.environ.get("CLEANUP_INACTIVE_DAYS", "30") or 30)
    show = int(os.environ.get("CLEANUP_SHOW", "50") or 50)
    now = datetime.now(UTC)

    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT d.id AS device_id, d.client_uuid, d.user_id,
                          u.user_short, d.device_short, d.assigned_server_ids,
                          COALESCE(d.user_count, 1) AS user_count,
                          d.last_online_at, d.created_at, d.expires_at
                     FROM devices d JOIN users u ON u.user_id = d.user_id
                    WHERE u.user_short IS NOT NULL AND d.device_short IS NOT NULL
                      AND COALESCE(u.is_deleted, FALSE) = FALSE""")

        devs: dict[str, dict] = {}
        for r in rows:
            email = f"{r['user_short']}_{r['device_short']}"
            devs[email] = {
                "device_id": str(r["device_id"]),
                "client_uuid": (str(r["client_uuid"]) if r["client_uuid"] else None),
                "user_id": int(r["user_id"]),
                "assigned": {int(x) for x in (r["assigned_server_ids"] or [])},
                "user_count": int(r["user_count"] or 1),
                "last_online_at": r["last_online_at"],
                "created_at": r["created_at"],
                "expires_at": r["expires_at"],
            }
        migrated = sum(1 for d in devs.values() if d["client_uuid"])
        log.info("Устройств в БД: %d (мигрировано: %d, НЕ мигрировано: %d). порог=%dд",
                 len(devs), migrated, len(devs) - migrated, inactive_days)
        log.info("Флаги: apply=%s | del_inactive=%s del_old=%s orphans=%s",
                 apply, del_inactive, del_old, do_orphans)

        # ── Опрос панелей всех активных нод ──
        servers = await server_store.get_active_servers()
        servers_by_id = {int(s["id"]): s for s in servers}
        client = await http_client.get_xray_client()
        panel_by_sid: dict[int, dict | None] = {}
        for sid in sorted(servers_by_id):
            panel_by_sid[sid] = await _panel_ids(client, servers_by_id[sid])
        unreachable = sorted(s for s, p in panel_by_sid.items() if p is None)
        if unreachable:
            log.warning("Недоступные ноды (пропущены — не чистим): %s", unreachable)

        def _nm(sid):
            return (servers_by_id.get(sid) or {}).get("name") or sid

        # ── Проход по emails всех нод: (old) снос / orphan отчёт ──
        # (old) сносим ВСЕ принудительно (известных и неизвестных устройств — не важно);
        # orphan — только per-device email БЕЗ записи в БД (его (old)-вариант уйдёт в снос).
        old_to_remove: dict[str, set[int]] = {}   # old_email -> ноды, где он есть
        orphans: dict[str, set[int]] = {}         # per-device email без устройства в БД
        for sid, panel in panel_by_sid.items():
            if panel is None:
                continue
            for pemail in panel:
                kind = node_cleanup.classify_email(pemail)
                if kind == "old":
                    old_to_remove.setdefault(pemail, set()).add(sid)
                elif kind == "device" and pemail not in devs:
                    orphans.setdefault(pemail, set()).add(sid)
                # 'other' (lifeline/bridge-vision/TEST/ручное) → skip по построению

        # ── Немигрированные бездействующие кандидаты на удаление ──
        inactive: list[str] = [
            e for e, d in devs.items()
            if not d["client_uuid"] and node_cleanup.should_delete_inactive(
                d["client_uuid"], d["last_online_at"], d["created_at"],
                d["expires_at"], now, inactive_days)
        ]

        # ── РАССИНХРОН (мигрированный под длинным) — ТОЛЬКО счёт (лечит heal-скрипт) ──
        drift_emails: set[str] = set()
        for email, d in devs.items():
            if not d["client_uuid"]:
                continue
            cu = d["client_uuid"]
            for sid in sorted(d["assigned"]):
                panel = panel_by_sid.get(sid)
                if not panel:
                    continue
                pid = panel.get(email)
                if pid is not None and pid != cu:
                    drift_emails.add(email)
                    break

        # ───────────────────────── ОТЧЁТ ─────────────────────────
        old_nodes = sorted({s for v in old_to_remove.values() for s in v})
        orphan_nodes = sorted({s for v in orphans.values() for s in v})
        log.info("─" * 60)
        log.info("[(old)] найдено %d записей на нодах %s (%s)", len(old_to_remove), old_nodes,
                 "СНОСИМ ВСЕ принудительно (CLEANUP_DELETE_OLD=true) — оборвёт не-обновивших "
                 "мульти" if del_old else "НЕ трогаем (CLEANUP_DELETE_OLD не задан) — держат "
                 "длинный id для не-обновивших мульти")
        for i, (oe, sids) in enumerate(sorted(old_to_remove.items())):
            if i >= show:
                log.info("  … ещё %d", len(old_to_remove) - show)
                break
            log.info("  %s на %s", oe, [f"#{s}:{_nm(s)}" for s in sorted(sids)])

        log.info("─" * 60)
        log.info("[НЕмигрированные неактивные] %d к ПОЛНОМУ удалению (ноды+БД, порог %dд, без "
                 "оплаты вперёд) (%s)", len(inactive), inactive_days,
                 "УДАЛЯЕМ (CLEANUP_DELETE_INACTIVE=true)" if del_inactive else "только отчёт")
        for i, e in enumerate(sorted(inactive)):
            if i >= show:
                log.info("  … ещё %d", len(inactive) - show)
                break
            d = devs[e]
            lo = d["last_online_at"].isoformat() if d["last_online_at"] else "никогда"
            log.info("  %s dev_id=%s last_online=%s", e, d["device_id"][:12], lo)

        log.info("─" * 60)
        log.info("[ORPHAN] per-device email на нодах, которых НЕТ в БД: %d на нодах %s "
                 "(%s)", len(orphans), orphan_nodes,
                 "СНОСИМ (CLEANUP_ORPHANS=true)" if do_orphans else "только отчёт")
        for i, (oe, sids) in enumerate(sorted(orphans.items())):
            if i >= show:
                log.info("  … ещё %d", len(orphans) - show)
                break
            log.info("  %s на %s", oe, [f"#{s}:{_nm(s)}" for s in sorted(sids)])

        if drift_emails:
            log.info("─" * 60)
            log.warning("[РАССИНХРОН] мигрированных под ДЛИННЫМ id на ноде: %d — этот "
                        "скрипт их НЕ лечит. Сначала прогони heal_short_uuid_nodes.py "
                        "(HEAL_APPLY=true), потом этот cleanup.", len(drift_emails))

        if not apply:
            log.info("─" * 60)
            log.info("DRY-RUN: ничего не менял. Боевой прогон — CLEANUP_APPLY=true + нужные "
                     "операции (CLEANUP_DELETE_INACTIVE / CLEANUP_DELETE_OLD / CLEANUP_ORPHANS).")
            return

        if not (del_inactive or del_old or do_orphans):
            log.warning("CLEANUP_APPLY задан, но НИ ОДНА операция не выбрана "
                        "(CLEANUP_DELETE_INACTIVE / CLEANUP_DELETE_OLD / CLEANUP_ORPHANS). "
                        "Нечего делать — выход.")
            return

        # ───────────────────────── APPLY (по отдельным флагам) ─────────────────────────
        log.info("─" * 60)
        log.info("APPLY: del_inactive=%s del_old=%s orphans=%s", del_inactive, del_old, do_orphans)

        # 1. Полное удаление немигрированных неактивных подписок (device_service.delete_device).
        del_done = del_fail = 0
        if del_inactive:
            for e in inactive:
                d = devs[e]
                try:
                    async with pool.acquire() as conn:
                        await device_service.delete_device(conn, d["user_id"], d["device_id"])
                    del_done += 1
                except Exception as ex:  # noqa: BLE001
                    del_fail += 1
                    log.warning("удаление %s (dev=%s) fail: %s", e, d["device_id"][:12], ex)
            log.info("Неактивные: удалено %d / %d (сбоев %d)", del_done, len(inactive), del_fail)

        # 2. Снос (old) — ТОЛЬКО по CLEANUP_DELETE_OLD (оборвёт не-обновивших мульти; делать,
        # когда участники сошлись на короткий). По нодам, где найден.
        old_done = old_fail = 0
        if del_old:
            for oe, sids in old_to_remove.items():
                try:
                    failed = await xray_api.remove_client_by_email(oe, servers_filter=sids)
                    if failed:
                        old_fail += 1
                        log.warning("(old) %s: не снят с %s", oe, sorted(set(failed)))
                    else:
                        old_done += 1
                except Exception as e:  # noqa: BLE001
                    old_fail += 1
                    log.warning("(old) %s снос fail: %s", oe, e)
            log.info("(old): снято %d / %d (сбоев %d)", old_done, len(old_to_remove), old_fail)

        # 3. ORPHAN — только по CLEANUP_ORPHANS.
        orph_done = 0
        if do_orphans:
            orph_fail = 0
            for oe, sids in orphans.items():
                try:
                    failed = await xray_api.remove_client_by_email(oe, servers_filter=sids)
                    if failed:
                        orph_fail += 1
                    else:
                        orph_done += 1
                except Exception as ex:  # noqa: BLE001
                    orph_fail += 1
                    log.warning("orphan %s снос fail: %s", oe, ex)
            log.info("Orphan: снято %d / %d (сбоев %d)", orph_done, len(orphans), orph_fail)

        log.info("─" * 60)
        log.info("ГОТОВО. неактивных-удалено=%s, (old)-снято=%s, orphan-снято=%s.",
                 (del_done if del_inactive else "пропущено"),
                 (old_done if del_old else "пропущено"),
                 (orph_done if do_orphans else "пропущено"))
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
