"""Алерт ВЛАДЕЛЬЦУ, когда клиенты не могут пополнить баланс (сбой создания платежа у Platega).

Пополнение — жизненно важная функция, поэтому:
- первая же неудача `create_payment` сразу шлёт сообщение в админ-форум (тот же, что
  Grafana/Alertmanager и чарджбэки: `notifications.notify_admin_alert`, ALERTS_CHAT_ID);
- повторные — не чаще `PAYMENT_FAIL_ALERT_THROTTLE_MIN` минут, со счётчиком сорвавшихся попыток;
- первая УСПЕШНАЯ оплата после сбоя — «✅ пополнение снова работает» (сколько длилось, сколько
  попыток сорвалось).

Состояние сбоя — в Redis, общее для sihaweb и sihabot (платят и из ЛК, и из бота). Redis
недоступен → троттл в памяти процесса (без спама). Ничего не блокирует: вызов уходит фоновой
задачей (`fire`), сбой алерта оплату не роняет. Гейт `PAYMENT_FAIL_ALERT_ENABLED` (hot).
Тексты — чистые `format_down_alert`/`format_recovered_alert` (тест=бой).
"""
from __future__ import annotations

from datetime import UTC
import asyncio
import html
import json
import logging
import time
from datetime import datetime

from core import config, redis_store

log = logging.getLogger(__name__)

_K_DOWN = "payalert:platega:down"     # {"since": ts} — пока сбой не восстановлен
_K_COUNT = "payalert:platega:count"   # сорвавшихся попыток за сбой
_K_SENT = "payalert:platega:sent"     # троттл повторных алертов (SET NX EX)
_DOWN_TTL = 3 * 24 * 3600             # забытый сбой сам истечёт через 3 суток

_SIDE_RU_OURS = "наша сторона"

# фолбэк без Redis (на процесс): начало сбоя, счётчик, время последнего алерта
_mem: dict = {"since": 0.0, "count": 0, "sent": 0.0}
_tasks: set = set()


def fire(coro) -> None:
    """Запустить корутину фоном, не дожидаясь (ссылку держим, чтобы GC не убил задачу)."""
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:                      # нет цикла событий — просто не шлём
        coro.close()
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def _topic() -> int:
    return int(getattr(config, "ALERTS_TOPIC_PAYMENTS", 0)
               or getattr(config, "ALERTS_TOPIC_CRIT", 0) or 0)


def _throttle_sec() -> int:
    try:
        return max(1, int(config.PAYMENT_FAIL_ALERT_THROTTLE_MIN or 15)) * 60
    except (TypeError, ValueError):
        return 15 * 60


def fmt_duration(sec: float) -> str:
    """ЧИСТАЯ: 45 → «45 с», 720 → «12 мин», 3900 → «1 ч 05 мин»."""
    s = max(0, int(sec))
    if s < 60:
        return f"{s} с"
    m = s // 60
    if m < 60:
        return f"{m} мин"
    return f"{m // 60} ч {m % 60:02d} мин"


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%d.%m %H:%M UTC") if ts else "?"


def format_down_alert(*, kind: str, side: str, hint: str, detail: str, user_id, amount,
                      count: int, since_ts: float, throttle_min: int,
                      provider: str = "platega") -> str:
    """ЧИСТАЯ: текст алерта «клиенты не могут пополнить» (HTML, всё внешнее экранировано).

    ⚠️ Имя провайдера берём из `provider`, а НЕ хардкодим «Platega»: сбой LAVA,
    подписанный Platega, уводит диагностику не туда (дек-2026).
    """
    from stores.payments import provider_label
    e = html.escape
    label = provider_label(provider)
    side_ru = {"ours": _SIDE_RU_OURS,
               "theirs_or_route": f"{label} или сеть до неё"}.get(side, "сторона не ясна")
    try:
        amt = f"{float(amount):.0f}₽"
    except (TypeError, ValueError):
        amt = "?"
    return (
        "🚨 <b>Клиенты не могут пополнить баланс</b>\n"
        f"{e(label)}: <code>{e(detail or kind or '?')}</code>\n"
        f"Похоже: <b>{e(side_ru)}</b> — {e(hint or '')}\n"
        f"Последняя попытка: юзер {e(str(user_id))}, {amt}\n"
        f"Сбой с {_when(since_ts)} · сорвалось попыток: {int(count)}\n"
        f"Повтор — не чаще раза в {int(throttle_min)} мин; когда оплата заработает — "
        "пришлю «восстановлено»."
    )


def format_recovered_alert(*, since_ts: float, now_ts: float, count: int) -> str:
    """ЧИСТАЯ: текст «пополнение снова работает»."""
    return (
        "✅ <b>Пополнение снова работает</b>\n"
        f"Сбой длился {fmt_duration(now_ts - since_ts)} (с {_when(since_ts)}), "
        f"сорвалось попыток: {int(count)}."
    )


async def _send(text: str) -> bool:
    from stores import notifications
    return await notifications.notify_admin_alert(text, thread_id=_topic())


async def alert_create_failed(*, kind: str, side: str, hint: str, detail: str,
                              user_id, amount, provider: str = "platega") -> bool:
    """Неудачное создание платежа: отметить сбой и (с троттлом) уведомить владельца."""
    if not config.PAYMENT_FAIL_ALERT_ENABLED:
        return False
    throttle = _throttle_sec()
    now = time.time()
    try:
        r = await redis_store.get_redis()
        await r.set(_K_DOWN, json.dumps({"since": now}), nx=True, ex=_DOWN_TTL)
        raw = await r.get(_K_DOWN)
        since = float(json.loads(raw).get("since", now)) if raw else now
        count = int(await r.incr(_K_COUNT))
        await r.expire(_K_COUNT, _DOWN_TTL)
        allow = bool(await r.set(_K_SENT, "1", nx=True, ex=throttle))
    except Exception as e:                              # noqa: BLE001 — Redis упал: троттл в памяти
        log.warning("payment_alerts: Redis недоступен (%r) — троттл в памяти", e)
        if not _mem["since"]:
            _mem["since"] = now
        _mem["count"] += 1
        since, count = _mem["since"], _mem["count"]
        allow = now - _mem["sent"] >= throttle
        if allow:
            _mem["sent"] = now
    if not allow:
        return False
    text = format_down_alert(kind=kind, side=side, hint=hint, detail=detail, user_id=user_id,
                             amount=amount, count=count, since_ts=since,
                             throttle_min=throttle // 60, provider=provider)
    try:
        return await _send(text)
    except Exception as e:                              # noqa: BLE001 — алерт не роняет оплату
        log.warning("payment_alerts: не удалось отправить алерт: %r", e)
        return False


async def alert_create_ok() -> bool:
    """Успешное создание платежа: если до этого был сбой — один раз «восстановлено»."""
    if not config.PAYMENT_FAIL_ALERT_ENABLED:
        return False
    now = time.time()
    try:
        r = await redis_store.get_redis()
        raw = await r.getdel(_K_DOWN)
        if not raw:
            return False
        count = int(await r.getdel(_K_COUNT) or 0)
        await r.delete(_K_SENT)
        since = float(json.loads(raw).get("since", now))
    except Exception:                                   # noqa: BLE001 — Redis упал: память
        if not _mem["since"]:
            return False
        since, count = _mem["since"], _mem["count"]
        _mem.update(since=0.0, count=0, sent=0.0)
    try:
        return await _send(format_recovered_alert(since_ts=since, now_ts=now, count=count))
    except Exception as e:                              # noqa: BLE001
        log.warning("payment_alerts: не удалось отправить «восстановлено»: %r", e)
        return False
