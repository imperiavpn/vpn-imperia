"""П.2: единый helper для отправки уведомлений пользователю.

Приоритет каналов: Telegram (если у юзера есть tg_id) → email (fallback).
Если ни один канал не настроен — silent skip.

Дедупликация через таблицу notification_log:
  UNIQUE(user_id, kind, ref_key) — одно и то же уведомление не отправится
  дважды (например за один день, или для одного payment_id).

Используется:
  - notify_balance.py (cron) — пороги 7/3/1/0 дней
  - payments.apply_payment_status (webhook) — чек о пополнении
"""

from core.time_utils import utc_now
import asyncio
import html
import logging
from datetime import date, datetime, timedelta


from core import config

from core import db

from core import http_client

from core import mail

from core import utils

from stores import activation
from stores import hwid_connections
from stores import notifications_store

from stores import topup_idle

from stores import users_store


log = logging.getLogger("notifications")

_TG_API = "https://api.telegram.org"

# Телеграм-ошибки, означающие, что аккаунт для бота ПОТЕРЯН окончательно (юзер
# сам заблокировал/удалился) → помечаем is_inactive, слать бесполезно.
_TG_BLOCKED_ERRORS = (
    "blocked",                # bot was blocked by the user
    "user is deactivated",
    "user is deleted",
    "bot was kicked",
)
# «chat not found» — НЕ фатально и НЕ повод метить is_inactive: юзер мог не
# запускать бота (web/email-привязка без /start) или удалить ТГ-аккаунт. Раньше
# это было «фатально» → рассылка с НЕВЕРНЫМ chat_id (слали user_id вместо tg_id)
# получала «chat not found» на всех и массово выкашивала ЖИВЫХ юзеров в
# is_inactive (боевой баг окт-2026). Теперь — просто неудача доставки.
_TG_UNREACHABLE_ERRORS = (
    "chat not found",
)

# Сетевые/прокси ошибки — НЕ вина юзера, а наша инфраструктура.
# Не бампаем broadcast_failures на них, иначе флейк прокси помечает
# нормальных юзеров как is_inactive и они перестают получать уведомления
# навсегда (пока админ не сбросит вручную).
# Ловим по имени класса исключения httpx — `_send_telegram` возвращает
# err в формате "ClassName: message".
_NETWORK_ERRORS = (
    "ConnectTimeout",
    "ConnectError",
    "ReadTimeout",
    "WriteTimeout",
    "PoolTimeout",
    "TimeoutException",
    "TransportError",
    "NetworkError",
    "ProxyError",
    "RemoteProtocolError",
    "ReadError",
    "WriteError",
)


def classify_tg_send_error(description: str) -> str:
    """Классификация ошибки Telegram sendMessage — ЕДИНАЯ модель health-доставки
    для рассылки и уведомлений. Возвращает:
      'network'     — сетевой флейк нашего прокси/httpx → НЕ наказываем юзера;
      'unreachable' — 'chat not found' (не запускал бота / web-привязка без /start /
                      удалил ТГ) → слать в бот нечего, но is_inactive НЕ ставим;
      'blocked'     — заблокировал бота / деактивирован / удалён → is_inactive;
      'other'       — прочее (временная 400/500) → счётчик неудач (после N → inactive).
    Чистая, тест=бой."""
    if _is_network_error(description):
        return "network"
    desc = (description or "").lower()
    if any(sig in desc for sig in _TG_UNREACHABLE_ERRORS):
        return "unreachable"
    if any(sig in desc for sig in _TG_BLOCKED_ERRORS):
        return "blocked"
    return "other"


def _is_network_error(description: str) -> bool:
    """Ошибка похоже сетевая (наш прокси/httpx), а не отказ TG API."""
    if not description:
        return False
    # `_send_telegram` формирует `"ClassName: message"` — сравниваем по
    # префиксу класса, чтобы не поймать чужие ошибки где эти слова
    # случайно упоминаются.
    head = description.split(":", 1)[0].strip()
    return head in _NETWORK_ERRORS


async def _mark_tg_failure(conn, user_id: int, err: str) -> None:
    """Фатальная ошибка TG → mark_inactive сразу; сетевая (наш прокси) →
    silent skip (не вина юзера); иначе bump до threshold=3.
    Источник: broadcast._handle_failure — единая модель health TG-доставки."""
    try:
        kind = classify_tg_send_error(err)
        if kind in ("network", "unreachable"):
            # Прокси флейкнул ИЛИ 'chat not found' (не запускал бота) — юзера НЕ
            # наказываем: сетевое пройдёт на след. попытке, а chat-not-found может
            # быть валидным email/web-клиентом (слать в бот нечего, но жив).
            log.debug("tg %s uid=%s (skip): %s", kind, user_id, err)
            return
        if kind == "blocked":
            await users_store.mark_inactive(conn, int(user_id))
        else:
            await users_store.bump_broadcast_failure(
                conn, int(user_id), threshold=3,
            )
    except Exception as e:
        log.warning("mark_tg_failure uid=%s: %s", user_id, e)


async def already_sent(conn, user_id: int, kind: str, ref_key: str = "") -> bool:
    """Проверка: было ли уже отправлено уведомление с такими (user_id, kind, ref_key)."""
    row = await conn.fetchval(
        """SELECT 1 FROM notification_log
           WHERE user_id = $1 AND kind = $2 AND ref_key = $3 AND ok = TRUE
           LIMIT 1""",
        int(user_id), kind, ref_key,
    )
    return bool(row)


async def last_push_at(conn, user_id: int):
    """Время ПОСЛЕДНЕГО успешного TG-пуша юзеру (любой kind) — сигнал «в бот пришло
    другое сообщение» для анти-спама нуджей поддержки (наш нудж уехал вверх →
    напоминаем заново). None — пушей не было. Дешёвый MAX по индексу user_id."""
    return await conn.fetchval(
        "SELECT MAX(sent_at) FROM notification_log "
        "WHERE user_id = $1 AND ok = TRUE AND channel = 'tg'",
        int(user_id))


async def _log_result(conn, user_id: int, kind: str, ref_key: str,
                       channel: str, ok: bool, error: str = "") -> None:
    """Запись в notification_log. ON CONFLICT — обновляет последний результат."""
    try:
        await conn.execute(
            """INSERT INTO notification_log (user_id, kind, ref_key, channel, ok, error)
               VALUES ($1, $2, $3, $4, $5, $6)
               ON CONFLICT (user_id, kind, ref_key) DO UPDATE
                  SET sent_at = NOW(), channel = EXCLUDED.channel,
                      ok = EXCLUDED.ok, error = EXCLUDED.error""",
            int(user_id), kind, ref_key, channel, ok, (error or None),
        )
    except Exception as e:
        log.warning("notification_log write failed (%s/%s/%s): %s",
                    user_id, kind, ref_key, e)


async def notify_admin_alert(text: str, *, thread_id: int = 0) -> bool:
    """Админ-алерт в Telegram-форум (тот же, что Grafana/Alertmanager:
    config.ALERTS_CHAT_ID + BOT_TOKEN). thread_id (message_thread_id) кладёт
    сообщение в конкретный топик форума; 0 → General. Fail-soft, best-effort.
    Не путать с notify_user (юзерам) — это служебный канал владельцу."""
    chat_id = int(config.ALERTS_CHAT_ID or 0)
    if not chat_id:
        return False
    ok, err = await _send_telegram(chat_id, text,
                                   message_thread_id=int(thread_id or 0))
    if not ok:
        log.warning("notify_admin_alert fail: %s", err)
    return ok


