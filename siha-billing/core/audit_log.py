"""Sprint 5.A: лог админских действий.

Используется для:
  • compliance / журнал «кто что сделал» (изменения баланса, удаления юзеров)
  • debug «кто это нажал?» когда что-то пошло не так
  • alert'инг на массовые операции (50 удалений за минуту = alert)

Простой формат:
    log_action(conn, who, action, target=None, details=None)
        who:     "admin@1.2.3.4" — кто нажал
        action:  "user.delete.hard" — что произошло
        target:  "user_id=12345" — над чем
        details: {"reason": "тест"} — что записать в JSONB

Запросы — через get_recent / get_by_action для админ-UI.

fail-soft: всё в try/except — падение audit_log НЕ должно ронять основную
операцию (delete юзера должен пройти даже если audit_log упал).
"""

import asyncio
import json
import logging

log = logging.getLogger("audit_log")


async def log_action(conn, who: str, action: str,
                     target: str | None = None,
                     details: dict | None = None) -> None:
    """Записать запись в audit_log. fail-soft: при любой ошибке —
    только log.warning, чтобы не сломать основной flow."""
    try:
        await conn.execute(
            """INSERT INTO audit_log (who, action, target, details)
               VALUES ($1, $2, $3, $4::jsonb)""",
            who[:255], action[:100],
            (target or None) and target[:255],
            json.dumps(details) if details else None,
        )
    except Exception as e:
        log.warning("audit_log.log_action fail (%s/%s): %s", action, target, e)


async def log_action_bounded(pool, who: str, action: str, *,
                             target: str | None = None,
                             details: dict | None = None,
                             timeout: float = 5.0) -> bool:
    """Best-effort запись аудита с ЖЁСТКИМ бюджетом времени. Сама берёт коннект из
    `pool` и пишет через `log_action`, но НЕ даёт зависанию заблокировать вызывающий
    роут: и `acquire()`, и INSERT ограничены `timeout`. Возврат: True — записано,
    False — не успели/ошибка (только log.warning, наверх НЕ бросаем).

    Зачем отдельно от `log_action`: тот fail-soft лишь на ИСКЛЮЧЕНИЯХ, а зависший
    `await acquire()`/`execute()` — не исключение, а бесконечное ожидание (напр. лок
    таблицы audit_log от sihacleanup-retention или исчерпание отдельного admin-пула
    app.state.db). Снимает его только внешний `asyncio.timeout`: он отменяет запрос
    (asyncpg шлёт cancel в Postgres), коннект возвращается в пул. Нужна provision-роуту
    (M4/M5), где модалка «три точки» не должна крутиться из-за вторичного аудита."""
    try:
        async with asyncio.timeout(timeout):
            async with pool.acquire() as conn:
                await log_action(conn, who, action, target=target, details=details)
        return True
    except Exception as e:  # включая TimeoutError от asyncio.timeout — аудит вторичен
        log.warning("audit_log.log_action_bounded timeout/fail (%s/%s): %s",
                    action, target, e)
        return False


async def get_recent(conn, limit: int = 100,
                     action_prefix: str | None = None) -> list[dict]:
    """Последние N записей. Опциональный фильтр по префиксу action
    (например 'user.' даст user.delete.hard, user.balance, ...)."""
    if action_prefix:
        rows = await conn.fetch(
            """SELECT id, ts, who, action, target, details
               FROM audit_log
               WHERE action LIKE $1
               ORDER BY ts DESC LIMIT $2""",
            action_prefix + "%", min(int(limit), 1000),
        )
    else:
        rows = await conn.fetch(
            """SELECT id, ts, who, action, target, details
               FROM audit_log
               ORDER BY ts DESC LIMIT $1""",
            min(int(limit), 1000),
        )
    return [
        {
            "id": r["id"],
            "ts": r["ts"].isoformat() if r["ts"] else None,
            "who": r["who"],
            "action": r["action"],
            "target": r["target"],
            "details": r["details"],
        }
        for r in rows
    ]


def admin_who(request) -> str:
    """Извлекает «кто это» из request — для записи в who поле.
    Сейчас всех админов считаем одним лицом (один пароль на admin-панель),
    поэтому различаем по IP. Когда введём multi-admin — расширим."""
    try:
        from core.utils import real_ip
        ip = real_ip(request) or "?"
    except Exception:
        ip = "?"
    return f"admin@{ip}"
