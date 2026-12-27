#!/usr/bin/env python3
"""Sprint 2.C.1: генератор bcrypt-хеша для ADMIN_PASSWORD_HASH в .env.

Использование:
    cd /opt/vpn_billing/backend
    ./venv/bin/python scripts/gen_admin_hash.py

Скрипт интерактивно спросит пароль (скрытый ввод через getpass), сгенерит
bcrypt-хеш cost=12 и распечатает строку для копирования в .env.
"""

import getpass
import sys

import bcrypt


def main() -> int:
    print("Sprint 2.C.1 admin password hasher")
    print("=" * 50)
    pwd1 = getpass.getpass("Новый ADMIN_PASSWORD: ")
    if len(pwd1) < 12:
        print("ERROR: пароль должен быть минимум 12 символов", file=sys.stderr)
        return 1
    pwd2 = getpass.getpass("Повторите пароль:    ")
    if pwd1 != pwd2:
        print("ERROR: пароли не совпали", file=sys.stderr)
        return 1
    h = bcrypt.hashpw(pwd1.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("utf-8")
    print()
    print("Готово. Вставьте в .env:")
    print(f"ADMIN_PASSWORD_HASH={h}")
    print()
    print("И удалите/закомментируйте ADMIN_PASSWORD=... (если был задан plaintext).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
