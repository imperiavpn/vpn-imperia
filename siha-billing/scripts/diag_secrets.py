"""Диагностика СЕКРЕТОВ (ТОЛЬКО ЧТЕНИЕ): тот ли ключ видит процесс.

Зачем: «ключ зашифрован в credstore» и «сервис использует этот ключ» — разные
вещи. После `systemd-creds encrypt` нужен рестарт юнита, значение могло уехать
не в тот ключ, а по краям мог прилипнуть пробел/перевод строки (`echo` без
`-n`) — провайдер тогда отвечает 401, а длина выглядит правильной.

Скрипт печатает ОТПЕЧАТОК каждого ключа (первые/последние 4 символа, длина,
мусор по краям) — значения целиком НЕ показывает, вывод идёт в journald.
Сверь отпечаток с ключом в личном кабинете провайдера: совпали края и длина —
ключ тот. Ничего не меняет.

Запуск:
    sudo systemctl start sihabackfill@diag_secrets
    journalctl -u sihabackfill@diag_secrets --since "2 min ago" --no-pager
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core.security_utils import mask_secret  # noqa: E402

# Что проверяем: (ключ, где живёт, зачем). Порядок — по провайдерам.
_KEYS: list[tuple[str, str, str]] = [
    ("LAVA_SHOP_ID",        ".env (не секрет)", "id проекта в теле запроса к LAVA"),
    ("LAVA_SECRET_KEY",     "credstore",        "подпись Signature НАШИХ запросов к LAVA"),
    ("LAVA_WEBHOOK_SECRET", "credstore",        "проверка ВХОДЯЩИХ вебхуков LAVA"),
    ("PLATEGA_MERCHANT_ID", "credstore",        "заголовок X-MerchantId"),
    ("PLATEGA_API_KEY",     "credstore",        "заголовок X-Secret"),
]


async def _probe_lava_key(label: str, key: str) -> int:
    """ОДИН пробный запрос подписью на `key`. Возвращает HTTP-код (0 = сеть)."""
    from core import http_client
    from stores import payments
    url = f"{config.LAVA_BASE_URL}/business/invoice/status"
    raw = payments.lava_body_text(payments.lava_status_payload(
        shop_id=config.LAVA_SHOP_ID or "", order_id="siha-diag-no-such-order"))
    headers = {"Accept": "application/json", "Content-Type": "application/json",
               "Signature": payments.lava_sign(raw, key)}
    try:
        client = await http_client.get_external_client()
        r = await client.post(url, headers=headers, content=raw.encode("utf-8"), timeout=15.0)
    except Exception as e:                              # noqa: BLE001 — диагностика
        print(f"  подпись на {label:20s} сеть: {type(e).__name__} {e!r}")
        return 0
    verdict = {
        401: "❌ не принят",
        404: "✅ ПРИНЯТ (счёт не найден — так и должно быть)",
        422: "✅ ПРИНЯТ (ошибка валидации тела)",
        403: "⚠️ принят, но метод запрещён у проекта",
        200: "✅ ПРИНЯТ",
    }.get(r.status_code, "⚠️ неожиданный код")
    print(f"  подпись на {label:20s} HTTP {r.status_code} — {verdict}")
    if r.status_code != 404:
        print(f"      тело: {(r.text or '')[:200]}")
    return r.status_code


async def _probe_lava() -> None:
    """ЖИВАЯ проверка: КАКОЙ из ключей принимает LAVA для подписи наших запросов.

    Спрашиваем статус ЗАВЕДОМО НЕСУЩЕСТВУЮЩЕГО счёта — ничего не создаём и не
    меняем. Верная подпись → 404 (счёт не найден) или 422; неверная → 401.
    Пробуем оба ключа проекта: так видно и «ключ не тот», и «ключи перепутаны
    местами» (секретный записан в LAVA_WEBHOOK_SECRET и наоборот).
    Подпись считают боевые функции — проверка = тот же путь, что у оплаты.
    """
    if not config.LAVA_SHOP_ID:
        print("\n[probe LAVA] пропущен: нет LAVA_SHOP_ID")
        return
    print(f"\n[probe LAVA] POST {config.LAVA_BASE_URL}/business/invoice/status"
          f" · shopId {config.LAVA_SHOP_ID} (несуществующий orderId, ничего не создаём)")
    keys = [("LAVA_SECRET_KEY", config.LAVA_SECRET_KEY)]
    if config.LAVA_WEBHOOK_SECRET and config.LAVA_WEBHOOK_SECRET != config.LAVA_SECRET_KEY:
        keys.append(("LAVA_WEBHOOK_SECRET", config.LAVA_WEBHOOK_SECRET))
    codes = {}
    for label, key in keys:
        if not key:
            print(f"  подпись на {label:20s} пропущена: ключ не задан")
            continue
        codes[label] = await _probe_lava_key(label, key)
    ok = [lbl for lbl, c in codes.items() if c in (200, 403, 404, 422)]
    if not ok:
        print("  → НИ ОДИН ключ не принят. Значит дело не в том, какой ключ куда записан:")
        print("    либо ключи/shopId не от этого API (LAVA.ru Business ≠ LAVA.top),")
        print("    либо ключ перевыпущен в кабинете, либо проект не активирован.")
    elif ok == ["LAVA_WEBHOOK_SECRET"]:
        print("  → КЛЮЧИ ПЕРЕПУТАНЫ МЕСТАМИ: запросы подписывает тот, что лежит в")
        print("    LAVA_WEBHOOK_SECRET. Поменяй значения этих двух ключей в credstore.")
    else:
        print("  → LAVA_SECRET_KEY принят: авторизация в порядке.")


def main() -> None:
    unit = Path(".").resolve().name
    print(f"[diag_secrets] что видит процесс (WorkingDirectory={unit})")
    print("  ⚠️ отпечаток = первые/последние 4 символа + длина; значение не печатается\n")
    for name, where, why in _KEYS:
        value = getattr(config, name, None)
        print(f"  {name:22s} {mask_secret(value)}")
        print(f"  {'':22s} ← {where}; {why}")
    print("\nЕсли ключ «НЕ ЗАДАН», а файл в /etc/credstore.encrypted/ есть — юниту не")
    print("прописан LoadCredentialEncrypted (sihaweb/sihabot/sihaadmin/sihaworker@/")
    print("sihabackfill@). Если края не сходятся с ЛК провайдера — перешифруй ключ")
    print("(echo -n, без перевода строки) и перезапусти sihaweb sihabot sihaadmin.")
    try:
        asyncio.run(_probe_lava())
    except Exception as e:                              # noqa: BLE001 — диагностика не падает
        print(f"\n[probe LAVA] не выполнен: {type(e).__name__} {e!r}")


if __name__ == "__main__":
    main()
