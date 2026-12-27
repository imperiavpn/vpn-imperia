"""Алерт о ТИХОЙ деградации панели 3x-ui (ноя-2026).

Боевой кейс (VDSina-Origin-ru-1, лечилось рестартом сервера): панель начинает отвечать
на `GET /panel/api/clients/links/{email}` как `HTTP 200, success=false,
msg="Obtain (record not found)"` для СУЩЕСТВУЮЩИХ клиентов. Всё «работает»: /sub отдаёт
подписку, но без подключений этой ноды (у обхода — без АВТО/СВОБОДЫ). В коде это было
только `log.warning` — владелец узнавал от клиентов в поддержке.

Теперь: ошибку считаем ПО СЕРВЕРУ за окно (`PANEL_DEGRADED_WINDOW_MIN`), и когда задето
≥ `PANEL_DEGRADED_MIN_CLIENTS` РАЗНЫХ клиентов — шлём алерт владельцу в тот же
админ-форум, что чарджбэки и платежи (`notifications.notify_admin_alert`), с троттлом
`PANEL_DEGRADED_THROTTLE_MIN` на сервер. Порог по разным клиентам, а не по запросам:
один клиент может ретраить сам, а три подряд — это уже панель.

Механику не изобретаем: счётчики/троттл в Redis и фоновая отправка (`payment_alerts.fire`)
— как в `stores/payment_alerts.py`. Нет Redis → алерт просто не шлётся (не ломаем /sub).
"""
from __future__ import annotations

import html
import logging

from core import config, redis_store
from stores.payment_alerts import fire  # общий fire-and-forget, второй не заводим

log = logging.getLogger(__name__)

_K_CLIENTS = "panelalert:{sid}:clients"   # set email'ов за окно
_K_SENT = "panelalert:{sid}:sent"         # троттл алерта по серверу

__all__ = ["fire", "is_degraded", "format_alert", "note_link_failure"]


# ────────────── чистые функции (тест=бой) ──────────────
def is_degraded(link_err: str) -> bool:
    """ЧИСТАЯ: ответ панели означает «потеряла клиента», хотя он существует.
    Боевое: `Obtain (record not found)` на clients/links, `record not found` на detach.
    Сетевые сбои/таймауты/401 сюда НЕ относятся — это недоступность, другой симптом
    (её видно в журнале ошибок и по выпадению ноды из выдачи)."""
    t = (link_err or "").lower()
    return "record not found" in t


def format_alert(*, server_name: str, is_origin: bool, err: str, clients: int,
                 window_min: int) -> str:
    """ЧИСТАЯ: текст алерта владельцу (HTML; всё внешнее экранируем)."""
    e = html.escape
    role = "origin" if is_origin else "exit"
    return (
        f"🚨 <b>Панель ноды «{e(server_name or '?')}» ({role}) теряет клиентов</b>\n"
        f"Ответ панели: <code>{e((err or '').strip()[:160])}</code>\n"
        f"Затронуто подписок за {int(window_min)} мин: <b>{int(clients)}</b>\n"
        "Клиенты молча получают подписку БЕЗ подключений этой ноды "
        "(у обхода — без АВТО/СВОБОДЫ).\n"
        "Починка: на ноде <code>systemctl restart x-ui</code>, затем проверить карточку ноды."
    )


# ────────────── боевой путь ──────────────
def _enabled() -> bool:
    return bool(getattr(config, "PANEL_DEGRADED_ALERT_ENABLED", True))


def _window_sec() -> int:
    try:
        return max(60, int(config.PANEL_DEGRADED_WINDOW_MIN or 5) * 60)
    except (TypeError, ValueError):
        return 300


def _min_clients() -> int:
    try:
        return max(1, int(config.PANEL_DEGRADED_MIN_CLIENTS or 3))
    except (TypeError, ValueError):
        return 3


def _throttle_sec() -> int:
    try:
        return max(60, int(config.PANEL_DEGRADED_THROTTLE_MIN or 15) * 60)
    except (TypeError, ValueError):
        return 15 * 60


async def note_link_failure(server: dict, email: str, link_err: str) -> bool:
    """Учесть ответ панели «record not found» и при переполнении порога — уведомить.
    Зовётся с горячего пути /sub, поэтому: ничего не бросает, ждёт только Redis.
    True — алерт отправлен."""
    if not _enabled() or not is_degraded(link_err):
        return False
    sid = str((server or {}).get("id") or (server or {}).get("name") or "?")
    try:
        r = await redis_store.get_redis()
        key = _K_CLIENTS.format(sid=sid)
        await r.sadd(key, email or "?")
        await r.expire(key, _window_sec())
        hit = int(await r.scard(key) or 0)
        if hit < _min_clients():
            return False
        # порог взят → алерт, но не чаще троттла на этот сервер
        if not await r.set(_K_SENT.format(sid=sid), "1", nx=True, ex=_throttle_sec()):
            return False
    except Exception as e:                              # noqa: BLE001 — /sub важнее алерта
        log.warning("node_alerts: Redis недоступен (%r)", e)
        return False
    text = format_alert(
        server_name=(server or {}).get("name") or "",
        is_origin=bool((server or {}).get("is_origin")),
        err=link_err, clients=hit, window_min=_window_sec() // 60,
    )
    try:
        from stores import notifications
        topic = int(getattr(config, "ALERTS_TOPIC_NODES", 0)
                    or getattr(config, "ALERTS_TOPIC_CRIT", 0) or 0)
        return await notifications.notify_admin_alert(text, thread_id=topic)
    except Exception as e:                              # noqa: BLE001
        log.warning("node_alerts: не смог отправить алерт (%r)", e)
        return False