async def _send_telegram(tg_id: int, html_text: str,
                         reply_markup: dict | None = None,
                         message_thread_id: int = 0) -> tuple[bool, str]:
    """Отправка в TG через Bot API. Возвращает (ok, error_description).
    Помечание inactive делает caller через _mark_tg_failure — это разделение
    позволяет тестировать отправку без побочек на БД.

    message_thread_id (>0) — топик форум-супергруппы (форум-алерты)."""
    token = (config.BOT_TOKEN or "").strip()
    if not token:
        return False, "BOT_TOKEN not configured"
    payload = {
        "chat_id": int(tg_id),
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if message_thread_id:
        payload["message_thread_id"] = int(message_thread_id)
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        client = await http_client.get_external_client("alerts" if message_thread_id else "bot")
        r = await client.post(f"{_TG_API}/bot{token}/sendMessage",
                              json=payload, timeout=10.0)
        body = {}
        try:
            body = r.json()
        except Exception:
            pass
        if r.status_code == 200 and body.get("ok"):
            if not message_thread_id:
                from stores import bot_phrases
                await bot_phrases.track_delivery(tg_id,(body.get("result") or {}).get("message_id"))
            return True, ""
        return False, body.get("description") or f"HTTP {r.status_code}"
    except Exception as e:
        return False, f"{type(e).__name__}: Telegram unavailable"


async def _send_telegram_with_retry(
    tg_id: int, html_text: str,
    reply_markup: dict | None = None,
    message_thread_id: int = 0,
    *,
    attempts: int | None = None,
    backoff_ms: int | None = None,
    _sender=None,
    _sleep=None,
) -> tuple[bool, str]:
    """`_send_telegram` с ретраем на ТРАНЗИЕНТНЫХ (сетевых) ошибках.

    Зачем: egress-прокси иногда моргает (ConnectTimeout/ReadTimeout) на батче
    запросов и через секунду восстанавливается. Один POST без ретрая ронял
    уведомление у TG-only юзеров (email-fallback пуст → «no available
    channel»). Ретраим ТОЛЬКО сетевые ошибки (`_is_network_error`); фатальные
    (blocked/chat not found/deactivated) и прочие отказы TG API возвращаем
    сразу — долбить бессмысленно. Backoff линейный: backoff·(i+1).

    `_sender`/`_sleep` — инъекция для тестов (без сети и без реального сна);
    в проде дефолты `_send_telegram` / `asyncio.sleep`."""
    sender = _sender or _send_telegram
    sleep = _sleep or asyncio.sleep
    n = attempts if attempts is not None else config.NOTIFY_TG_RETRY_ATTEMPTS
    n = max(1, int(n))
    base = (backoff_ms if backoff_ms is not None
            else config.NOTIFY_TG_RETRY_BACKOFF_MS) / 1000.0
    ok, err = False, ""
    for i in range(n):
        ok, err = await sender(int(tg_id), html_text,
                               reply_markup=reply_markup,
                               message_thread_id=message_thread_id)
        # A POST may already be accepted. Only connection establishment is safe to repeat.
        if ok or not _is_network_error(err) or not err.startswith(("ConnectTimeout:", "ConnectError:")):
            return ok, err
        if i < n - 1:
            log.info("TG send transient fail (attempt %d/%d), retry: %s",
                     i + 1, n, err)
            await sleep(base * (i + 1))
    return ok, err


async def _send_email(to_email: str, subject: str, body: str) -> tuple[bool, str]:
    """Отправка email через mail.py backends (Resend/Unisender/SMTP)."""
    if not mail.is_configured():
        return False, "mail backend not configured"
    try:
        backend = mail.active_backend()
        if backend == "resend":
            await mail._send_via_resend(to_email, subject, body)
        elif backend == "unisender":
            await mail._send_via_unisender(to_email, subject, body)
        else:
            msg = mail._build_message(to_email, subject, body)
            await mail._send(msg)
        return True, ""
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def promo_email_allowed(category: str, flag: bool) -> bool:
    """ЧИСТАЯ (тест=бой): можно ли слать ПИСЬМО уведомления этой категории.

    Правило владельца (дек-2026): на почту уходит только важное — чек о
    пополнении и коды входа (`transactional`). Всё остальное (нуджи,
    напоминания, реф-события, предупреждения — `promo`) живёт в Telegram и
    письмом уходит ТОЛЬКО когда владелец сам включил `ENABLE_PROMO_EMAILS`.
    Неизвестная категория считается promo (безопасная сторона: молчим).
    """
    return str(category or "") == "transactional" or bool(flag)


def delivery_plan(*, has_tg: bool, tg_blocked: bool, has_email: bool,
                  category: str, promo_emails: bool,
                  has_tg_text: bool, has_email_body: bool) -> set[str]:
    """ЧИСТАЯ (тест=бой): по каким каналам уходит уведомление.

    Правило владельца (дек-2026), одинаковое при любом наборе контактов:

      • **колокольчик в ЛК — ВСЕГДА** (самостоятельный канал: юзер увидит
        уведомление в кабинете, даже если бота заблокировал);
      • **Telegram — если привязан** и бот не заблокирован;
      • **почта — только ВАЖНОЕ** (`transactional`: пополнение, возврат, коды).
        Всё остальное (`promo`) уходит письмом, ТОЛЬКО когда владелец включил
        рассылку `ENABLE_PROMO_EMAILS` — тогда уведомление дублируется в ЛК,
        в TG и на почту.

    ⚠️ Почта — НЕ «фолбэк, если TG не дошёл»: важное уходит письмом и при
    живом Telegram (чек о пополнении нужен в почте), а промо не уходит письмом
    даже без Telegram — пока рассылка выключена.
    """
    out = {"inapp"}
    if has_tg and not tg_blocked and has_tg_text:
        out.add("tg")
    if has_email and has_email_body and promo_email_allowed(category, promo_emails):
        out.add("email")
    return out


_TAG_RE = __import__("re").compile(r"<[^>]+>")


def inapp_content(tg_text: str, email_subject: str = "",
                  email_body: str = "", title_limit: int = 120
                  ) -> tuple[str, str]:
    """ЧИСТАЯ (тест=бой): заголовок и текст карточки для колокольчика ЛК.

    Берём готовые email-поля, если они есть; иначе собираем из TG-текста:
    первая непустая строка → заголовок, остальное → тело. HTML-разметка TG
    (`<b>`, `<a href>`) в ЛК не нужна — вырезаем, сущности разворачиваем.
    Пусто на входе → ("", "") (карточку не создаём).
    """
    def _plain(v: str) -> str:
        return html.unescape(_TAG_RE.sub("", str(v or ""))).strip()

    subj, body = _plain(email_subject), _plain(email_body)
    if not subj or not body:
        lines = [ln.strip() for ln in _plain(tg_text).split("\n")]
        lines = [ln for ln in lines if ln]
        if lines:
            subj = subj or lines[0]
            body = body or "\n".join(lines[1:]).strip() or lines[0]
    if not subj:
        return "", ""
    return subj[:title_limit], body


async def notify_user(
    user_id: int,
    kind: str,
    *,
    ref_key: str = "",
    tg_text: str = "",
    email_subject: str = "",
    email_body: str = "",
    force: bool = False,
    category: str = "transactional",
    tg_reply_markup: dict | None = None,
    greet: bool = False,
    inapp: bool = True,
) -> dict:
    """Единая точка входа для отправки уведомления юзеру.

    greet=True — перед TG-уведомлением один раз в сутки шлём отдельным
    сообщением универсальное приветствие (`_maybe_send_daily_greeting`).
    Используют «уведомления существующим» (nudge/warn/unused), чтобы юзер
    видел приветствие один раз за день, а не приклеенным к каждому пушу.

    category:
      "transactional" — чеки, подтверждения; email шлётся всегда.
      "promo" — балансовые предупреждения; email подавляется флагом
                config.ENABLE_PROMO_EMAILS=false (TG идёт всегда).

    Логика (каналы НЕЗАВИСИМЫ, дек-2026 — правило владельца):
      1. Если already_sent (user_id, kind, ref_key) и not force — пропускаем.
      2. Берём строку users: tg_id + email + is_inactive.
      3. Колокольчик ЛК — ВСЕГДА (самостоятельный канал: виден, даже если бота
         заблокировали). `inapp=False` — только когда карточку уже завёл
         вызывающий (`notify_personal`), иначе она задвоится.
      4. Telegram — если привязан tg_id и бот не заблокирован.
      5. Почта — по КАТЕГОРИИ, а НЕ «если TG не дошёл»: transactional уходит
         письмом ВСЕГДА (чек нужен в почте и при живом Telegram), promo — только
         когда владелец включил рассылку (ENABLE_PROMO_EMAILS, деф. False).
      6. Записываем в notification_log (ok/error/channel = «lk+tg+email»).

    Возвращает {"status": "ok"|"skipped"|"failed", "channel": str|None, "error": str}
    """
    from stores.project_settings import expand
    tg_text,email_subject,email_body=map(expand,(tg_text,email_subject,email_body))
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        if not force and await already_sent(conn, user_id, kind, ref_key):
            return {"status": "skipped", "channel": None, "error": ""}

        user = await conn.fetchrow(
            """SELECT tg_id, email, is_inactive
               FROM users WHERE user_id = $1 AND is_deleted = FALSE""",
            int(user_id),
        )
        if not user:
            return {"status": "failed", "channel": None, "error": "user not found"}

        tg_id = user["tg_id"]
        email = user["email"]
        is_inactive = bool(user["is_inactive"])
        plan = delivery_plan(
            has_tg=bool(tg_id), tg_blocked=is_inactive, has_email=bool(email),
            category=category, promo_emails=config.ENABLE_PROMO_EMAILS,
            has_tg_text=bool(tg_text),
            has_email_body=bool(email_subject and email_body),
        )
        sent: list[str] = []
        errors: list[str] = []

        # 1) Колокольчик ЛК — самостоятельный канал, пишется ВСЕГДА (юзер
        # увидит уведомление в кабинете, даже если бота заблокировал).
        # `inapp=False` приходит из notify_personal — он завёл карточку сам.
        if inapp and "inapp" in plan:
            title, body = inapp_content(tg_text, email_subject, email_body)
            if title:
                try:
                    await notifications_store.create_personal(
                        conn, int(user_id), title=title, body=body,
                        # dedup_key сверяется с КОЛОНКОЙ title (см.
                        # notifications_store.create_personal) — поэтому
                        # передаём сам заголовок; от повторов того же события
                        # и так держит already_sent по (kind, ref_key).
                        dedup_key=title,
                        expires_at=utc_now() + timedelta(
                            days=config.NOTIFY_INAPP_TTL_DAYS),
                    )
                    sent.append("lk")
                except Exception as e:      # колокольчик не роняет остальное
                    log.warning("notify_user inapp fail uid=%s kind=%s: %s",
                                user_id, kind, e)

        # 2) Telegram — если привязан и бот не заблокирован.
        if "tg" in plan:
            if greet:
                await _maybe_send_daily_greeting(conn, user_id, int(tg_id))
            ok, err = await _send_telegram_with_retry(
                int(tg_id), tg_text, reply_markup=tg_reply_markup,
            )
            if ok:
                sent.append("tg")
            else:
                errors.append(f"tg: {err}")
                log.info("notify_user TG fail uid=%s kind=%s: %s",
                         user_id, kind, err)
                await _mark_tg_failure(conn, user_id, err)

        # 3) Почта — ТОЛЬКО важное (`transactional`), либо всё при включённой
        # рассылке `ENABLE_PROMO_EMAILS`. Письмо идёт НЕЗАВИСИМО от Telegram:
        # чек о пополнении нужен в почте и при живом боте.
        if "email" in plan:
            ok, err = await _send_email(email, email_subject, email_body)
            if ok:
                sent.append("email")
            else:
                errors.append(f"email: {err}")

        if sent:
            channel = "+".join(sent)
            await _log_result(conn, user_id, kind, ref_key, channel, True,
                              "; ".join(errors))
            return {"status": "ok", "channel": channel,
                    "error": "; ".join(errors)}

        # Ни один канал не сработал. Если каналов и не было (юзер без TG/почты,
        # а колокольчик нечем заполнить) — это не сбой системы, а «нечего
        # отправлять»: cron-статистика не должна считать это FAIL.
        msg = "; ".join(errors) or "no available channel"
        await _log_result(conn, user_id, kind, ref_key, "none", False, msg)
        return {"status": "failed" if errors else "skipped",
                "channel": None, "error": msg}


async def notify_personal(
    user_id: int,
    *,
    kind: str,
    ref_key: str = "",
    title: str,
    body: str = "",
    tg_text: str = "",
    email_subject: str = "",
    email_body: str = "",
    category: str = "promo",
    tg_reply_markup: dict | None = None,
    inapp: bool = True,
    inapp_dedup_key: str | None = None,
    inapp_expires_at=None,
) -> dict:
    """Единый персональный нотиф: колокольчик в ЛК + TG/email (с ретраем).

    Зачем один вход: раньше колокольчик (`notifications_store`) и push
    (`notify_user`) дёргались раздельно у каждого продюсера — легко было
    завести колокольчик и забыть про TG/email (или наоборот). Здесь оба
    канала в одном месте.

    Каналы независимы: колокольчик пишется best-effort и НЕ зависит от того,
    дошёл ли TG (это самостоятельный канал — юзер увидит его в вебе, даже
    если бот заблокирован). TG/email идёт через `notify_user`, где уже
    встроен ретрай на транзиентных ошибках.

    Дедуп: push — `(user_id, kind, ref_key)` в notification_log (ok=TRUE);
    колокольчик — по `title` среди активных (или `inapp_dedup_key`). Если
    `tg_text` пуст — соберём короткий пуш из title+body (fallback)."""
    if inapp:
        # TTL по умолчанию: системные уведомления не должны висеть вечно и
        # копиться в таблице (иначе колокольчик показывает «остановлена» даже
        # после пополнения, а cleanup потом их выметает). Колонка
        if inapp_expires_at is None:
            inapp_expires_at = utc_now() + timedelta(
                days=config.NOTIFY_INAPP_TTL_DAYS)
        try:
            pool = await db.get_pool()
            async with pool.acquire() as conn:
                await notifications_store.create_personal(
                    conn, int(user_id), title=title, body=body,
                    dedup_key=inapp_dedup_key or title,
                    expires_at=inapp_expires_at,
                )
        except Exception as e:
            # Колокольчик — не критичный канал; push всё равно попробуем.
            log.warning("notify_personal inapp fail uid=%s kind=%s: %s",
                        user_id, kind, e)

    push_tg = tg_text or (
        f"<b>{html.escape(title)}</b>\n\n{html.escape(body)}" if body
        else f"<b>{html.escape(title)}</b>"
    )
    return await notify_user(
        int(user_id), kind, ref_key=ref_key,
        tg_text=push_tg,
        email_subject=email_subject,
        email_body=email_body,
        category=category,
        tg_reply_markup=tg_reply_markup,
        # Колокольчиком владеет САМ notify_personal (выше): он знает title и
        # свой dedup_key. Отключили его там — значит карточка не нужна вовсе.
        inapp=False,
    )


# ──────────── Готовые сценарии ────────────


def _fmt_money(v: float) -> str:
    return f"{float(v):.2f}".rstrip("0").rstrip(".") + "₽"


def _quick_topup_amount(need: float) -> int:
    """Сумма кнопки «Пополнить N₽» под КОНКРЕТНУЮ нехватку: округляем нужную
    доплату (need = цена приёмника − баланс) ВВЕРХ до рубля, но не меньше быстрой
    суммы config.NOTIFY_QUICK_TOPUP_AMOUNT (мин. 100₽ по умолчанию — платёжный
    партнёр не примет меньше минимума). Чистая, тест `test_notify_topup_kb`."""
    import math
    floor = int(config.NOTIFY_QUICK_TOPUP_AMOUNT)
    return max(floor, math.ceil(max(0.0, float(need or 0))))


async def _site_only_topup(user_id: int) -> bool:
    """Оплата только на сайте для ЭТОГО юзера: PAY_SITE_ONLY_ENABLED И он ещё НЕ
    платил (≥1 успешный платёж → оплата в боте). Дёшево (индекс idx_payments_user),
    путь нуджей — daily-batch. Fail-soft → глобальный флаг."""
    if not config.PAY_SITE_ONLY_ENABLED:
        return False
    try:
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            paid = bool(await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM payments "
                "WHERE user_id = $1 AND status = 'confirmed' AND provider IS DISTINCT FROM 'test')",
                int(user_id)))
        return not paid
    except Exception:
        return True


