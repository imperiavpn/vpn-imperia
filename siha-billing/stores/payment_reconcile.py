"""Event-triggered реконсайлер pending-платежей Platega.

Зачем: callback Platega — best-effort (60с таймаут + 3 ретрая × 5 мин, потом
бросается, см. docs/integrations/platega-api.md). Потерянный webhook
оставляет платёж «pending» в нашей БД навсегда. Джоба
`reconcile_pending_payments` (workers/arq_worker.py) запускается ПО СОБЫТИЮ
при создании платежа, опрашивает `GET /transaction/{id}` по всем pending в
окне и применяет финальные статусы тем же `payments.apply_payment_status`,
что и webhook.

Здесь — чистая/тестируемая часть: SQL отбора кандидатов и решение
«остановить ли цикл». Сам HTTP-цикл — в arq_worker (нужен ctx["db"]/redis).
"""

from __future__ import annotations

# Кандидаты на реконсиляцию: наши pending с provider_payment_id, созданные
# не позже чем `$1` минут назад. Старше окна — не трогаем (Platega их уже
# точно закрыла ~15 мин экспайром; переживший столько pending — дохлый,
# отдаём ручному admin-sync). LIMIT — защита от разрастания за один проход.
_SQL_RECONCILABLE = """
SELECT id, user_id, amount, status, provider_payment_id, provider,
       meta->>'order_id' AS order_id
  FROM payments
 WHERE status = 'pending' AND NOT EXISTS(SELECT 1 FROM orders o WHERE o.payment_id=payments.id)
   AND provider_payment_id IS NOT NULL
   AND created_at >= NOW() - ($1::int * INTERVAL '1 minute')
 ORDER BY created_at DESC
 LIMIT 500
"""


async def fetch_reconcilable(conn, window_min: int):
    """pending-платежи в окне свежести. Возвращает asyncpg-строки
    (id, user_id, amount, status, provider_payment_id, provider, order_id) —
    их скармливаем payments.get_transaction / apply_payment_status.
    `provider`+`order_id` нужны, чтобы спросить статус У СВОЕГО провайдера
    (у LAVA свой эндпоинт и свои статусы)."""
    return await conn.fetch(_SQL_RECONCILABLE, int(window_min))


def should_stop(pending_remaining: int, elapsed_sec: float,
                max_sec: float) -> bool:
    """Останавливать ли цикл реконсиляции.

    Стоп, если:
      • не осталось pending в окне (всё resolve'нулось → цель достигнута), ИЛИ
      • вышли за жёсткий потолок времени жизни цикла (страховка от вечного
        цикла, если какой-то платёж Platega так и не закрыла).

    Единый предикат для цикла и для теста — чтобы «когда останавливаемся»
    было покрыто без поднятия arq/Redis/HTTP.
    """
    if pending_remaining <= 0:
        return True
    if elapsed_sec >= max_sec:
        return True
    return False
