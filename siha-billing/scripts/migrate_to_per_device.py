"""Одноразовый скрипт миграции на per-device email.

Что делает:
  1. Накатывает ALTER'ы из migrate.py (если ещё не были).
  2. Выдаёт user_short каждому юзеру в users (где пусто) и device_short
     каждому устройству в devices (где пусто).
  3. На каждом активном 3x-ui сервере:
     • для каждого юзера находит старого shared-клиента user{tg_id},
     • извлекает его UUID/password/auth/subId из settings.clients[],
     • для самого раннего (по created_at) устройства этого юзера создаёт
       нового клиента с email = email_for_device(...) и НАСЛЕДОВАННЫМИ
       секретами — это сохраняет работающую подписку,
     • для остальных устройств создаёт нового клиента с новыми секретами,
     • удаляет старого shared-клиента.

Запуск:
    python migrate_to_per_device.py --dry-run        # план без изменений
    python migrate_to_per_device.py --apply          # применить, все серверы
    python migrate_to_per_device.py --apply --only-server-id 2

Идемпотентность:
  • БД-часть пробегается ON CONFLICT и WHERE NULL — повторный запуск
    ничего не сломает.
  • xray-часть проверяет наличие per-device клиента на панели и
    наличие старого shared-клиента — пропускает уже мигрировавших.
"""

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Сначала подгружаем .env (на бекенде systemd даёт переменные только сервисам,
# CLI их не видит) — ДО setdefault'ов, иначе они зафиксируют пустышки и
# load_dotenv(override=False) их не перезатрёт.
_ENV_FILE = ROOT / ".env"
if _ENV_FILE.exists():
    try:
        from dotenv import load_dotenv  # type: ignore[import-not-found]

        load_dotenv(_ENV_FILE)
    except ImportError:
        pass

# Заглушки — только для случая когда .env отсутствует вовсе. На рабочем
# бекенде они никогда не сработают (.env есть и уже загружен выше).
os.environ.setdefault("BOT_TOKEN", "migrate")
os.environ.setdefault("DB_PASS", "migrate")

import httpx  # noqa: E402

from core import db  # noqa: E402
from stores import users_store  # noqa: E402
from panel import xray_api  # noqa: E402
from stores.server_store import get_active_servers, get_server  # noqa: E402

logging.basicConfig(level="INFO", format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("migrate_per_device")


# ────────── БД часть ──────────
async def migrate_db(conn, *, apply: bool) -> dict:
    """Выдаёт user_short / device_short. Возвращает счётчики действий."""
    stats = {"users_updated": 0, "devices_updated": 0, "users_total": 0, "devices_total": 0}
    users = await conn.fetch(
        "SELECT user_id, user_short FROM users WHERE is_deleted = FALSE ORDER BY user_id",
    )
    stats["users_total"] = len(users)
    for u in users:
        if u["user_short"]:
            continue
        if not apply:
            log.info("[dry-run] users.user_id=%s — выдать user_short", u["user_id"])
            stats["users_updated"] += 1
            continue
        short = await users_store.allocate_user_short(conn)
        await conn.execute(
            "UPDATE users SET user_short = $1 WHERE user_id = $2 AND user_short IS NULL",
            short, u["user_id"],
        )
        stats["users_updated"] += 1
        log.info("users.user_id=%s → user_short=%s", u["user_id"], short)

    # tg_id заполняем для всех записей, где он пусто но user_id есть.
    if apply:
        await conn.execute(
            "UPDATE users SET tg_id = user_id WHERE tg_id IS NULL AND user_id IS NOT NULL",
        )

    devices = await conn.fetch(
        "SELECT id, user_id, device_short FROM devices ORDER BY created_at, id",
    )
    stats["devices_total"] = len(devices)
    for d in devices:
        if d["device_short"]:
            continue
        if not apply:
            log.info("[dry-run] devices.id=%s user=%s — выдать device_short",
                     d["id"], d["user_id"])
            stats["devices_updated"] += 1
            continue
        short = await users_store.allocate_device_short(conn, d["user_id"])
        await conn.execute(
            "UPDATE devices SET device_short = $1 WHERE id = $2 AND device_short IS NULL",
            short, d["id"],
        )
        stats["devices_updated"] += 1
        log.info("devices.id=%s user=%s → device_short=%s", d["id"], d["user_id"], short)

    return stats


# ────────── xray часть ──────────
async def fetch_user_devices(conn) -> dict[int, list[dict]]:
    """user_id → отсортированный по created_at список {id, device_short}."""
    rows = await conn.fetch(
        """SELECT u.user_id, u.user_short, d.id AS device_id, d.device_short, d.created_at
             FROM users u
             JOIN devices d ON d.user_id = u.user_id
            WHERE u.is_deleted = FALSE
            ORDER BY u.user_id, d.created_at ASC, d.id""",
    )
    by_user: dict[int, list[dict]] = {}
    for r in rows:
        by_user.setdefault(r["user_id"], []).append({
            "user_short": r["user_short"],
            "device_id": r["device_id"],
            "device_short": r["device_short"],
        })
    return by_user


async def migrate_server(client: httpx.AsyncClient, server: dict,
                         by_user: dict[int, list[dict]],
                         *, apply: bool, inherit_first: bool) -> dict:
    """Возвращает счётчики действий по этому серверу."""
    stats = {"migrated_users": 0, "created_clients": 0, "deleted_old": 0,
             "skipped_no_old": 0, "errors": 0}
    base_url = xray_api._base_url(server)
    auth = await xray_api.get_auth_kwargs(client, server)
    if not auth:
        log.warning("[%s] нет авторизации, пропускаю", server.get("name"))
        return stats

    version = await xray_api._detect_panel_version(client, base_url, auth, server)
    mode = await xray_api._detect_mode(client, base_url, auth, server)
    if mode != xray_api.MODE_V32:
        log.warning("[%s] mode=%s — миграция поддерживает только v3.2+, пропускаю",
                    server.get("name"), mode)
        return stats
    if not xray_api._is_v325_plus(version):
        log.warning("[%s] версия панели %s < 3.2.5 — миграция требует 3.2.5+",
                    server.get("name"), version)
        return stats

    inbounds = await xray_api._fetch_inbounds(client, base_url, auth, server.get("name", ""))
    eligible = xray_api._eligible_inbounds(inbounds, tariff="Standard")
    if not eligible:
        log.warning("[%s] нет eligible inbound'ов, пропускаю", server.get("name"))
        return stats
    eligible_ids = [int(inb["id"]) for inb in eligible]

    for user_id, devices in by_user.items():
        if not devices:
            continue
        user_short = devices[0]["user_short"]
        old_email = f"user{user_id}"

        # Уже мигрирован? Проверяем по наличию нового клиента + отсутствию старого.
        first = devices[0]
        new_email_first = users_store.email_for_device(user_short, first["device_short"])
        existing_new, _ids, _err = await xray_api._v32_get(
            client, base_url, auth, new_email_first,
        )
        existing_old, _ids2, _err2 = await xray_api._v32_get(
            client, base_url, auth, old_email,
        )
        if existing_new is not None and existing_old is None:
            log.info("[%s] user=%s уже мигрирован, пропускаю",
                     server.get("name"), user_id)
            continue

        # По умолчанию — никакого наследования секретов, ВСЕ устройства получают
        # свежие UUID/password/auth/subId. Клиенты с auto-sync subscription URL
        # подхватят их при следующем обновлении подписки.
        # Если флаг --inherit-first-device включён — первое устройство получает
        # старые секреты, чтобы избежать разрыва на нём.
        inherited = {}
        if inherit_first and existing_old is not None:
            uuid_str = xray_api._find_client_uuid_in_inbounds(inbounds, old_email)
            if uuid_str:
                inherited = {
                    "id": uuid_str,
                    "password": existing_old.get("password") or "",
                    "auth": existing_old.get("auth") or "",
                    "subId": existing_old.get("subId") or "",
                }
        if existing_old is None:
            log.info("[%s] user=%s — старого клиента нет на панели, создаю всё с нуля",
                     server.get("name"), user_id)
            stats["skipped_no_old"] += 1

        for idx, d in enumerate(devices):
            new_email = users_store.email_for_device(user_short, d["device_short"])
            secrets = inherited if (idx == 0 and inherited) else None
            log.info("[%s] %s user=%s device=%s email=%s%s",
                     "ДОБАВЛЯЮ" if apply else "[dry-run] добавил бы",
                     server.get("name"), user_id, d["device_id"], new_email,
                     " (наследует секреты)" if secrets else "")
            if not apply:
                stats["created_clients"] += 1
                continue
            ok, err = await xray_api._v32_add(
                client, base_url, auth, new_email, eligible_ids,
                eligible_inbounds=eligible,
                version=version,
                inherited_secrets=secrets,
            )
            if not ok:
                log.warning("[%s] add %s: %s", server.get("name"), new_email, err)
                stats["errors"] += 1
                continue
            stats["created_clients"] += 1

        # После создания всех новых per-device клиентов удаляем старого.
        if existing_old is not None:
            if apply:
                ok, err = await xray_api._v32_delete(client, base_url, auth, old_email)
                if ok:
                    stats["deleted_old"] += 1
                    log.info("[%s] DEL старого %s", server.get("name"), old_email)
                else:
                    log.warning("[%s] DEL %s: %s", server.get("name"), old_email, err)
                    stats["errors"] += 1
            else:
                log.info("[%s] [dry-run] удалил бы старого %s",
                         server.get("name"), old_email)
                stats["deleted_old"] += 1
        stats["migrated_users"] += 1

    return stats


# ────────── main ──────────
async def amain(args) -> int:
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        log.info("=== БД-часть ===")
        db_stats = await migrate_db(conn, apply=args.apply)
        log.info("Пользователей всего: %s, выдали user_short: %s",
                 db_stats["users_total"], db_stats["users_updated"])
        log.info("Устройств всего: %s, выдали device_short: %s",
                 db_stats["devices_total"], db_stats["devices_updated"])

        by_user = await fetch_user_devices(conn)

    log.info("=== xray-часть ===")
    if args.only_server_id:
        async with pool.acquire() as conn:
            server = await get_server(conn, args.only_server_id)
        if not server or not server.get("is_active"):
            log.error("Сервер id=%s не найден или выключен", args.only_server_id)
            return 2
        servers = [server]
    else:
        servers = await get_active_servers()

    async with httpx.AsyncClient(verify=False) as client:
        for srv in servers:
            log.info("--- %s (id=%s) ---", srv.get("name"), srv.get("id"))
            stats = await migrate_server(
                client, srv, by_user,
                apply=args.apply, inherit_first=args.inherit_first_device,
            )
            log.info("[%s] итог: %s", srv.get("name"), stats)

    if not args.apply:
        log.info("Это был dry-run. Запусти с --apply чтобы применить.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true", help="печать плана без изменений")
    g.add_argument("--apply", action="store_true", help="применить изменения")
    ap.add_argument("--only-server-id", type=int, default=None,
                    help="мигрировать только этот сервер (для теста)")
    ap.add_argument("--inherit-first-device", action="store_true",
                    help="первое (по created_at) устройство юзера наследует "
                         "UUID/password/auth/subId старого shared-клиента. "
                         "По умолчанию — все устройства получают свежие секреты.")
    args = ap.parse_args()
    return asyncio.run(amain(args))


if __name__ == "__main__":
    sys.exit(main())
