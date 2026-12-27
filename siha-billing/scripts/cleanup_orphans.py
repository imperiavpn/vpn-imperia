#!/usr/bin/env python3
"""Удаление осиротевших клиентов на 3x-ui панелях.

Сравнивает email'ы клиентов на каждой панели с устройствами в БД
(таблица devices) и удаляет тех, кто соответствует нашему шаблону
email'а, но не привязан к существующему устройству.

Поддерживаемые форматы:
  {USER_SHORT}_{DEVICE_SHORT}             — текущий (per-device, v3.2.5+)
  {USER_SHORT}_{DEVICE_SHORT}_iN          — legacy (per-inbound, до v3.2)
  user{tg_id}                              — старый shared-client (до перехода
                                             на per-device)
  user{tg_id}_{SHORT}                      — очень старый per-device email
  user{tg_id}_{SHORT}_iN                   — самый старый legacy

Клиенты с email-ом, не подходящим под шаблон (созданные вручную через
UI панели — `ddta0b3u`, `ych18knz` и т.п.), не трогаются.

Запуск:
    python cleanup_orphans.py             # dry-run
    python cleanup_orphans.py --apply     # реально удаляет
"""

import argparse
import asyncio
import logging
import re
from collections import defaultdict

import httpx

from core import db

from panel import xray_api

from stores.server_store import get_active_servers

logging.basicConfig(level="INFO", format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("cleanup")

# Per-device формат: 7 hex uppercase + _ + 4 hex uppercase, опционально _iN
# legacy.
EMAIL_RE_PER_DEVICE = re.compile(r"^([0-9A-F]{7})_([0-9A-F]{4})(?:_i\d+)?$")

# Старый shared-client / per-device формат на основе tg_id — нужен для
# подчистки клиентов оставшихся после миграции и для бэкап-сценариев.
EMAIL_RE_LEGACY_TG = re.compile(r"^user(\d+)(?:_[A-Za-z0-9]+)?(?:_i\d+)?$")


async def get_active_keys() -> tuple[set[str], set[str]]:
    """Возвращает (per_device_emails, legacy_tg_ids):
      • per_device_emails — set «{user_short}_{device_short}» по всем устройствам;
      • legacy_tg_ids — set tg_id (как строка) для подчистки старых клиентов
        вида user{tg_id} которые ещё не прошли миграцию.
    """
    per_device: set[str] = set()
    legacy_ids: set[str] = set()
    pool = await db.create_pool()
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT u.user_id, u.user_short, d.device_short "
                "FROM devices d JOIN users u ON u.user_id = d.user_id"
            )
        for r in rows:
            legacy_ids.add(str(r["user_id"]))
            if r["user_short"] and r["device_short"]:
                per_device.add(f"{r['user_short']}_{r['device_short']}")
    finally:
        await pool.close()
    return per_device, legacy_ids


def is_orphan(email: str, per_device_emails: set[str], legacy_tg_ids: set[str]) -> bool:
    """True — email похож на наш шаблон, но ему ничего не соответствует в БД."""
    m1 = EMAIL_RE_PER_DEVICE.match(email)
    if m1:
        base = f"{m1.group(1)}_{m1.group(2)}"
        return base not in per_device_emails
    m2 = EMAIL_RE_LEGACY_TG.match(email)
    if m2:
        return m2.group(1) not in legacy_tg_ids
    return False


async def panel_clients(client: httpx.AsyncClient, server: dict) -> dict[str, set[int]]:
    """Возвращает {email: {inbound_id, ...}} для всех клиентов на панели."""
    base_url = xray_api._base_url(server)
    auth = await xray_api.get_auth_kwargs(client, server)
    if not auth:
        log.warning("Нет авторизации на %s", server["name"])
        return {}

    inbounds = await xray_api._fetch_inbounds(client, base_url, auth, server["name"])
    email_to_inbounds: dict[str, set[int]] = defaultdict(set)
    for inb in inbounds:
        for stat in inb.get("clientStats") or []:
            email = stat.get("email")
            if email:
                email_to_inbounds[email].add(inb["id"])
        settings = xray_api._parse_json_field(inb.get("settings"))
        for c in settings.get("clients") or []:
            email = c.get("email")
            if email:
                email_to_inbounds[email].add(inb["id"])
    return email_to_inbounds


async def process_server(client: httpx.AsyncClient, server: dict,
                         per_device: set[str], legacy_ids: set[str],
                         apply: bool) -> tuple[int, int]:
    """Возвращает (orphan_count, deleted_count) для одного сервера."""
    base_url = xray_api._base_url(server)
    auth = await xray_api.get_auth_kwargs(client, server)
    if not auth:
        log.warning("Пропускаю %s — нет авторизации", server["name"])
        return 0, 0

    emails = await panel_clients(client, server)
    log.info("[%s] всего клиентов: %s", server["name"], len(emails))

    orphans = [(e, sorted(ids)) for e, ids in emails.items()
               if is_orphan(e, per_device, legacy_ids)]
    if not orphans:
        log.info("[%s] осиротевших не найдено", server["name"])
        return 0, 0

    deleted = 0
    for email, ids in sorted(orphans):
        if apply:
            ok, err = await xray_api._v32_delete(client, base_url, auth, email)
            if ok:
                log.info("[%s] DEL %s (inbounds=%s)", server["name"], email, ids)
                deleted += 1
            else:
                log.warning("[%s] ОШИБКА удаления %s: %s", server["name"], email, err)
        else:
            log.info("[%s] [dry-run] DEL %s (inbounds=%s)", server["name"], email, ids)
    return len(orphans), deleted


async def main(apply: bool) -> None:
    per_device, legacy_ids = await get_active_keys()
    log.info("В БД per-device email'ов: %s, legacy tg_id'ов: %s",
             len(per_device), len(legacy_ids))

    servers = await get_active_servers()
    log.info("Активных серверов: %s", len(servers))

    total_orphans = 0
    total_deleted = 0
    async with httpx.AsyncClient(verify=False) as client:
        for server in servers:
            log.info("=== %s ===", server["name"])
            orphans, deleted = await process_server(
                client, server, per_device, legacy_ids, apply,
            )
            total_orphans += orphans
            total_deleted += deleted

    if apply:
        log.info("Итого: помечено %s осиротевших, удалено %s", total_orphans, total_deleted)
    else:
        log.info("Итого (dry-run): %s осиротевших. Перезапусти с --apply, чтобы удалить.",
                 total_orphans)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true",
                        help="Реально удалять. Без флага — только печать (dry-run).")
    args = parser.parse_args()
    asyncio.run(main(args.apply))
