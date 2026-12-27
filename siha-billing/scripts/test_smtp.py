"""Диагностика SMTP — проверка доступности и отправки тестового письма.

Запуск:
    python test_smtp.py [email@example.com]

Без аргумента — берёт SMTP_USER как получателя (отправляет письмо себе).
"""

import asyncio
import socket
import sys
import time

from core import config

from core import mail



def _check_tcp_port(host: str, port: int, timeout: float = 5.0) -> tuple[bool, str]:
    start = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            elapsed = (time.monotonic() - start) * 1000
            return True, f"открыт ({elapsed:.0f}мс)"
    except TimeoutError:
        return False, "TIMEOUT — порт закрыт провайдером или firewall"
    except socket.gaierror as e:
        return False, f"DNS ошибка: {e}"
    except OSError as e:
        return False, f"ошибка: {e}"


async def main() -> int:
    print("\n=== Email-диагностика ===\n")
    backend = mail.active_backend()
    print(f"Активный backend: {backend.upper()}")
    print()

    if backend == "resend":
        print("RESEND_API_KEY: (задан)")
        print(f"FROM:           {config.SMTP_FROM or 'onboarding@resend.dev (тестовый)'}")
        print("Транспорт:      HTTPS:443 → api.resend.com")
        ok, info = _check_tcp_port("api.resend.com", 443)
        print(f"\n1. Проверка TCP api.resend.com:443: {('✅ ' + info) if ok else ('❌ ' + info)}")
    elif backend == "unisender":
        print("UNISENDER_API_KEY: (задан)")
        print(f"FROM:              {config.SMTP_FROM}")
        print("Транспорт:         HTTPS:443 → go1.unisender.ru")
        ok, info = _check_tcp_port("go1.unisender.ru", 443)
        print(f"\n1. Проверка TCP go1.unisender.ru:443: {('✅ ' + info) if ok else ('❌ ' + info)}")
    elif backend == "smtp":
        print(f"HOST:           {config.SMTP_HOST}")
        print(f"PORT:           {config.SMTP_PORT}")
        print(f"USER:           {config.SMTP_USER}")
        print(f"PASS:           {'(задан)' if config.SMTP_PASS else '(пусто)'}")
        print(f"FROM:           {config.SMTP_FROM}")
        print(f"USE_TLS:        {config.SMTP_USE_TLS}")
        print(f"USE_STARTTLS:   {config.SMTP_USE_STARTTLS}")
        ok, info = _check_tcp_port(config.SMTP_HOST, config.SMTP_PORT)
        print(f"\n1. Проверка TCP {config.SMTP_HOST}:{config.SMTP_PORT}: {('✅ ' + info) if ok else ('❌ ' + info)}")
        if not ok:
            print()
            print("   VDS-провайдер скорее всего блокирует исходящие SMTP-порты.")
            print("   Решения:")
            print("     • В .env поставь RESEND_API_KEY (бесплатно на resend.com)")
            print("     • Или UNISENDER_API_KEY (российский, go.unisender.ru)")
            print("     • Оба используют HTTPS:443 — точно не блокируется")
            return 1
    else:
        print("❌ Ни одного backend не настроено в .env")
        print("   Добавь хотя бы один:")
        print("     • RESEND_API_KEY=re_...")
        print("     • или UNISENDER_API_KEY=...")
        print("     • или SMTP_HOST/USER/PASS")
        return 1

    if not ok:
        return 1

    # Тестовая отправка
    fallback_to = config.SMTP_FROM or config.SMTP_USER or ""
    to = sys.argv[1] if len(sys.argv) > 1 else fallback_to
    if not to:
        print("\n❌ Не указан получатель. Запусти: python test_smtp.py твой@email")
        return 1
    print(f"\n2. Тестовая отправка на {to}...")
    try:
        await mail.send_verification_code(to, "TEST42")
        print(f"   ✅ Письмо отправлено! Проверь почту {to}")
        print("      (загляни в «Спам», если в Inbox нет)")
        return 0
    except mail.MailError as e:
        print(f"   ❌ {e}")
        return 1
    except Exception as e:
        print(f"   ❌ {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