def _topup_inline_kb(amount: int | None = None, *,
                     site_only: bool | None = None) -> dict:
    """Inline-клавиатура «пополнить» для TG-уведомлений о низком балансе.
    `site_only`: None → глобальный PAY_SITE_ONLY_ENABLED (легаси/тесты); True →
    одна кнопка на сайт; False → пресеты в боте (платившим).

    Кнопки дёргают те же bot-callback'и, что и пресеты в меню баланса
    (bot.cb_balance_topup_set, F.data.startswith('bal:topupset:')) и главное
    меню (F.data.startswith('cmd:')), поэтому отдельный обработчик не нужен:
      • «💳 Пополнить на N₽» — callback 'bal:topupset:N' → сразу создаёт
        Platega-платёж на N₽ и присылает кнопку оплаты.
      • «✏️ Другая сумма»   — callback 'bal:topupset:custom' → просит ввести
        сумму (FSM TopupAmount.waiting_amount).
      • «🏠 Главное меню»    — callback 'cmd:main_menu' → возврат в меню (юзер
        просил кнопку выхода из пуша «Устройства приостановлены»).

    amount — конкретная сумма (напр. нехватка баланса под тариф, `_quick_topup_amount`);
    None → быстрая сумма config.NOTIFY_QUICK_TOPUP_AMOUNT (общие low-balance пуши).
    Возвращаем сырой dict в формате Telegram Bot API — `_send_telegram` шлёт его как
    есть, без aiogram-объектов (модуль notifications импортится и вне бота).

    PAY_SITE_ONLY_ENABLED: оплата внутри Telegram убрана (комплаенс ToS §6.2) — одна
    кнопка «Пополнить на сайте» (callback bal:topup → bot.cb_balance_topup строит
    magic-ссылку на ЛК в браузере), без пресетов/создания платежа внутри бота."""
    if site_only is None:
        site_only = config.PAY_SITE_ONLY_ENABLED
    if site_only:
        return {
            "inline_keyboard": [
                [{"text": "🖥 Пополнить на сайте", "callback_data": "bal:topup"}],
                [{"text": "🏠 Главное меню", "callback_data": "cmd:main_menu"}],
            ]
        }
    amt = int(amount) if amount else int(config.NOTIFY_QUICK_TOPUP_AMOUNT)
    return {
        "inline_keyboard": [
            [{"text": f"💳 Пополнить на {amt}₽",
              "callback_data": f"bal:topupset:{amt}"}],
            [{"text": "✏️ Другая сумма",
              "callback_data": "bal:topupset:custom"}],
            [{"text": "🏠 Главное меню", "callback_data": "cmd:main_menu"}],
        ]
    }


def _add_device_inline_kb() -> dict:
    """Inline-кнопка «Добавить устройство» для TG-nudge юзеру, у которого есть
    баланс, но нет устройств. Callback `dev:add` — тот же обработчик, что и
    кнопка «Добавить устройство» в боте (bot.cb_dev_add). Сырой dict Bot API."""
    return {
        "inline_keyboard": [
            [{"text": "➕ Добавить подписку", "callback_data": "dev:add"}],
        ]
    }


async def notify_balance_low(user_id: int, days_left: int, balance: float,
                              daily_cost: float, ref_date: str) -> dict:
    """Предупреждение о скором конце подписки. ref_date = 'YYYY-MM-DD' —
    одного юзера в один день не уведомляем дважды по одному порогу.

    kind определяется автоматически из days_left:
      7 → balance_7d, 3 → balance_3d, 1 → balance_1d, 0 → balance_stopped.
    """
    kinds = {7: "balance_7d", 3: "balance_3d",
             1: "balance_1d", 0: "balance_stopped"}
    kind = kinds.get(days_left)
    if not kind:
        return {"status": "skipped", "channel": None, "error": "no threshold"}

    if days_left == 0:
        tg_text = (
            f"❌ <b>Подписка остановлена</b>\n\n"
            f"На счету {_fmt_money(balance)} — этого недостаточно для "
            f"следующего списания ({_fmt_money(daily_cost)}/день).\n\n"
            "Пополните баланс кнопкой ниже, чтобы возобновить доступ."
        )
        email_subject = "{brand_name}: подписка остановлена"
    elif days_left == 1:
        tg_text = (
            f"🚨 <b>Подписка закончится завтра</b>\n\n"
            f"Остаток: {_fmt_money(balance)} (≈ {days_left} день).\n"
            "Пополните кнопкой ниже сегодня, чтобы не остаться без VPN."
        )
        email_subject = "{brand_name}: подписка закончится завтра"
    elif days_left == 3:
        tg_text = (
            f"⚠️ <b>До конца подписки осталось 3 дня</b>\n\n"
            f"Остаток: {_fmt_money(balance)}.\n"
            "Рекомендуем пополнить баланс заранее — кнопкой ниже."
        )
        email_subject = "{brand_name}: осталось 3 дня"
    else:  # 7
        tg_text = (
            f"📅 <b>До конца подписки 7 дней</b>\n\n"
            f"Остаток: {_fmt_money(balance)}. Когда удобно — "
            "пополните кнопкой ниже."
        )
        email_subject = "{brand_name}: осталось 7 дней"

    email_body = (
        f"{email_subject}.\n\n"
        f"Текущий баланс: {balance:.2f}₽\n"
        f"Стоимость дня: {daily_cost:.2f}₽\n"
        f"Дней до конца: {days_left}\n\n"
        f"Личный кабинет: {config.CABINET_BASE_URL}\n\n"
        f"— {{brand_name}}"
    )
    # Колокольчик в ЛК заводится тем же вызовом (notify_personal): заголовки
    # совпадают с прежним notify_balance_low_inapp — дедуп по title сохранён.
    inapp_titles = {7: "🕐 До конца подписки 7 дней",
                    3: "⚠️ До конца подписки 3 дня",
                    1: "🚨 Подписка закончится завтра",
                    0: "❌ Подписка остановлена"}
    return await notify_personal(
        user_id, kind=kind, ref_key=ref_date,
        title=inapp_titles[days_left],
        body=(f"Остаток: {balance:.2f}₽. "
              f"Пополните баланс через кнопку «Пополнить» выше."),
        tg_text=tg_text,
        tg_reply_markup=_topup_inline_kb(site_only=await _site_only_topup(user_id)),
        email_subject=email_subject,
        email_body=email_body,
        category="promo",
    )


async def notify_devices_paused(user_id: int, n_paused: int,
                                ref_key: str) -> dict:
    """Partial billing приостановил N устройств (баланса не хватило на все).

    Раньше биллинг об этом молчал — только транзакция «Устройство
    приостановлено» в Истории, ни колокольчика, ни TG/email. Теперь —
    единый personal-нотиф (колокольчик + TG/email с ретраем). Срабатывает
    только при ПЕРВИЧНОЙ паузе устройства (billing.newly_paused), т.е. на
    событие перехода, а не ежедневно. Дедуп push — ref_key (дата биллинга)."""
    n = int(n_paused)
    plural = utils.pluralize_ru(n, ("подписка", "подписки", "подписок"))
    title = "⏸️ Подписки приостановлены"
    body = (f"{n} {plural} на паузе — на балансе недостаточно средств "
            f"на все подписки. Пополните баланс, и они автоматически "
            f"возобновят работу.")
    tg_text = (
        f"⏸️ <b>Подписки приостановлены</b>\n\n"
        f"{n} {plural} на паузе — на балансе недостаточно средств, чтобы "
        f"оплатить все подписки сразу.\n\n"
        "Пополните баланс кнопкой ниже — приостановленные подписки "
        "возобновятся автоматически."
    )
    email_subject = "{brand_name}: часть подписок приостановлена"
    email_body = (
        f"{n} {plural} на паузе — на балансе недостаточно средств, "
        f"чтобы оплатить все подписки.\n\n"
        f"Пополните баланс, и приостановленные подписки возобновятся "
        f"автоматически:\n{config.CABINET_BASE_URL}\n\n— {{brand_name}}"
    )
    return await notify_personal(
        user_id, kind="devices_paused", ref_key=ref_key,
        title=title, body=body, tg_text=tg_text,
        tg_reply_markup=_topup_inline_kb(site_only=await _site_only_topup(user_id)),
        email_subject=email_subject, email_body=email_body,
        category="promo",
    )


# ──────────── REG-043 Реферальная система v2 ────────────

# Уведомления инвайтеру через category="promo" — TG-приоритет с
# email-fallback, подавляются ENABLE_PROMO_EMAILS=false. Дедуплицируются
# через notification_log: ref_registered/ref_activated/ref_cpa_* one-shot
# per referral; ref_revshare — per payment.


async def notify_ref_registered(inviter_id: int, referral_id: int) -> dict:
    """Сценарий 1: реферал успешно зарегистрировался."""
    tg_text = (
        "👤 <b>Пользователь принял ваше приглашение</b>\n\n"
        "Спасибо что делитесь {brand_name}!"
    )
    email_subject = "{brand_name}: новый пользователь по вашей ссылке"
    email_body = (
        f"Пользователь принял ваше приглашение и зарегистрировался.\n\n"
        f"Личный кабинет: {config.CABINET_BASE_URL}\n\n"
        f"— {{brand_name}}"
    )
    return await notify_user(
        inviter_id, "ref_registered", ref_key=str(int(referral_id)),
        tg_text=tg_text,
        email_subject=email_subject,
        email_body=email_body,
        category="promo",
    )


