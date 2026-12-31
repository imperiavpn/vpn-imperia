"""Рассылка всем пользователям через Telegram Bot API.

• Шлёт сообщение активным (is_deleted=FALSE, is_inactive=FALSE) юзерам, У КОТОРЫХ
  ЕСТЬ `tg_id` (кому вообще можно писать в ТГ; email/google-only — пропускаются).
• ⚠️ chat_id = `users.tg_id`, НЕ `users.user_id`. `user_id` — ВНУТРЕННИЙ ключ
  (компактнут 1..N, см. compact_user_ids), а не Telegram-id. Слали `user_id` →
  Telegram отвечал «chat not found» КАЖДОМУ → все 0/N (боевой баг окт-2026).
  Шлём в `tg_id`, как `notifications._send_telegram`.
• Идёт в фоне (asyncio task), прогресс виден в админ-панели.
• Троттлинг ~20 сообщений/с (лимит Telegram ~30/с), обработка 429.
• Telegram-доступ — через ОБЩИЙ external-клиент (`http_client.get_external_client`),
  тот же, что у уведомлений (`notifications._send_telegram`): api.telegram.org
  (заблокирован в РФ) ходит через PROXY_URL по host-mount. Раньше рассылка
  строила СВОЙ httpx-клиент — при любом расхождении настройки прокси она молча
  не доходила до Telegram, хотя бот/уведомления работали. Теперь путь ЕДИНЫЙ.
• Классификация отказов — ЕДИНАЯ с уведомлениями (`notifications.classify_tg_send_error`):
  'blocked' (заблокировал/удалился) → is_inactive; 'network' (флейк прокси) и
  'unreachable' ('chat not found' — не запускал бота / web-привязка без /start) →
  юзера НЕ наказываем (одна «chat not found» ≠ пропускать навсегда); 'other' →
  broadcast_failures, после 3-х → inactive.
"""

from datetime import datetime, UTC
import asyncio
import logging
import time

import httpx

from core import config

from core import db

from core import http_client

from stores import users_store


log = logging.getLogger(__name__)

API = "https://api.telegram.org"
THROTTLE_DELAY = 0.05  # ~20 сообщений/с
FAILURE_THRESHOLD = 3   # после стольких подряд неудач — пометить неактивным

_state = {
    "running": False, "total": 0, "sent": 0, "failed": 0, "skipped": 0,
    "marked_inactive": 0, "started_at": None, "finished_at": None, "last_error": None,
}


def get_progress() -> dict:
    result = dict(_state)
    for key in ("started_at", "finished_at"):
        if result[key] is not None:
            result[key] = datetime.fromtimestamp(result[key], tz=UTC).isoformat()
    return result


