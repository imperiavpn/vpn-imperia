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

import asyncio
import html
import logging
from datetime import UTC, datetime, timedelta


from core import config

from core import db

from core import http_client

from core import mail


from stores import notifications_store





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
            await mark_inactive(conn, int(user_id))
        else:
            await bump_broadcast_failure(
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
        client = await http_client.get_external_client()
        r = await client.post(f"{_TG_API}/bot{token}/sendMessage",
                              json=payload, timeout=10.0)
        body = {}
        try:
            body = r.json()
        except Exception:
            pass
        if r.status_code == 200 and body.get("ok"):
            return True, ""
        return False, body.get("description") or f"HTTP {r.status_code}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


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
        if ok or not _is_network_error(err):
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
    inapp: bool = True,
) -> dict:
    """Единая точка входа для отправки уведомления юзеру.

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
                        expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(
                            days=config.NOTIFY_INAPP_TTL_DAYS),
                    )
                    sent.append("lk")
                except Exception as e:      # колокольчик не роняет остальное
                    log.warning("notify_user inapp fail uid=%s kind=%s: %s",
                                user_id, kind, e)

        # 2) Telegram — если привязан и бот не заблокирован.
        if "tg" in plan:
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
        # notifications.expires_at — TIMESTAMP (naive), поэтому naive UTC.
        if inapp_expires_at is None:
            inapp_expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(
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


async def mark_inactive(conn, user_id: int) -> None:
    """Помечает пользователя как недоступного для рассылки (бот заблокирован/аккаунт удалён)."""
    await conn.execute(
        """UPDATE users
              SET is_inactive = TRUE,
                  inactive_since = COALESCE(inactive_since, NOW()),
                  broadcast_failures = broadcast_failures + 1
            WHERE user_id = $1""",
        int(user_id),
    )


async def bump_broadcast_failure(conn, user_id: int, threshold: int = 3) -> bool:
    """Инкрементит счётчик неудач рассылки. Возвращает True, если после инкремента
    пользователь стал неактивным (порог достигнут)."""
    new_count = await conn.fetchval(
        """UPDATE users
              SET broadcast_failures = broadcast_failures + 1
            WHERE user_id = $1
        RETURNING broadcast_failures""",
        int(user_id),
    )
    if new_count is not None and new_count >= threshold:
        await conn.execute(
            """UPDATE users SET is_inactive = TRUE,
                                inactive_since = COALESCE(inactive_since, NOW())
                WHERE user_id = $1 AND is_inactive = FALSE""",
            int(user_id),
        )
        return True
    return False