def _ref_subject_word(display_name: str) -> tuple[str, str]:
    """REG-047: возвращает (tg_html, email_plain) для слова «реферал» в
    заголовках/телах пушей. Если есть display_name (username/email/login) —
    показываем его. В TG-режиме HTML-escape'им, в email — plain text."""
    if display_name:
        return (
            f"Ваш реферал {html.escape(display_name)}",
            f"Ваш реферал {display_name}",
        )
    return ("Ваш реферал", "Ваш реферал")


async def notify_ref_activated(inviter_id: int, referral_id: int,
                                *, display_name: str = "") -> dict:
    """PROMO=False: реферал впервые добавил устройство или впервые пополнил
    (но ниже CPA-порога — иначе шлём ref_cpa_topup вместо этого)."""
    subj_html, subj_plain = _ref_subject_word(display_name)
    tg_text = (
        f"🎉 <b>{subj_html} начал пользоваться сервисом</b>\n\n"
        f"С каждого его пополнения вам будет начисляться "
        f"<b>{config.REFERRAL_REVSHARE_PERCENT:.0f}%</b> бонусом."
    )
    email_subject = f"{{brand_name}}: {subj_plain.lower()} начал пользоваться сервисом"
    email_body = (
        f"{subj_plain}, пришедший по вашей ссылке, начал пользоваться {{brand_name}}.\n\n"
        f"С каждого его пополнения вам начисляется "
        f"{config.REFERRAL_REVSHARE_PERCENT:.0f}% бонусом.\n\n"
        f"Личный кабинет: {config.CABINET_BASE_URL}\n\n"
        f"— {{brand_name}}"
    )
    return await notify_user(
        inviter_id, "ref_activated", ref_key=str(int(referral_id)),
        tg_text=tg_text,
        email_subject=email_subject,
        email_body=email_body,
        category="promo",
    )


async def notify_ref_cpa(inviter_id: int, referral_id: int,
                          kind: str, amount: float,
                          *, display_name: str = "") -> dict:
    """CPA-бонус выдан инвайтеру.
    kind='first_device' (PROMO=True) — реферал добавил первое устройство.
    kind='first_topup'  (PROMO=False) — реферал достиг порога пополнений.
    display_name (REG-047) — username/email/login реферала или '' для
    universal phrase «Ваш реферал …»."""
    subj_html, subj_plain = _ref_subject_word(display_name)
    if kind == "first_device":
        head = f"📱 <b>{subj_html} добавил подписку</b>"
        email_subject = "{brand_name}: бонус за реферала"
        body_lead = f"{subj_plain} добавил первую подписку."
        log_kind = "ref_cpa_device"
    elif kind == "first_topup":
        head = f"💰 <b>{subj_html} пополнил баланс</b>"
        email_subject = "{brand_name}: бонус за реферала"
        body_lead = f"{subj_plain} пополнил баланс на пороговую сумму."
        log_kind = "ref_cpa_topup"
    else:
        return {"status": "failed", "channel": None,
                "error": f"unknown CPA kind={kind!r}"}

    tg_text = (
        f"{head}\n\n"
        f"Вам начислен бонус <b>{amount:.0f}₽</b> в баланс."
    )
    email_body = (
        f"{body_lead}\n\n"
        f"Вам начислен бонус {amount:.0f}₽ в баланс.\n\n"
        f"Личный кабинет: {config.CABINET_BASE_URL}\n\n"
        f"— {{brand_name}}"
    )
    return await notify_user(
        inviter_id, log_kind, ref_key=str(int(referral_id)),
        tg_text=tg_text,
        email_subject=email_subject,
        email_body=email_body,
        category="promo",
    )


async def notify_ref_revshare(inviter_id: int, referral_id: int,
                                amount: float, percent: float,
                                payment_ref: str,
                                *, display_name: str = "") -> dict:
    """PROMO=False: RevShare с каждого пополнения реферала. ref_key =
    provider_payment_id → один пуш per-платёж."""
    subj_html, subj_plain = _ref_subject_word(display_name)
    tg_text = (
        f"💵 <b>{subj_html} пополнил баланс</b>\n\n"
        f"Вам начислено <b>{amount:.2f}₽</b> ({percent:.0f}% бонусом)."
    )
    email_subject = f"{{brand_name}}: бонус {amount:.2f}₽ от реферала"
    email_body = (
        f"{subj_plain} пополнил баланс — вам начислено {amount:.2f}₽ "
        f"({percent:.0f}% бонусом).\n\n"
        f"Личный кабинет: {config.CABINET_BASE_URL}\n\n"
        f"— {{brand_name}}"
    )
    return await notify_user(
        inviter_id, "ref_revshare", ref_key=str(payment_ref),
        tg_text=tg_text,
        email_subject=email_subject,
        email_body=email_body,
        category="promo",
    )


# ──────────── Nudge-уведомления (workers/notify_nudges.py) ────────────
#
# Долгосрочные follow-up для трёх кейсов, детектируемых раз в 2 недели:
#   • has_balance — юзер зареган, устройств 0, баланс ≥ MIN(price_per_day):
#     мягкий пуш «попробуй, у тебя уже есть на что»;
#   • no_balance  — юзер зареган, устройств 0, баланс < MIN(price_per_day):
#     пуш «позови друга (реф-бонус динамический) или пополни»;
#   • stopped     — устройства есть, subscription_stopped=TRUE: follow-up
#     после one-shot `balance_stopped`.
#
# Cadence — 14 дней: `ref_key` = `nudge-YYYY-fXX` где XX = порядковый номер
# 14-дневного слота от начала года. Дедупликация в notification_log
# автоматически подавляет повторы внутри слота. Тексты — через bot_content
# (ключи `nudge_has_balance_tg` / `nudge_no_balance_tg` / `nudge_stopped_tg`
# и три `..._email_subject`), чтобы админ мог их править из UI без деплоя.
# Fallback на константы ниже — если ключ ещё не заведён в БД/дефолтах.


_NUDGE_HAS_BALANCE_TG = (
    "👋 <b>Так и не попробовал {brand_name}?</b>\n\n"
    "На балансе <b>{balance}₽</b> — этого хватит на {days} дней работы "
    "самого дешёвого тарифа ({min_price}₽/день).\n\n"
    "Добавь первую подписку кнопкой ниже — займёт минуту."
)
_NUDGE_HAS_BALANCE_SUBJ = "{brand_name}: попробуй, у тебя уже есть баланс"

_NUDGE_NO_BALANCE_TG = (
    "🎁 <b>Хочешь попробовать {brand_name} бесплатно?</b>\n\n"
    "Позови друга по своей реферальной ссылке. За его первое пополнение "
    "тебе начислится бонус <b>{ref_bonus}₽</b>, плюс {ref_percent}% с "
    "каждого его пополнения — навсегда.\n\n"
    "Или пополни баланс кнопкой ниже."
)
_NUDGE_NO_BALANCE_SUBJ = "{brand_name}: получи бонус за друга или пополни баланс"

_NUDGE_STOPPED_TG = (
    "💤 <b>Подписка на паузе</b>\n\n"
    "Твои {n_devices} подписок ждут пополнения — стоимость "
    "<b>{daily_cost}₽/день</b>.\n\n"
    "Пополни баланс, и подключение восстановится автоматически — "
    "ключ переустанавливать не нужно."
)
_NUDGE_STOPPED_SUBJ = "{brand_name}: подписка на паузе"


async def _get_bot_message(key: str, fallback: str) -> str:
    """Читает шаблон уведомления из bot_content (админ правит из UI).
    Fallback — константа выше, если ключ ещё не заведён в БД/дефолтах."""
    try:
        from bot import bot_content
        text = await bot_content.get_message(key)
        from stores.project_settings import expand
        return expand(text or fallback)
    except Exception as e:
        log.debug("_get_bot_message(%s) fail: %s — fallback", key, e)
        from stores.project_settings import expand
        return expand(fallback)


# ── Приветствие для push-уведомлений юзерам, которые уже с нами ─────────
# Единый ключ (`greeting_existing` в bot_content), чтобы админ мог менять
# стиль приветствия из UI без правки кода. Fallback — константа ниже.
_GREETING_EXISTING_FALLBACK = (
    "Ассаламу 1алайкум — если это приветствие вам близко. "
    "И в любом случае — мир вашему дому и добра! 🛡️"
)


async def _greeting_existing() -> str:
    """Универсальное приветствие для «уведомлений существующим» (nudge, warn,
    unused и т.п.). Теперь шлётся ОТДЕЛЬНЫМ сообщением раз в сутки через
    `_maybe_send_daily_greeting`, а не приклеивается к каждому пушу.
    Один запрос в БД + кэш через bot_content — дёшево."""
    return await _get_bot_message(
        "greeting_existing", _GREETING_EXISTING_FALLBACK,
    )


async def _maybe_send_daily_greeting(conn, user_id: int, tg_id: int,
                                     *, _sender=None) -> None:
    """Универсальное приветствие ОТДЕЛЬНЫМ TG-сообщением ОДИН раз в сутки —
    перед первым уведомлением-напоминанием за день.

    Зачем: раньше `_greeting_existing()` приклеивался сверху к КАЖДОМУ
    уведомлению (nudge/warn/unused). Если за день их несколько — приветствие
    повторялось. Теперь шлём его один раз, отдельным сообщением, а сами
    уведомления — без приветствия.

    Дедуп: `notification_log` (kind='greeting_daily', ref_key=сегодняшняя дата
    сервера — та же схема, что ref_key в notify_balance). Разные воркеры за
    день (03:30 auto_delete, 11:15 nudges) делят один ключ → приветствие уходит
    один раз, кто первый.

    АТОМАРНЫЙ claim (важно): раньше был check-then-act — `already_sent()` →
    отправка → лог. При параллельной отправке (два устройства ОДНОГО юзера в
    `asyncio.gather` на РАЗНЫХ pooled-conn) оба видели `already_sent=FALSE` до
    первого лога → приветствие слалось ДВАЖДЫ. Теперь сначала атомарно
    застолбляем строку `INSERT … ON CONFLICT DO NOTHING RETURNING 1` (UNIQUE на
    (user_id, kind, ref_key) сериализует гонку); шлём только если claim выиграл.

    Best-effort: ошибка отправки НЕ роняет основной пуш и НЕ бампает health
    юзера (этим занимается сам пуш через `_mark_tg_failure`). На неуспехе
    УДАЛЯЕМ свой claim → следующее уведомление за день повторит попытку.
    `_sender` — инъекция для тестов (в проде `_send_telegram_with_retry`)."""
    ref_key = utc_now().date().isoformat()
    try:
        claimed = await conn.fetchval(
            """INSERT INTO notification_log
                   (user_id, kind, ref_key, channel, ok, error)
               VALUES ($1, 'greeting_daily', $2, 'tg', TRUE, NULL)
               ON CONFLICT (user_id, kind, ref_key) DO NOTHING
               RETURNING 1""",
            int(user_id), ref_key,
        )
        if not claimed:
            return  # сегодня уже застолблено (другой таск/воркер)
        sender = _sender or _send_telegram_with_retry
        ok, err = await sender(int(tg_id), await _greeting_existing())
        if not ok:
            # Транзиентный фейл — снимаем claim, чтобы следующий пуш повторил.
            await conn.execute(
                "DELETE FROM notification_log "
                "WHERE user_id = $1 AND kind = 'greeting_daily' AND ref_key = $2",
                int(user_id), ref_key,
            )
            log.info("daily greeting send fail uid=%s: %s", user_id, err)
    except Exception as e:
        log.warning("daily greeting uid=%s: %s", user_id, e)


