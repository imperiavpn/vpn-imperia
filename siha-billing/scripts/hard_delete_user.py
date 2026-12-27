#!/usr/bin/env python3
"""Sprint 3.B.fix10: CLI для полного удаления юзера из БД.

Использование:
    cd /opt/vpn_billing/backend
    ./venv/bin/python scripts/hard_delete_user.py <tg_user_id>

Что удаляется: устройства, транзакции, платежи, IP-логи, traffic_snapshots,
ref-связи, сам юзер. После /start с этого TG ID — регистрируется заново
как новый юзер (welcome-бонусы доступны снова).

VPN-панели НЕ чистит — это делает только админ-эндпоинт /admin/api/user/delete.
Здесь только БД. Если для тестов — хватает.
"""

import asyncio
import sys
from pathlib import Path

# scripts/ — подкаталог проекта. Добавляем родителя в sys.path чтобы
# импорты db/users_store резолвились без установки пакета.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import db

from stores import users_store



async def main(tg_user_id: int) -> int:
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        user = await conn.fetchrow(
            "SELECT user_id, username, email, user_short, "
            "       COALESCE(is_deleted, FALSE) AS is_deleted "
            "FROM users WHERE user_id = $1",
            tg_user_id,
        )
        if not user:
            print(f"❌ Юзер user_id={tg_user_id} не найден")
            return 1
        print(f"Найден: user_id={user['user_id']}, "
              f"username={user['username']!r}, email={user['email']!r}, "
              f"is_deleted={user['is_deleted']}")
        # Собираем xray-email'ы ДО удаления — потом users/devices будут стёрты.
        user_short = user["user_short"]
        device_rows = await conn.fetch(
            "SELECT device_short FROM devices "
            "WHERE user_id = $1 AND device_short IS NOT NULL",
            tg_user_id,
        )
        xray_emails = [
            users_store.email_for_device(user_short, r["device_short"])
            for r in device_rows if user_short
        ]
        confirm = input("Полностью удалить? (yes/no): ").strip().lower()
        if confirm != "yes":
            print("Отменено.")
            return 0
        device_ids = await users_store.hard_delete_user(conn, tg_user_id)
        print(f"✅ БД: юзер и {len(device_ids)} устройств удалены")
    # Sprint 3.C: чистим Redis-кеши /sub по всем удалённым device_ids.
    from stores import sub_cache

    for did in device_ids:
        await sub_cache.invalidate_device(str(did))
    if device_ids:
        print(f"✅ Redis: кеши /sub и IP-ZSET сброшены для {len(device_ids)} устройств")
    # Чистим VPN-панели вне Postgres transaction'а
    if xray_emails:
        from panel import xray_api

        ok_cnt, fail_cnt = 0, 0
        print(f"Чистим {len(xray_emails)} клиент(ов) на VPN-панелях...")
        for email in xray_emails:
            try:
                await xray_api.remove_client_by_email(email)
                ok_cnt += 1
                print(f"  ✓ {email}")
            except Exception as e:
                fail_cnt += 1
                print(f"  ✗ {email}: {type(e).__name__}: {e}")
        print(f"VPN cleanup: {ok_cnt} OK, {fail_cnt} fail")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(1)
    try:
        tg_id = int(sys.argv[1])
    except ValueError:
        print(f"❌ user_id должен быть числом, получено: {sys.argv[1]!r}")
        sys.exit(1)
    sys.exit(asyncio.run(main(tg_id)))
