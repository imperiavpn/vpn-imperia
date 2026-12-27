#!/usr/bin/env python3
"""Sprint 1.B: одноразовая миграция — шифруем servers.password/api_token Fernet'ом.

Использование:
    cd /opt/vpn_billing/backend
    # 1. Сгенерировать ключ и добавить в .env:
    python -c "from cryptography.fernet import Fernet; print('SERVERS_FERNET_KEY=' + Fernet.generate_key().decode())"
    # вставить вывод в .env
    # 2. Перезапустить сервисы (sihaweb, sihaadmin, sihabot, sihaworker@*)
    # 3. Запустить эту миграцию:
    ./venv/bin/python scripts/encrypt_server_passwords.py

Идемпотентно: уже зашифрованные записи (с префиксом 'f1:') пропускаются.
Если SERVERS_FERNET_KEY не задан — скрипт выходит с ошибкой (защита от
случайного запуска, который попортил бы данные plaintext → plaintext).
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config

from core import crypto

from core import db



async def main() -> int:
    if not crypto.is_configured():
        print("❌ SERVERS_FERNET_KEY не задан в .env — миграция бессмысленна.")
        print("   Сгенерируй ключ: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\"")
        print("   Добавь в .env как SERVERS_FERNET_KEY=...")
        print("   Перезапусти сервисы и снова запусти эту миграцию.")
        return 1

    pool = await db.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT id, name, password, api_token FROM servers")
        if not rows:
            print("⚠️  В БД нет серверов — нечего мигрировать.")
            return 0

        encrypted_count = 0
        skipped_count = 0
        for r in rows:
            pwd = r["password"] or ""
            tok = r["api_token"] or ""
            pwd_enc = crypto.encrypt(pwd) if not pwd.startswith("f1:") else pwd
            tok_enc = crypto.encrypt(tok) if tok and not tok.startswith("f1:") else tok
            # Если оба уже зашифрованы — skip.
            if pwd_enc == pwd and tok_enc == tok:
                print(f"  ⊘ {r['name']}: уже зашифровано")
                skipped_count += 1
                continue
            await conn.execute(
                "UPDATE servers SET password = $1, api_token = $2 WHERE id = $3",
                pwd_enc, tok_enc, r["id"],
            )
            print(f"  ✓ {r['name']}: password+api_token зашифрованы")
            encrypted_count += 1

        print(f"\n✅ Готово. Зашифровано: {encrypted_count}, пропущено: {skipped_count}")

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