async def notify_nudge_has_balance(
    user_id: int, balance: float, min_price: float, ref_key: str,
) -> dict:
    """Кейс 1: устройств 0, баланс ≥ минимального тарифа."""
    days = max(1, int(balance // min_price)) if min_price > 0 else 0
    tg_tmpl = await _get_bot_message("nudge_has_balance_tg", _NUDGE_HAS_BALANCE_TG)
    subj_tmpl = await _get_bot_message("nudge_has_balance_subj", _NUDGE_HAS_BALANCE_SUBJ)
    ctx = {
        "balance": _fmt_money(balance).rstrip("₽"),
        "days": days,
        "min_price": _fmt_money(min_price).rstrip("₽"),
        "cabinet_url": config.CABINET_BASE_URL,
    }
    tg_text = tg_tmpl.format(**ctx)
    email_subject = subj_tmpl.format(**ctx)
    email_body = (
        f"На балансе {balance:.2f}₽ — этого хватит на ~{days} дней работы "
        f"самого дешёвого тарифа ({min_price:.2f}₽/день).\n\n"
        f"Добавь первую подписку одной кнопкой:\n"
        f"{config.CABINET_BASE_URL}\n\n"
        f"— {{brand_name}}"
    )
    return await notify_user(
        user_id, "nudge_has_balance", ref_key=ref_key, greet=True,
        tg_text=tg_text,
        email_subject=email_subject,
        email_body=email_body,
        category="promo",
        tg_reply_markup=_add_device_inline_kb(),
    )


async def notify_nudge_no_balance(user_id: int, ref_key: str,
                                  min_price: float = 0.0) -> dict:
    """Кейс 2: устройств 0, баланса нет. Два пути на выбор: пополнить (кнопка
    «Пополнить») ИЛИ позвать друга (реф-бонус динамический из config,
    business_settings.json, hot-reload через Redis). `min_price` — минимальная
    цена тарифа (₽/день): если задана, показываем «нужно от X₽ на балансе».

    Текст адаптируется под PROMO_MODE:
      • PROMO_MODE=True + CPA_FIRST_DEVICE_BONUS_RUB > 0 → «за первое
        устройство друга» (CPA-схема без revshare).
      • Иначе — «за первое пополнение + %» (стандарт); revshare-хвост
        показываем только если ref_percent > 0.
    """
    ref_bonus = float(config.REFERRAL_FIRST_TOPUP_BONUS_RUB)
    ref_percent = float(config.REFERRAL_REVSHARE_PERCENT)
    cpa_bonus = float(getattr(config, "CPA_FIRST_DEVICE_BONUS_RUB", 0) or 0)
    promo_mode = bool(getattr(config, "PROMO_MODE", False))

    if promo_mode and cpa_bonus > 0:
        offer_html = (
            f"Позови друга по своей реферальной ссылке. Когда друг "
            f"зарегистрируется и подключит первую подписку — тебе "
            f"начислится бонус <b>{cpa_bonus:.0f}₽</b>."
        )
        offer_plain = (
            f"Позови друга по своей реферальной ссылке. Когда друг "
            f"зарегистрируется и подключит первую подписку — тебе "
            f"начислится бонус {cpa_bonus:.0f}₽."
        )
    elif ref_percent > 0:
        offer_html = (
            f"Позови друга по своей реферальной ссылке. За его первое "
            f"пополнение тебе начислится бонус <b>{ref_bonus:.0f}₽</b>, "
            f"плюс {ref_percent:.0f}% с каждого его пополнения — навсегда."
        )
        offer_plain = (
            f"Позови друга по своей реферальной ссылке. За его первое "
            f"пополнение тебе начислится бонус {ref_bonus:.0f}₽, плюс "
            f"{ref_percent:.0f}% с каждого его пополнения — навсегда."
        )
    else:
        offer_html = (
            f"Позови друга по своей реферальной ссылке. За его первое "
            f"пополнение тебе начислится бонус <b>{ref_bonus:.0f}₽</b>."
        )
        offer_plain = (
            f"Позови друга по своей реферальной ссылке. За его первое "
            f"пополнение тебе начислится бонус {ref_bonus:.0f}₽."
        )

    # «Нужно от X₽ на балансе» — только если min_price известна (>0).
    min_line_html = (
        f"Чтобы подключить подписку, нужно от <b>{min_price:.2f}₽</b> "
        f"на балансе. " if min_price > 0 else ""
    )
    min_line_plain = (
        f"Чтобы подключить подписку, нужно от {min_price:.2f}₽ "
        f"на балансе. " if min_price > 0 else ""
    )
    tg_text = (
        f"🎁 <b>Хочешь попробовать {{brand_name}}?</b>\n\n"
        f"{min_line_html}Пополни баланс кнопкой ниже 👇\n\n"
        f"<b>Или получи бонус за друга:</b>\n{offer_html}"
    )
    email_subject = "{brand_name}: пополни баланс или получи бонус за друга"
    email_body = (
        f"{min_line_plain}Пополни баланс: {config.CABINET_BASE_URL}\n\n"
        f"Или получи бонус за друга:\n{offer_plain}\n\n"
        f"— {{brand_name}}"
    )
    return await notify_user(
        user_id, "nudge_no_balance", ref_key=ref_key, greet=True,
        tg_text=tg_text,
        email_subject=email_subject,
        email_body=email_body,
        category="promo",
        tg_reply_markup=_topup_inline_kb(site_only=await _site_only_topup(user_id)),
    )


async def notify_nudge_stopped(
    user_id: int, n_devices: int, daily_cost: float, ref_key: str,
) -> dict:
    """Кейс 3: устройства есть, subscription_stopped=TRUE. Follow-up после
    one-shot `balance_stopped` — раз в 2 недели напоминаем, что подписка
    на паузе и ключ переустанавливать не нужно (важно для UX)."""
    tg_tmpl = await _get_bot_message("nudge_stopped_tg", _NUDGE_STOPPED_TG)
    subj_tmpl = await _get_bot_message("nudge_stopped_subj", _NUDGE_STOPPED_SUBJ)
    ctx = {
        "n_devices": n_devices,
        "daily_cost": _fmt_money(daily_cost).rstrip("₽"),
        "cabinet_url": config.CABINET_BASE_URL,
    }
    tg_text = tg_tmpl.format(**ctx)
    email_subject = subj_tmpl.format(**ctx)
    email_body = (
        f"Подписка на паузе. {n_devices} подписок ждут пополнения — "
        f"стоимость {daily_cost:.2f}₽/день.\n\n"
        f"Пополни, и подключение восстановится автоматически:\n"
        f"{config.CABINET_BASE_URL}\n\n"
        f"— {{brand_name}}"
    )
    return await notify_user(
        user_id, "nudge_stopped", ref_key=ref_key, greet=True,
        tg_text=tg_text,
        email_subject=email_subject,
        email_body=email_body,
        category="promo",
    )


# ─────────────────── Auto-delete: 3 kind'а ──────────────────────────────
# Воркер workers/auto_delete.py.
#   • devices_deletion_warning — за 48ч и 24ч до авто-удаления устройств
#     юзера (ЛК остановлен ≥ N дней). Дедуп: ref_key = «devauto-<hours>h-<stopped_date>».
#   • user_deletion_warning — за 48ч и 24ч до soft-delete аккаунта. TG
#     обычно уже заблокирован (is_inactive=TRUE) — идёт best-effort через
#     TG + email + ЛК-inbox. ref_key = «useauto-<hours>h-<inactive_date>».
#   • device_unused — устройство не обращалось к /sub ≥7д, ЛК активен.
#     Повторяется каждые 7д, пока юзер не удалит или не подключит.
#     ref_key = «<device_id>-<yyyy-wNN>» (недельный слот).

_AUTO_DEV_WARN_TG = (
    "⏳ <b>Через {hours} часов подписки будут удалены</b>\n\n"
    "Твой личный кабинет остановлен ({days_stopped} дн). Если не пополнить "
    "баланс, {n_devices} подписок будут удалены с VPN-панелей — потом "
    "придётся заводить заново.\n\n"
    "Пополни баланс, чтобы сохранить подписки."
)
_AUTO_DEV_WARN_SUBJ = "{brand_name}: подписки будут удалены через {hours}ч"

_AUTO_USER_WARN_TG = (
    "⏳ <b>Через {hours} часов аккаунт будет удалён</b>\n\n"
    "Бот заблокирован и ЛК остановлен более {days} дней, баланс 0.\n"
    "Если хочешь сохранить аккаунт — пополни баланс или разблокируй бота."
)
_AUTO_USER_WARN_SUBJ = "{brand_name}: аккаунт будет удалён через {hours}ч"

_AUTO_DEV_UNUSED_TG = (
    "💤 <b>Подписка {device} не в сети</b>\n\n"
    "Давно не подключается, но за неё списывается {price}₽/день. "
    "Если не нужна — удали кнопкой ниже."
)
_AUTO_DEV_UNUSED_SUBJ = "{brand_name}: подписка {device_short} простаивает"

# Месячная (обход/СВОБОДА) простаивает: списание РАЗ В МЕСЯЦ, «{price}₽/день» неверно
# (price_per_day у месячной = 0 → «0₽/день» вводил в заблуждение). Говорим про
# автопродление — чтобы не списалось за следующий месяц. Кнопка — «отключить
# автопродление» (не «удалить»): подписка сохранится до конца оплаченного месяца.
_AUTO_DEV_UNUSED_MONTH_TG = (
    "💤 <b>Подписка {device} не используется</b>\n\n"
    "Вы давно не подключались. Если подписка больше не нужна — отключите "
    "автопродление, чтобы деньги не списались за следующий месяц."
)
_AUTO_DEV_UNUSED_MONTH_SUBJ = "{brand_name}: подписка {device_short} не используется"

# «Пополнил, но устройство не подключается» — отдельное уведомление ПО-
# УСТРОЙСТВЕННО (см. stores/topup_idle.py). {device_short} — короткий id
# устройства. Под сообщением — inline-кнопка «удалить устройство».
_TOPUP_IDLE_TG = (
    "💤 <b>Подписка {device_short} не в сети</b>\n\n"
    "Вы пополнили баланс, но эта подписка больше суток не выходила в сеть — "
    "деньги за неё всё равно списываются.\n\n"
    "Если она вам не нужна — удалите её кнопкой ниже. Не получается "
    "подключиться? Напишите в поддержку."
)
_TOPUP_IDLE_SUBJ = "{brand_name}: подписка {device_short} не подключается"

# Напоминание о НЕАКТИВИРОВАННОЙ подписке (создана, но приложение её ни разу не
# запрашивало). {device_short} — короткий id, {days} — сколько дней назад создана,
# {days_left} — сколько осталось до авто-удаления, {cabinet_url} — ЛК.
_PENDING_ACTIVATE_TG = (
    "📦 <b>Подписка {device_short} ещё не активирована</b>\n\n"
    "Вы создали её {days} дн. назад, но подключение так и не настроено — "
    "деньги за неё не списываются, VPN не работает.\n\n"
    "Нажмите «Активировать» — выберем приложение и покажем QR-код. "
    "Если что-то не получается, напишите в поддержку, поможем.\n\n"
    "Через {days_left} дн. неиспользованная подписка удалится автоматически."
)
_PENDING_ACTIVATE_SUBJ = "{brand_name}: подписка {device_short} ещё не активирована"

# ЧАСОВАЯ дорожка (бот v2): первое напоминание через пару часов, пока человек
# помнит, зачем оформлял подписку. Про авто-удаление тут не пишем — рано.
_PENDING_ACTIVATE_HOURS_TG = (
    "📦 <b>Подписка {device_short} ещё не активирована</b>\n\n"
    "Вы оформили её {age} назад, но так и не подключились. "
    "Возникли трудности?\n\n"
    "Нажмите «📖 Инструкция по подключению» — покажем по шагам. "
    "Если что-то не получается, напишите в поддержку, поможем."
)
_PENDING_ACTIVATE_HOURS_SUBJ = "{brand_name}: подписка {device_short} ждёт подключения"

# Свободные места в подписке на НЕСКОЛЬКИХ (24/36/72 ч после активации).
# {free_phrase} — «2 свободных места», {used}/{cap} — занято/всего.
_FREE_SLOTS_TG = (
    "📱 <b>В подписке {device_short} есть {free_phrase}</b>\n\n"
    "Подключено {used} из {cap}. Свободные места можно отдать близким "
    "или другому своему устройству — отдельная подписка для этого не нужна.\n\n"
    "Нажмите «📖 Инструкция по подключению» — покажем, как добавить."
)
_FREE_SLOTS_SUBJ = "{brand_name}: в подписке {device_short} есть {free_phrase}"

# Подключение устройства к подписке (fire-and-forget на /sub). {device_short} —
# короткий id подписки, {device} — «приложение · модель · ОС · версия»
# (hwid_connections.device_desc), {slot}/{cap} — N-HWID счётчик.
_SUB_ACTIVATED_TG = (
    "✅ <b>Подписка {device_short} активирована</b>\n\n"
    "{charge}"
    "📱 {device}\n\n"
    "Подключено 1 из {cap}."
)
_SUB_DEVICE_ADDED_TG = (
    "📱 <b>В подписку {device_short} добавлено новое устройство</b>\n\n"
    "{device}\n\n"
    "Подключено {slot} из {cap}."
)


def sub_card_keyboard(device_id: str) -> dict:
    """Inline-кнопка «Открыть подписку» под уведомлением о подключении —
    ведёт в карточку подписки в боте (`dev:view:` → штатный экран). Формат
    Telegram Bot API `reply_markup` (чистая, тест)."""
    return {
        "inline_keyboard": [
            [{"text": "📱 Открыть подписку",
              "callback_data": f"dev:view:{device_id}"}],
        ],
    }


def free_slots_keyboard(device_id: str, howto: bool = False) -> dict:
    """Кнопки под напоминанием о свободных местах в подписке (чистая, тест=бой):
    «Открыть подписку» (та же `sub_card_keyboard`, своей не заводим) + при
    `howto=True` — «📖 Инструкция по подключению» (мастер бота v2; вне гейта
    этого экрана нет)."""
    kb = sub_card_keyboard(device_id)
    if howto:
        kb["inline_keyboard"].append([{"text": "📖 Инструкция по подключению",
                                       "callback_data": "cmd:instruction"}])
    return kb


def pending_activation_keyboard(device_id: str, support_url: str = "",
                                howto: bool = False) -> dict:
    """Inline-кнопки под напоминанием о неактивированной подписке (чистая, тест=бой):
      • «Активировать» → `dev:qr:{id}` — ШТАТНЫЙ экран выбора приложения в боте
        (тот же, что после добавления подписки): приложение → QR + ссылка + «Скачать».
        Новый обработчик не заводим — переиспользуем существующий.
      • «📖 Инструкция по подключению» → `cmd:instruction` (мастер бота v2) —
        только при `howto=True`: вне гейта этого экрана у юзера нет.
      • «Написать в поддержку» → ссылка на бота поддержки (пусто → кнопки нет)."""
    rows: list[list[dict]] = [
        [{"text": "🚀 Активировать", "callback_data": f"dev:qr:{device_id}"}],
    ]
    if howto:
        rows.append([{"text": "📖 Инструкция по подключению",
                      "callback_data": "cmd:instruction"}])
    url = (support_url or "").strip()
    if url.startswith(("http://", "https://", "tg://")):
        rows.append([{"text": "💬 Написать в поддержку", "url": url}])
    return {"inline_keyboard": rows}


def should_notify_unused(billing_period: str, auto_renew: bool) -> bool:
    """Слать ли уведомление о простое подписки. МЕСЯЧНУЮ с УЖЕ выключенным
    автопродлением НЕ дёргаем (она и так не продлится — «уберите автопродление»
    бессмысленно). Остальные (подневные; месячные с ✓автопродлением) — да. Чистая
    (тест=бой). SQL-выборка кандидатов (`_SQL_UNUSED_DEVICES`) зеркалит это."""
    if (billing_period or "day") == "month" and not auto_renew:
        return False
    return True


def unused_notification_kind(billing_period: str) -> str:
    """Какой текст/кнопку слать в уведомлении о простое: 'month' | 'day'. МЕСЯЧНАЯ —
    про автопродление (списание раз в месяц, «{price}₽/день» неверно) + кнопка
    «отключить автопродление»; ПОДНЕВНАЯ — цена/день + кнопка «удалить». Чистая (тест=бой)."""
    return "month" if (billing_period or "day") == "month" else "day"


def unused_month_keyboard(device_id: str) -> dict:
    """Клавиатура под уведомлением о простое МЕСЯЧНОЙ подписки: «🔁 Отключить
    автопродление» (`dev:arenoff:` → set_auto_renew(...,False): подписка доживёт
    оплаченный месяц и не продлится). Чистая (формат Telegram reply_markup)."""
    return {
        "inline_keyboard": [
            [{"text": "🔁 Отключить автопродление",
              "callback_data": f"dev:arenoff:{device_id}"}],
        ],
    }


def activation_charge_line(amount: float) -> str:
    """Строка «💳 Списано X₽» перед описанием приложения в уведомлении об
    активации. Для бесплатной/бонусной активации (amount<=0) — ПУСТАЯ строка
    (не пишем «Списано 0₽», см. CLAUDE.md «тексты без лишнего»). Чистая, тест
    `test_sub_activated_notify`."""
    try:
        a = float(amount or 0)
    except (TypeError, ValueError):
        a = 0.0
    if a <= 0:
        return ""
    return f"💳 Списано {_fmt_money(a)}\n\n"


async def notify_subscription_activated(
    user_id: int, device_short: str, plan_name: str, device: str,
    device_id: str, amount: float = 0.0, cap: int = 1, ref_key: str = "",
) -> dict:
    """«Подписка активирована» при ПЕРВОМ /sub (ленивая активация) — с суммой
    списания ({charge}, пусто для бесплатной), описанием подключившегося
    устройства ({device} из HWID-заголовков), счётчиком слотов «Подключено 1 из
    {cap}» и inline-кнопкой «Открыть подписку» (карточка в боте). Транзакционное,
    дедуп по (kind, ref_key=device_short) через notification_log. TG-only."""
    tg_tmpl = await _get_bot_message("sub_activated_tg", _SUB_ACTIVATED_TG)
    tg_text = tg_tmpl.format(device_short=device_short, plan=plan_name or "",
                             device=device, charge=activation_charge_line(amount),
                             amount=_fmt_money(amount).rstrip("₽"),
                             cap=int(cap) or 1)
    return await notify_user(
        user_id, "sub_activated", ref_key=ref_key or device_short,
        tg_text=tg_text, category="transactional",
        tg_reply_markup=sub_card_keyboard(device_id),
    )


async def notify_device_added(
    user_id: int, device_short: str, plan_name: str, device: str,
    slot: int, cap: int, device_id: str, ref_key: str,
) -> dict:
    """«В подписку добавлено новое устройство» при регистрации НОВОГО HWID-слота
    (месячная N-HWID, 2-е и далее устройство) — с описанием устройства, счётчиком
    «N из M» и inline-кнопкой «Открыть подписку». Дедуп по (kind, ref_key=
    device_id:hwid). TG-only."""
    tg_tmpl = await _get_bot_message("sub_device_added_tg", _SUB_DEVICE_ADDED_TG)
    tg_text = tg_tmpl.format(device_short=device_short, plan=plan_name or "",
                             device=device, slot=int(slot), cap=int(cap))
    return await notify_user(
        user_id, "sub_device_added", ref_key=ref_key,
        tg_text=tg_text, category="transactional",
        tg_reply_markup=sub_card_keyboard(device_id),
    )


async def notify_devices_deletion_warning(
    user_id: int, hours_left: int, days_stopped: int,
    n_devices: int, ref_key: str,
) -> dict:
    """Пред-уведомление за 48ч/24ч до авто-удаления всех устройств юзера
    (ЛК остановлен ≥ N дней). Промо-категория — email подавляется флагом
    ENABLE_PROMO_EMAILS. TG идёт всегда, ЛК-inapp пишется отдельно из
    воркера."""
    tg_tmpl = await _get_bot_message("auto_dev_warn_tg", _AUTO_DEV_WARN_TG)
    subj_tmpl = await _get_bot_message("auto_dev_warn_subj", _AUTO_DEV_WARN_SUBJ)
    ctx = {
        "hours": hours_left,
        "days_stopped": days_stopped,
        "n_devices": n_devices,
        "cabinet_url": config.CABINET_BASE_URL,
    }
    tg_text = tg_tmpl.format(**ctx)
    email_subject = subj_tmpl.format(**ctx)
    email_body = (
        f"Личный кабинет остановлен {days_stopped} дней, баланс 0.\n"
        f"Через {hours_left} часов {n_devices} подписок будут удалены с "
        f"VPN-панелей.\n\n"
        f"Пополни баланс: {config.CABINET_BASE_URL}\n\n"
        f"— {{brand_name}}"
    )
    return await notify_user(
        user_id, "auto_dev_warn", ref_key=ref_key, greet=True,
        tg_text=tg_text,
        email_subject=email_subject,
        email_body=email_body,
        category="promo",
    )


async def notify_user_deletion_warning(
    user_id: int, hours_left: int, days_inactive: int, ref_key: str,
) -> dict:
    """Пред-уведомление за 48ч/24ч до soft-delete аккаунта. TG best-effort
    (юзер уже is_inactive — сообщение скорее всего не дойдёт, но если
    юзер разблокировал бота на другом устройстве — увидит)."""
    tg_tmpl = await _get_bot_message("auto_user_warn_tg", _AUTO_USER_WARN_TG)
    subj_tmpl = await _get_bot_message("auto_user_warn_subj", _AUTO_USER_WARN_SUBJ)
    ctx = {
        "hours": hours_left,
        "days": days_inactive,
        "cabinet_url": config.CABINET_BASE_URL,
    }
    tg_text = tg_tmpl.format(**ctx)
    email_subject = subj_tmpl.format(**ctx)
    email_body = (
        f"Бот в Telegram заблокирован уже {days_inactive} дней, ЛК "
        f"остановлен, баланс 0. Через {hours_left} часов аккаунт будет "
        f"удалён (soft-delete: TG ID сохранится, но подписки и данные "
        f"будут очищены).\n\n"
        f"Если хочешь сохранить аккаунт — открой личный кабинет или "
        f"разблокируй бота:\n"
        f"{config.CABINET_BASE_URL}\n\n"
        f"— {{brand_name}}"
    )
    return await notify_user(
        user_id, "auto_user_warn", ref_key=ref_key, greet=True,
        tg_text=tg_text,
        email_subject=email_subject,
        email_body=email_body,
        category="promo",
    )


async def notify_device_unused(
    user_id: int, device_short: str, price_per_day: float,
    days_unused: int, ref_key: str, device_id: str = "", name: str = "",
    billing_period: str = "day", auto_renew: bool = True,
) -> dict:
    """Уведомление «подписка простаивает». ПОДНЕВНАЯ — «списывается {price}₽/день,
    удали кнопкой ниже» (кнопка `dev:del:` → штатный экран). МЕСЯЧНАЯ — «списание раз
    в месяц, отключите автопродление» (кнопка `dev:arenoff:`): price_per_day у месячной
    = 0 → «0₽/день» вводил в заблуждение (жалоба). Месячную с УЖЕ выключенным
    автопродлением НЕ шлём (`should_notify_unused`) — защита на случай если кандидат
    всё же просочился мимо SQL-фильтра. Cadence — ref_key (недельный слот).
    Выбор текста/кнопки — чистые `unused_notification_kind`/`should_notify_unused`."""
    if not should_notify_unused(billing_period, auto_renew):
        return {"status": "skipped"}
    device_label = device_short + (f" · {name}" if (name or "").strip() else "")
    ctx = {
        "device": device_label,
        "device_short": device_short,   # обратная совместимость со старым override
        "name": (name or "").strip(),
        "days": days_unused,
        "price": _fmt_money(price_per_day).rstrip("₽"),
        "cabinet_url": config.CABINET_BASE_URL,
    }
    if unused_notification_kind(billing_period) == "month":
        tg_tmpl = await _get_bot_message(
            "auto_dev_unused_month_tg", _AUTO_DEV_UNUSED_MONTH_TG)
        subj_tmpl = await _get_bot_message(
            "auto_dev_unused_month_subj", _AUTO_DEV_UNUSED_MONTH_SUBJ)
        email_body = (
            f"Подписка {device_label} давно не используется.\n"
            f"Если она больше не нужна — отключите автопродление в личном "
            f"кабинете, чтобы деньги не списались за следующий месяц.\n\n"
            f"{config.CABINET_BASE_URL}\n\n— {{brand_name}}"
        )
        kb = unused_month_keyboard(device_id) if device_id else None
    else:
        tg_tmpl = await _get_bot_message("auto_dev_unused_tg", _AUTO_DEV_UNUSED_TG)
        subj_tmpl = await _get_bot_message(
            "auto_dev_unused_subj", _AUTO_DEV_UNUSED_SUBJ)
        email_body = (
            f"Устройство {device_label} давно не подключалось.\n"
            f"Если больше не нужно — удали его в личном кабинете, чтобы не "
            f"списывались деньги ({price_per_day:.2f}₽/день).\n\n"
            f"{config.CABINET_BASE_URL}\n\n"
            f"— {{brand_name}}"
        )
        kb = topup_idle.topup_idle_keyboard(device_id) if device_id else None
    tg_text = tg_tmpl.format(**ctx)
    email_subject = subj_tmpl.format(**ctx)
    return await notify_user(
        user_id, "auto_dev_unused", ref_key=ref_key, greet=True,
        tg_text=tg_text,
        email_subject=email_subject,
        email_body=email_body,
        category="promo",
        tg_reply_markup=kb,
    )


async def notify_pending_activation(
    user_id: int, device_short: str, device_id: str, ref_key: str,
    *, age_days: int, days_left: int, age_hours: int | None = None,
    howto: bool = False,
) -> dict:
    """«Подписка создана, но не активирована» — напоминание на 1/3/7-й день.

    TG: текст из bot_messages (`pending_activate_tg`) + кнопки «Активировать»
    (`dev:qr:` → штатный выбор приложения) и «Написать в поддержку». Бота нет /
    не доставилось → письмо со ссылкой в ЛК (как у всех notify_*; `category="promo"`
    → подавляется `ENABLE_PROMO_EMAILS=false`). Дедуп — ref_key
    (`activation.pending_ref_key`: одно напоминание на подписку × день-окно)."""
    hours_track = age_hours is not None
    ctx = {
        "device_short": device_short,
        "days": int(age_days),
        "days_left": int(days_left),
        "hours": int(age_hours or 0),
        "age": activation.age_phrase(age_hours or 0),
        "cabinet_url": config.CABINET_BASE_URL,
    }
    if hours_track:
        tg_tmpl = await _get_bot_message("pending_activate_hours_tg",
                                         _PENDING_ACTIVATE_HOURS_TG)
        subj_tmpl = await _get_bot_message("pending_activate_hours_subj",
                                           _PENDING_ACTIVATE_HOURS_SUBJ)
        email_body = (
            f"Подписка {device_short} оформлена {ctx['age']} назад, но так и не "
            f"активирована — приложение ни разу не запрашивало конфигурацию.\n\n"
            f"Откройте личный кабинет, выберите приложение и подключитесь:\n"
            f"{config.CABINET_BASE_URL}\n\n"
            f"Если не получается — напишите в поддержку, поможем.\n\n"
            f"— {{brand_name}}"
        )
    else:
        tg_tmpl = await _get_bot_message("pending_activate_tg", _PENDING_ACTIVATE_TG)
        subj_tmpl = await _get_bot_message("pending_activate_subj",
                                           _PENDING_ACTIVATE_SUBJ)
        email_body = (
            f"Подписка {device_short} создана {age_days} дн. назад, но так и не "
            f"активирована — приложение ни разу не запрашивало конфигурацию.\n\n"
            f"Откройте личный кабинет, выберите приложение и подключитесь:\n"
            f"{config.CABINET_BASE_URL}\n\n"
            f"Если не получается — напишите в поддержку, поможем.\n"
            f"Через {days_left} дн. неиспользованная подписка удалится автоматически.\n\n"
            f"— {{brand_name}}"
        )
    return await notify_user(
        user_id, "pending_activate", ref_key=ref_key, greet=True,
        tg_text=tg_tmpl.format(**ctx),
        email_subject=subj_tmpl.format(**ctx),
        email_body=email_body,
        category="promo",
        tg_reply_markup=pending_activation_keyboard(
            device_id, getattr(config, "SUPPORT_URL", ""), howto=howto),
    )


async def notify_free_slots(
    user_id: int, device_short: str, device_id: str, ref_key: str,
    *, cap: int, used: int, howto: bool = False,
) -> dict:
    """«В подписке есть свободные места» — напоминание через 24/36/72 ч после
    активации (воркер `notify_pending_activation`, часовой прогон).

    Смысл: подписка на N человек оплачена целиком, а пользуется ею один —
    напоминаем, что места можно отдать близким (вторую подписку покупать не
    нужно). Решение «слать ли» — чистая `hwid_connections.notify_free_slots`,
    дедуп — ref_key (`hwid_connections.slots_ref_key`: одно на подписку × окно).
    """
    free = max(0, int(cap) - int(used))
    ctx = {
        "device_short": device_short,
        "cap": int(cap),
        "used": int(used),
        "free": free,
        "free_phrase": hwid_connections.free_slots_phrase(free),
        "cabinet_url": config.CABINET_BASE_URL,
    }
    tg_tmpl = await _get_bot_message("free_slots_tg", _FREE_SLOTS_TG)
    subj_tmpl = await _get_bot_message("free_slots_subj", _FREE_SLOTS_SUBJ)
    email_body = (
        f"В подписке {device_short} подключено {used} из {cap} — "
        f"{ctx['free_phrase']}.\n\n"
        "Свободные места можно отдать близким или другому своему устройству, "
        "отдельная подписка для этого не нужна. Как добавить — в личном "
        f"кабинете:\n{config.CABINET_BASE_URL}\n\n— {{brand_name}}"
    )
    return await notify_user(
        user_id, "free_slots", ref_key=ref_key, greet=True,
        tg_text=tg_tmpl.format(**ctx),
        email_subject=subj_tmpl.format(**ctx),
        email_body=email_body,
        category="promo",
        tg_reply_markup=free_slots_keyboard(device_id, howto=howto),
    )


async def notify_device_topup_idle(
    user_id: int, device_short: str, device_id: str, ref_key: str,
) -> dict:
    """«Пополнил, но устройство не выходит в сеть >суток» — отдельное
    уведомление платящим ПО-УСТРОЙСТВЕННО (см. stores/topup_idle.py). Под
    TG-сообщением — inline-кнопка «удалить устройство» (`dev:del:{id}` →
    штатный подтверждающий экран бота). Cadence/дедуп — через ref_key
    (одно на пару пополнение×устройство)."""
    tg_tmpl = await _get_bot_message("topup_idle_tg", _TOPUP_IDLE_TG)
    subj_tmpl = await _get_bot_message("topup_idle_subj", _TOPUP_IDLE_SUBJ)
    ctx = {"device_short": device_short, "cabinet_url": config.CABINET_BASE_URL}
    tg_text = tg_tmpl.format(**ctx)
    email_subject = subj_tmpl.format(**ctx)
    email_body = (
        f"Вы пополнили баланс, но подписка {device_short} больше суток не "
        "выходила в сеть — деньги за неё всё равно списываются.\n\n"
        "Если она вам не нужна — удалите её в личном кабинете. Если не "
        "получается подключиться — напишите в поддержку.\n\n"
        f"{config.CABINET_BASE_URL}\n\n— {{brand_name}}"
    )
    return await notify_user(
        user_id, "topup_idle", ref_key=ref_key, greet=True,
        tg_text=tg_text,
        email_subject=email_subject,
        email_body=email_body,
        category="promo",
        tg_reply_markup=topup_idle.topup_idle_keyboard(device_id),
    )


async def notify_bonus_expiry(
    user_id: int, device_short: str, hours: int, ref_key: str, *,
    plan_name: str, price: float, period: str, need: float,
) -> dict:
    """Напоминание «бонус на устройстве заканчивается ~через Nч; после — тариф X по цене;
    пополни, иначе отключится». Шлётся ТОЛЬКО при недоборе баланса (решает воркер
    bonus_lifecycle). Дедуп + ежедневное приветствие — в notify_user по ref_key
    (`{device_id}:{bucket}`). `period`='день'|'месяц'. Числа — из приёмника, без хардкода."""
    tg_text = (
        f"⏳ Бонус на подписке <b>{device_short}</b> заканчивается примерно через "
        f"<b>{hours} ч</b>.\n\n"
        f"После него — тариф «{plan_name}» ({_fmt_money(price)}/{period}). "
        f"Пополни баланс на {_fmt_money(need)}, иначе подписка отключится."
    )
    email_subject = f"Бонус на подписке {device_short} скоро закончится"
    email_body = (
        f"Бонусный период на подписке {device_short} заканчивается примерно через "
        f"{hours} ч.\n"
        f"После него подписка перейдёт на тариф «{plan_name}» "
        f"({price:.2f}₽/{period}).\n"
        f"Чтобы она не отключилась — пополни баланс на {need:.2f}₽:\n\n"
        f"{config.CABINET_BASE_URL}\n\n— {{brand_name}}"
    )
    return await notify_user(
        user_id, "bonus_expiry", ref_key=ref_key, greet=True,
        tg_text=tg_text, email_subject=email_subject, email_body=email_body,
        category="promo",
    )


async def notify_bonus_paused(
    user_id: int, device_short: str, ref_key: str, *,
    plan_name: str, auto_renew: bool, need: float,
) -> dict:
    """Бонус на устройстве истёк, но списать за тариф-приёмник не вышло →
    устройство приостановлено (xray disable). Раньше приходило «за час до
    отключения», а само событие отключения — молча (баг). Причина паузы:
      • auto_renew выключен → вернуть тумблером автопродления;
      • баланса не хватило → пополнить на `need` и «Возобновить».
    Дедуп one-shot per событие: ref_key = f"{device_id}:paused"."""
    if not auto_renew:
        tail = ("Автопродление выключено — включи его в настройках подписки, "
                "и она возобновится.")
        email_tail = ("Автопродление выключено — включите его в настройках "
                      "подписки, чтобы возобновить работу.")
    else:
        tail = (f"Пополни баланс на {_fmt_money(need)} и нажми «Возобновить» "
                f"в карточке подписки.")
        email_tail = (f"Пополните баланс на {need:.2f}₽ и возобновите подписку "
                      f"в личном кабинете.")
    tg_text = (
        f"⏸️ Бонус на подписке <b>{device_short}</b> закончился.\n\n"
        f"Подписка переведена на тариф «{plan_name}» и приостановлена.\n"
        f"{tail}"
    )
    email_subject = f"{{brand_name}}: подписка {device_short} приостановлена"
    email_body = (
        f"Бонусный период на подписке {device_short} закончился.\n"
        f"Подписка переведена на тариф «{plan_name}» и приостановлена.\n\n"
        f"{email_tail}\n\n{config.CABINET_BASE_URL}\n\n— {{brand_name}}"
    )
    return await notify_user(
        user_id, "bonus_paused", ref_key=ref_key, greet=True,
        tg_text=tg_text, email_subject=email_subject, email_body=email_body,
        # Кнопка «Пополнить N₽» на КОНКРЕТНУЮ нехватку (need=цена−баланс, мин. 100₽),
        # а не жёсткие 100 — чтобы одного клика хватило возобновить устройство.
        tg_reply_markup=(_topup_inline_kb(_quick_topup_amount(need),
                                          site_only=await _site_only_topup(user_id))
                         if auto_renew else None),
        category="promo",
    )


async def notify_bonus_reminder(
    user_id: int, bonus_amount: float, ref_key: str,
    full_name: str = "друг",
) -> dict:
    """11:00 напоминание юзеру, который зарегистрировался в TG, но не
    получил bonus_given (не подписался на канал). Три раза за жизнь юзера:
    день 1, день 4, день 11 после регистрации — воркер выбирает по возрасту.

    Тексты через bot_content:
      • greeting_bonus_reminder — приветствие (динамическое {full_name})
      • bonus_reminder_body     — тело (динамическое {bonus_subscribe})

    Inline-клавиатура: «📢 Подписаться на канал» + «✅ Я подписался!»
    (тот же subscribe_kb() что в боте /bonus). callback_data
    `check_sub_bonus` уже обрабатывается в bot/bot.py.

    Не отправляем juzeram без tg_id (email/login-only): им bonus TG-flow
    неприменим по определению.
    """
    greeting_tmpl = await _get_bot_message(
        "greeting_bonus_reminder",
        "Ассаламу 1алайкум — если это приветствие вам близко. "
        "И в любом случае — мир вашему дому и добра, {full_name}! 🛡️",
    )
    body_tmpl = await _get_bot_message(
        "bonus_reminder_body",
        "Надёжный доступ ко всем сайтам в сети, стабильный пинг и "
        "скорость без потерь.\n\n"
        "🎁 <b>Дарим {bonus_subscribe} бонусных рублей на баланс!</b>\n"
        "Подпишись на канал, чтобы забрать их:\n"
        "📣 <a href='{channel_url}'>{brand_name}</a>",
    )
    ctx = {
        "full_name": html.escape(full_name or "друг"),
        "bonus_subscribe": f"{bonus_amount:.0f}",
        "channel_url": config.CHANNEL_URL,
    }
    tg_text = greeting_tmpl.format(**ctx) + "\n\n" + body_tmpl.format(**ctx)
    # Клавиатура-зеркало bot.subscribe_kb() — юзер сразу видит две кнопки,
    # тыкает «Я подписался» → callback уходит боту → тот проверяет
    # подписку и начисляет бонус (существующий обработчик check_sub_bonus).
    reply_markup = {
        "inline_keyboard": [
            [{"text": "📢 Подписаться на канал", "url": config.CHANNEL_URL}],
            [{"text": "✅ Я подписался!", "callback_data": "check_sub_bonus"}],
        ]
    }
    # Только TG-канал: юзер без tg_id по определению не может получить
    # welcome-bonus (он привязан к подписке на TG-канал). email пропускаем
    # выставлением пустых полей → notify_user вернёт "no available channel"
    # для юзеров без TG, что нам и нужно.
    return await notify_user(
        user_id, "bonus_reminder", ref_key=ref_key,
        tg_text=tg_text,
        email_subject="", email_body="",
        category="promo",
        tg_reply_markup=reply_markup,
    )


async def notify_payment_received(user_id: int, amount: float,
                                    new_balance: float,
                                    payment_ref: str) -> dict:
    """Чек о пополнении. payment_ref = provider_payment_id (уникален per-платёж)."""
    tg_text = (
        f"✅ <b>Платёж получен</b>\n\n"
        f"Сумма: <b>{amount:.2f}₽</b>\n"
        f"Новый баланс: <b>{new_balance:.2f}₽</b>\n\n"
        "Спасибо за пополнение!"
    )
    email_subject = f"{{brand_name}}: пополнение на {amount:.2f}₽"
    email_body = (
        f"Спасибо за пополнение!\n\n"
        f"Зачислено: {amount:.2f}₽\n"
        f"Новый баланс: {new_balance:.2f}₽\n\n"
        f"Личный кабинет: {config.CABINET_BASE_URL}\n\n"
        f"— {{brand_name}}"
    )
    return await notify_user(
        user_id, "payment_received", ref_key=payment_ref,
        tg_text=tg_text,
        email_subject=email_subject,
        email_body=email_body,
        category="transactional",
    )


async def notify_refund(user_id: int, refund_amount: float, deduct_amount: float,
                        new_balance: float, comment: str = "",
                        ref_key: str = "") -> dict:
    """Уведомление о возврате средств (инициирован админом/поддержкой).
    refund_amount — сумма на карту/счёт, deduct_amount — списано с баланса ЛК.
    ref_key уникален per-возврат (не дедупим разные возвраты)."""
    lines = ["↩️ <b>Возврат средств</b>", ""]
    if refund_amount > 0:
        lines.append(f"Возвращено на карту/счёт: <b>{refund_amount:.2f}₽</b>")
    if deduct_amount > 0:
        lines.append(f"Списано с баланса ЛК: <b>{deduct_amount:.2f}₽</b>")
    lines.append(f"Баланс ЛК: <b>{new_balance:.2f}₽</b>")
    if comment:
        lines += ["", comment]
    tg_text = "\n".join(lines)
    email_lines = ["Оформлен возврат средств.", ""]
    if refund_amount > 0:
        email_lines.append(f"Возвращено на карту/счёт: {refund_amount:.2f}₽")
    if deduct_amount > 0:
        email_lines.append(f"Списано с баланса ЛК: {deduct_amount:.2f}₽")
    email_lines.append(f"Баланс ЛК: {new_balance:.2f}₽")
    if comment:
        email_lines += ["", comment]
    email_lines += ["", f"Личный кабинет: {config.CABINET_BASE_URL}", "", "— {{brand_name}}"]
    return await notify_user(
        user_id, "refund", ref_key=ref_key or f"refund-{user_id}",
        tg_text=tg_text,
        email_subject="{brand_name}: возврат средств",
        email_body="\n".join(email_lines),
        category="transactional",
    )


async def notify_dispute_frozen(user_id: int, payment_ref: str) -> dict:
    """Юзеру: по платежу открыт спор (Platega Disputed) → аккаунт временно
    заморожен. ref_key per-платёж (повторный webhook не задвоит)."""
    tg_text = (
        "🧊 <b>Доступ временно заморожен</b>\n\n"
        "По одному из ваших платежей открыт спор (возврат через банк/платёжную "
        "систему). На время рассмотрения доступ к VPN и действия в кабинете "
        "приостановлены.\n\n"
        "Если спор завершится в нашу пользу — доступ восстановится автоматически. "
        "Если это недоразумение — напишите в поддержку."
    )
    email_body = (
        "По одному из ваших платежей открыт спор. На время рассмотрения доступ к "
        "VPN и действия в кабинете приостановлены; при завершении спора в нашу "
        f"пользу доступ восстановится автоматически.\n\n"
        f"Личный кабинет: {config.CABINET_BASE_URL}\n\n— {{brand_name}}"
    )
    return await notify_user(
        user_id, "dispute_frozen", ref_key=f"dispute-frozen-{payment_ref}",
        tg_text=tg_text,
        email_subject="{brand_name}: доступ временно заморожен (спор по платежу)",
        email_body=email_body,
        category="transactional",
    )


async def notify_dispute_unfrozen(user_id: int, payment_ref: str) -> dict:
    """Юзеру: спор решён в нашу пользу → заморозка снята."""
    tg_text = (
        "✅ <b>Доступ восстановлен</b>\n\n"
        "Спор по платежу завершён в нашу пользу — заморозка снята, VPN и кабинет "
        "снова доступны."
    )
    email_body = (
        "Спор по платежу завершён в нашу пользу — заморозка снята, доступ "
        f"восстановлен.\n\nЛичный кабинет: {config.CABINET_BASE_URL}\n\n— {{brand_name}}"
    )
    return await notify_user(
        user_id, "dispute_unfrozen", ref_key=f"dispute-unfrozen-{payment_ref}",
        tg_text=tg_text,
        email_subject="{brand_name}: доступ восстановлен",
        email_body=email_body,
        category="transactional",
    )
