"""Проверка консистентности после миграции на per-device email.

Запуск:
    python check_migration.py

Использует тот же преамбулу что migrate_to_per_device.py — подхватывает .env
сам, не требует export'ов в shell.
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_ENV_FILE = ROOT / ".env"
if _ENV_FILE.exists():
    try:
        from dotenv import load_dotenv  # type: ignore[import-not-found]

        load_dotenv(_ENV_FILE)
    except ImportError:
        pass

os.environ.setdefault("BOT_TOKEN", "check")
os.environ.setdefault("DB_PASS", "check")

from core import db  # noqa: E402


GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
DIM = "\033[2m"
RESET = "\033[0m"


def mark(ok: bool) -> str:
    return f"{GREEN}OK{RESET}" if ok else f"{RED}FAIL{RESET}"


async def main() -> int:
    pool = await db.get_pool()
    failures = 0
    async with pool.acquire() as c:
        print(f"\n{DIM}=== БД-консистентность ==={RESET}")

        # Миграция намеренно пропускает is_deleted=TRUE юзеров (см. migrate_db).
        rows = await c.fetch(
            "SELECT user_id, tg_id, google_id, username, is_deleted, is_inactive "
            "FROM users WHERE user_short IS NULL"
        )
        active_without_short = [r for r in rows if not r["is_deleted"]]
        deleted_without_short = [r for r in rows if r["is_deleted"]]
        ok = not active_without_short
        failures += not ok
        print(f"[{mark(ok)}] активные users без user_short: {len(active_without_short)}")
        for r in active_without_short[:5]:
            print(
                f"        {YELLOW}user_id={r['user_id']}{RESET} tg_id={r['tg_id']} "
                f"google_id={r['google_id']!r} username={r['username']!r} "
                f"is_inactive={r['is_inactive']}"
            )
        if deleted_without_short:
            print(
                f"        {DIM}(дополнительно: {len(deleted_without_short)} "
                f"удалённых юзеров без user_short — норма, миграция их пропускает){RESET}"
            )

        devices_without_short = await c.fetchval(
            "SELECT COUNT(*) FROM devices WHERE device_short IS NULL"
        )
        ok = devices_without_short == 0
        failures += not ok
        print(f"[{mark(ok)}] devices без device_short: {devices_without_short}")

        dup_user_short = await c.fetch(
            "SELECT user_short, COUNT(*) AS n FROM users "
            "WHERE user_short IS NOT NULL GROUP BY user_short HAVING COUNT(*) > 1"
        )
        ok = not dup_user_short
        failures += not ok
        print(f"[{mark(ok)}] дубликаты user_short: {len(dup_user_short)}")
        for r in dup_user_short[:5]:
            print(f"        {YELLOW}{r['user_short']}{RESET} ×{r['n']}")

        dup_device_short = await c.fetch(
            "SELECT user_id, device_short, COUNT(*) AS n FROM devices "
            "WHERE device_short IS NOT NULL GROUP BY user_id, device_short HAVING COUNT(*) > 1"
        )
        ok = not dup_device_short
        failures += not ok
        print(f"[{mark(ok)}] дубликаты device_short внутри юзера: {len(dup_device_short)}")
        for r in dup_device_short[:5]:
            print(f"        user_id={r['user_id']} short={r['device_short']} ×{r['n']}")

        print(f"\n{DIM}=== Счётчики ==={RESET}")
        active_users = await c.fetchval(
            "SELECT COUNT(*) FROM users WHERE is_deleted = FALSE"
        )
        total_devices = await c.fetchval("SELECT COUNT(*) FROM devices")
        active_servers = await c.fetchval(
            "SELECT COUNT(*) FROM servers WHERE is_active = TRUE"
        )
        # Сколько per-device email'ов планово должно быть на каждой панели:
        # по одному на каждое устройство активного юзера.
        per_panel_expected = await c.fetchval(
            "SELECT COUNT(*) FROM users u "
            "JOIN devices d ON d.user_id = u.user_id "
            "WHERE u.is_deleted = FALSE "
            "  AND u.user_short IS NOT NULL "
            "  AND d.device_short IS NOT NULL"
        )
        print(f"        users (активных):       {active_users}")
        print(f"        devices (всего):        {total_devices}")
        print(f"        servers (активных):     {active_servers}")
        print(f"        per-device email'ов на каждой панели должно быть: "
              f"{YELLOW}{per_panel_expected}{RESET}")
        print(f"        (cleanup_orphans на панели тоже должен видеть "
              f"≈{per_panel_expected} клиентов на сервер)")

        print(f"\n{DIM}=== Пример per-device email'ов ==={RESET}")
        sample = await c.fetch(
            "SELECT u.tg_id, u.user_short, d.device_short, d.name, "
            "       u.user_short || '_' || d.device_short AS email "
            "FROM users u JOIN devices d ON d.user_id = u.user_id "
            "WHERE u.user_short IS NOT NULL AND d.device_short IS NOT NULL "
            "  AND u.is_deleted = FALSE "
            "ORDER BY u.user_id, d.created_at LIMIT 5"
        )
        for r in sample:
            print(
                f"        tg={r['tg_id']}  {YELLOW}{r['email']}{RESET}  "
                f"({r['name'] or '—'})"
            )

    await pool.close()

    print()
    if failures:
        print(f"{RED}=== Итог: {failures} проблем(ы) ==={RESET}")
        return 1
    print(f"{GREEN}=== Итог: всё ок ==={RESET}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
