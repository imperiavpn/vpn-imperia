"""Что РЕАЛЬНО отвечает платёжный провайдер по последним платежам (ТОЛЬКО ЧТЕНИЕ).

Зачем: ответ создания платежа целиком лежит в `payments.meta.create_response`,
но в UI показывается только ссылка. Чтобы понять, можем ли мы показывать
клиенту СВОЙ QR (СБП) вместо редиректа на форму провайдера, нужно увидеть
КЛЮЧИ ответа: Platega по доке при `paymentMethod: 2` отдаёт поле `qr`
(docs/integrations/platega-api.md), у LAVA в доступной доке его нет.

Печатает последние N платежей: провайдер, способ, статус, ключи и ЗНАЧЕНИЯ
ключевых полей ответа создания (включая `expired` — срок жизни счёта) и —
если есть qr-подобное поле — его тип и первые символы (сам QR не секрет, это
платёжная ссылка СБП, но печатаем кратко).

Для платежей в статусе `pending` дополнительно СПРАШИВАЕТ статус у провайдера
(тот же `payments.get_transaction`, что и кнопка «Проверить») и печатает сырой
ответ — так видно, почему платёж не закрылся: провайдер ещё держит его
открытым, вернул ошибку или отдал поле, которого мы не ждём. Статус НЕ
применяется (диагностика, не синк) — для применения есть кнопка в админке.
`POLL=0` отключает опрос.

Запуск:
    sudo systemctl start sihabackfill@diag_payment_qr
    journalctl -u sihabackfill@diag_payment_qr --since "2 min ago" --no-pager
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core import db  # noqa: E402
from core.utils import msk_char  # noqa: E402
from stores import payments  # noqa: E402

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("diag_payment_qr")

LIMIT = int(os.getenv("LIMIT", "10"))
POLL = os.getenv("POLL", "1") != "0"   # опрашивать ли статус у провайдера
# Поля ответа СОЗДАНИЯ, значения которых важны (срок жизни счёта и т.п.).
_SHOW_VALUES = ("status", "expired", "expire", "expiresIn", "amount", "sum",
                "include_service", "paymentMethod")
# Поля, которые могут нести QR/ссылку оплаты у любого провайдера.
_QR_KEYS = ("qr", "qrCode", "qr_code", "qrUrl", "qr_url", "image", "qrImage")
_LINK_KEYS = ("url", "redirect", "paymentUrl", "link")


def _preview(val: object, n: int = 80) -> str:
    """Короткий вид значения: тип + начало (длинную base64-картинку не печатаем целиком)."""
    s = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
    kind = "data:image" if s.startswith("data:image") else ("ссылка" if s.startswith("http") else "строка")
    return f"{kind}, {len(s)} символов: {s[:n]}{'…' if len(s) > n else ''}"


async def main() -> None:
    print("═══ Ответы провайдера при создании платежа (только чтение) ═══")
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""SELECT id, user_id, provider, amount, status, provider_payment_id,
                       meta->>'order_id' AS order_id,
                       {msk_char('created_at')} AS created_msk, meta
                  FROM payments ORDER BY id DESC LIMIT $1""", LIMIT)
    if not rows:
        print("Платежей нет.")
        return
    qr_seen = False
    pending: list = []
    for r in rows:
        if (r["status"] or "") == "pending" and r["provider_payment_id"]:
            pending.append(r)
        meta = r["meta"]
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except ValueError:
                meta = {}
        meta = meta or {}
        resp = meta.get("create_response") or {}
        method = meta.get("method") or "—"
        print(f"\n#{r['id']} {r['created_msk']} МСК · {r['provider']} · способ={method} · "
              f"{float(r['amount']):.2f}₽ · {r['status']} · tx={r['provider_payment_id']}")
        if not isinstance(resp, dict) or not resp:
            print("  ответ провайдера в meta не сохранён (платёж создан другим путём "
                  "или восстановлен вебхуком)")
            continue
        print(f"  ключи ответа: {sorted(resp)}")
        shown = {k: resp[k] for k in _SHOW_VALUES if resp.get(k) not in (None, "")}
        if shown:
            print(f"  значения: {json.dumps(shown, ensure_ascii=False)[:300]}")
        for k in _LINK_KEYS:
            if resp.get(k):
                print(f"  {k}: {_preview(resp[k])}")
        for k in _QR_KEYS:
            if resp.get(k):
                qr_seen = True
                print(f"  ✅ QR-поле «{k}»: {_preview(resp[k])}")
    if POLL and pending:
        print("\n═══ Опрос статуса у провайдера (pending, ничего не применяем) ═══")
        for r in pending:
            prov = r["provider"] or "platega"
            try:
                data = await payments.get_transaction(
                    r["provider_payment_id"], provider=prov, order_id=r["order_id"] or "")
            except payments.PaymentError as e:
                hint = getattr(e, "hint", "") or ""
                print(f"\n#{r['id']} {prov}: ОШИБКА — {e}" + (f" ({hint})" if hint else ""))
                continue
            except Exception as e:                                   # noqa: BLE001
                print(f"\n#{r['id']} {prov}: ОШИБКА — {type(e).__name__}: {e}")
                continue
            raw = data.get("status")
            ours = payments.map_any_status(prov, raw)
            print(f"\n#{r['id']} {prov} tx={r['provider_payment_id']} order={r['order_id'] or '—'}")
            print(f"  ответ: {json.dumps(data, ensure_ascii=False)[:600]}")
            print(f"  статус у провайдера: {raw!r} → наш: {ours}"
                  + ("  (значит кнопка «Проверить» закроет платёж)" if ours != "pending"
                     else "  — провайдер ВСЁ ЕЩЁ держит счёт открытым"))

    print("\n" + ("✅ QR от провайдера ЕСТЬ — можем показывать свой QR в боте/ЛК."
                  if qr_seen else
                  "❌ QR-поля ни в одном ответе нет. Для СБП-QR у себя нужен платёж "
                  "через провайдера, который его отдаёт (Platega, способ 2)."))


if __name__ == "__main__":
    asyncio.run(main())