async def _fetch_recipients() -> list[tuple[int, int]]:
    """(user_id, tg_id) активных юзеров С tg_id. Шлём в tg_id (реальный Telegram-id),
    user_id нужен только чтобы пометить is_inactive при 'blocked'. Юзеры без tg_id
    (email/google-only) в ТГ-рассылку не идут — в бот слать нечего."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id, tg_id FROM users "
            "WHERE is_deleted = FALSE AND is_inactive = FALSE AND tg_id IS NOT NULL"
        )
    return [(r["user_id"], r["tg_id"]) for r in rows]


def _build_markup(buttons: list[dict] | None) -> dict | None:
    if not buttons:
        return None
    kb = [
        [{"text": b.get("text", "Открыть"), "url": b["value"]}]
        for b in buttons
        if b.get("type") == "url" and b.get("value")
    ]
    return {"inline_keyboard": kb} if kb else None


async def _mark_sent(payload,body):
    from stores import bot_phrases
    await bot_phrases.track_delivery(payload["chat_id"],(body.get("result") or {}).get("message_id"))


async def _send_one(client: httpx.AsyncClient, token: str, payload: dict) -> tuple[bool, str]:
    """Одна попытка с обработкой 429. Возвращает (ok, error_description)."""
    try:
        r = await client.post(f"{API}/bot{token}/sendMessage", json=payload)
        body = {}
        try:
            body = r.json()
        except Exception:
            pass
        if r.status_code == 200 and body.get("ok"):
            await _mark_sent(payload,body)
            return True, ""
        if r.status_code == 429:
            retry = body.get("parameters", {}).get("retry_after", 1)
            await asyncio.sleep(retry + 1)
            r2 = await client.post(f"{API}/bot{token}/sendMessage", json=payload)
            try:
                body2 = r2.json()
            except Exception:
                body2 = {}
            if r2.status_code == 200 and body2.get("ok"):
                await _mark_sent(payload,body2)
                return True, ""
            return False, body2.get("description", f"HTTP {r2.status_code}")
        return False, body.get("description", f"HTTP {r.status_code}")
    except Exception as e:
        _state["last_error"] = type(e).__name__
        return False, f"{type(e).__name__}: Telegram unavailable"


async def _handle_failure(uid: int, err_desc: str) -> None:
    """Помечает юзера по единой классификации (`notifications.classify_tg_send_error`):
    'blocked' → is_inactive; 'other' → счётчик неудач (после N → inactive); а
    'network' (флейк прокси) и 'unreachable' ('chat not found' — не запускал бота /
    web-привязка без /start) — юзера НЕ наказываем и коннект из пула НЕ берём.
    Раньше 'chat not found' считалось фатальным → mark_inactive выкашивал живых
    (рассылка слала неверный chat_id), а проверка сети стояла ПОСЛЕ pool.acquire()
    → при падении прокси рассылка на 50k делала 50k acquire/release впустую."""
    from stores.notifications import classify_tg_send_error  # избегаем циклов

    kind = classify_tg_send_error(err_desc)
    if kind in ("network", "unreachable"):
        log.debug("broadcast tg %s uid=%s (skip): %s", kind, uid, err_desc)
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        if kind == "blocked":
            await users_store.mark_inactive(conn, uid)
            _state["marked_inactive"] += 1
        else:
            became_inactive = await users_store.bump_broadcast_failure(
                conn, uid, threshold=FAILURE_THRESHOLD,
            )
            if became_inactive:
                _state["marked_inactive"] += 1


async def _run(text: str, buttons: list[dict] | None = None) -> None:
    token = config.BOT_TOKEN
    markup = _build_markup(buttons)

    try:
        recipients = await _fetch_recipients()
    except Exception as e:
        _state.update(running=False, last_error=f"Не удалось получить список: {e}")
        log.exception("Не смог получить список пользователей")
        return

    _state.update(running=True, total=len(recipients), sent=0, failed=0,
                  skipped=0, marked_inactive=0,
                  started_at=time.time(), finished_at=None, last_error=None)

    try:
        # Общий external-клиент (singleton, НЕ закрываем async with — его держат
        # и уведомления). api.telegram.org проксируется через PROXY_URL host-mount'ом.
        client = await http_client.get_external_client("bot")
        for user_id, tg_id in recipients:
            payload = {
                "chat_id": int(tg_id), "text": text,      # ⚠️ tg_id, НЕ user_id
                "parse_mode": "HTML", "disable_web_page_preview": True,
            }
            if markup:
                payload["reply_markup"] = markup
            ok, err = await _send_one(client, token, payload)
            if ok:
                _state["sent"] += 1
            else:
                _state["failed"] += 1
                _state["last_error"] = err[:200]
                try:
                    await _handle_failure(user_id, err)
                except Exception as e:
                    log.warning("Не смог пометить uid=%s: %s", user_id, e)
            await asyncio.sleep(THROTTLE_DELAY)
    finally:
        _state["running"] = False
        _state["finished_at"] = time.time()
        log.info("Рассылка завершена: sent=%s failed=%s marked_inactive=%s",
                 _state["sent"], _state["failed"], _state["marked_inactive"])


# Ссылка на фоновую задачу рассылки. КРИТИЧНО держать её в module-scope:
# event loop держит на задачу лишь слабую ссылку, поэтому pending-задача без
# внешнего владельца может быть уничтожена сборщиком мусора
# («Task was destroyed but it is pending!»).
_task: asyncio.Task | None = None


def _on_task_done(task: asyncio.Task) -> None:
    """Снимает `running` при ЛЮБОМ исходе задачи — включая падение и отмену.

    Без этого крах `_run` (или уничтожение задачи GC) оставлял running=True
    НАВСЕГДА, и `start()` вечно отвечал «Рассылка уже идёт»: функция рассылки
    выключена до рестарта процесса, без единой ошибки в UI.
    """
    global _task
    _task = None
    _state["running"] = False
    _state["finished_at"] = time.time()
    if task.cancelled():
        _state["last_error"] = "рассылка отменена"
        return
    exc = task.exception()
    if exc is not None:
        _state["last_error"] = f"{type(exc).__name__}: {exc}"[:200]
        log.error("Рассылка упала: %r", exc)


def start(text: str, buttons: list[dict] | None = None) -> tuple[bool, str]:
    """Запустить рассылку в фоне.

    Два исправления против прежней версии:
      1. Ссылка на task ХРАНИТСЯ в `_task` (+ done-callback). Раньше её держала
         только локальная переменная, исчезавшая при возврате из start(), —
         см. комментарий у `_task`. Рассылка на 50k юзеров идёт ~42 минуты
         (THROTTLE_DELAY=0.05), так что окно для GC огромное, а обрыв молчаливый.
      2. Флаг `running` ставится СИНХРОННО здесь, а не внутри `_run` (т.е. уже
         после первого await). Раньше два быстрых клика «Запустить» успевали
         оба пройти проверку → ДВЕ параллельные рассылки: каждый юзер получал
         сообщение дважды, суммарный rate 40 msg/s превышал лимит Telegram
         (~30/s) → шквал 429, и часть живых юзеров помечалась is_inactive.
    """
    global _task
    if _state["running"] or (_task is not None and not _task.done()):
        return False, "Рассылка уже идёт"
    if not (text or "").strip():
        return False, "Пустой текст"
    # Синхронный «замок» до первого await — гонки двойного запуска больше нет.
    _state.update(running=True, total=0, sent=0, failed=0, skipped=0,
                  marked_inactive=0, started_at=time.time(),
                  finished_at=None, last_error=None)
    _task = asyncio.create_task(_run(text, buttons))
    _task.add_done_callback(_on_task_done)
    return True, "Рассылка запущена"
