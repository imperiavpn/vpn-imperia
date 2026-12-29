"""Бот поддержки проекта (sihasupport) — клиент ↔ форум-топики ↔ операторы.

Отдельный Telegram-бот (НЕ основной `sihabot`, НЕ сторонний LivegramBot). Админ в
форум-супергруппе владельца (`SUPPORT_FORUM_CHAT_ID`, Topics ON, право Manage Topics).

Ф1 — клиент пишет боту в ЛС → ТРЕД (топик «Тикет #N» + шапка) → владелец отвечает в
топике → клиенту в ЛС. Ф2 — веб-реле (`support.to_forum`/`web_reply`, SSE).

Ф3 — ОПЕРАТОРЫ (гейт `SUPPORT_OPERATORS_ENABLED`, деф. False): обращение = СЕССИЯ.
Клиент пишет → сессия → ступенчатая раздача «Принять #N» свободным операторам
(отдохнувший первым → через N мин всем). Оператор принял → топик в ЕГО личной
группе (редакт-шапка БЕЗ контактов) + реплей текущей сессии; пишет в топике → клиенту
(+ зеркало в форум владельца). Авто-закрытие 12ч/кнопка «Закрыть» → топик сессии у
оператора удаляется. Форум владельца — полный архив. Онбординг: `/op_add` (владелец) +
`/register` (оператор в своей группе). Sweep (авто-закрытие/очередь/ретеншн архива
`SUPPORT_ARCHIVE_TTL_DAYS`) — фоновая задача рядом с polling.

Чистая логика (имена/шапка/раздача/claim/авто-закрытие/приватность) — в
`stores/support_store.py` (тест=бой); здесь Telegram-оркестрация. Антифлуд входящих —
`ratelimit.check("support_tg_msg")`.
"""
from __future__ import annotations

from core.log_setup import configure_logging
from core.time_utils import utc_now
import asyncio
import base64
import json
import logging
from stores import project_settings
from datetime import UTC, datetime, timedelta

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import CommandStart
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from asyncpg.exceptions import UniqueViolationError

from core import config, db, ratelimit, redis_store
from stores import notifications as notif
from stores import notifications_store
from stores import support_store as ss

log = logging.getLogger("support_bot")

dp = Dispatcher()

_TG_LIMIT = 4096   # жёсткий лимит тела сообщения Telegram


async def _safe_call(method, *args, **kwargs):
    """Вызов Bot API с обработкой флуд-контроля и «мягких» ошибок. Возвращает
    результат или None. TelegramRetryAfter → подождать и один повтор;
    Forbidden/BadRequest (клиент заблокировал, топик удалён и т.п.) → лог + None."""
    for _ in range(2):
        try:
            return await method(*args, **kwargs)
        except TelegramRetryAfter as e:
            await asyncio.sleep(int(e.retry_after) + 1)
        except (TelegramForbiddenError, TelegramBadRequest) as e:
            log.warning("support tg call soft-fail: %s", e)
            return None
        except Exception as e:                      # noqa: BLE001 — не роняем бота
            log.warning("support tg call error: %s", e)
            return None
    return None


async def _post_to_topic(bot: Bot, thread_id: int, html_text: str):
    """Пост в топик форума (parse_mode=HTML; текст уже экранирован вызывающим)."""
    return await _safe_call(
        bot.send_message, config.SUPPORT_FORUM_CHAT_ID, html_text,
        message_thread_id=int(thread_id), parse_mode="HTML",
    )


# ─────────────── Вложения (скриншоты/файлы) ───────────────
def _media_kwargs(caption: str, message_thread_id: int | None) -> dict:
    kw = {}
    if message_thread_id:
        kw["message_thread_id"] = int(message_thread_id)
    if caption:
        kw["caption"] = caption[:1024]
    return kw


async def _send_media(bot: Bot, chat_id: int, file_id: str, file_type: str | None, *,
                      caption: str = "", message_thread_id: int | None = None):
    """Переслать вложение по file_id (тот же бот → file_id переиспользуется в любом
    чате; без скачивания). caption режем под лимит подписи TG (1024)."""
    kw = _media_kwargs(caption, message_thread_id)
    if file_type == "document":
        return await _safe_call(bot.send_document, int(chat_id), file_id, **kw)
    if file_type == "video":
        return await _safe_call(bot.send_video, int(chat_id), file_id, **kw)
    return await _safe_call(bot.send_photo, int(chat_id), file_id, **kw)


def _file_id_of_sent(msg, file_type: str | None) -> str | None:
    """Достать file_id из ОТПРАВЛЕННОГО нами сообщения (чтобы переиспользовать в
    других чатах + сохранить в журнал). None — если не распознали."""
    if msg is None:
        return None
    if file_type == "video" and getattr(msg, "video", None):
        return msg.video.file_id
    if file_type == "document" and getattr(msg, "document", None):
        return msg.document.file_id
    photo = getattr(msg, "photo", None)
    if photo:
        return photo[-1].file_id
    for attr in ("document", "video"):                   # фолбэк по факту
        obj = getattr(msg, attr, None)
        if obj is not None:
            return obj.file_id
    return None


async def _recreate_forum_topic(bot: Bot, conn, thread: dict) -> int | None:
    """Топик треда удалён владельцем → создать НОВЫЙ, перезаписать forum_thread_id
    и заново запостить шапку. Возвращает новый forum_thread_id или None. Так бот
    самовосстанавливается, если топик снесли вручную (иначе сообщения клиента
    молча терялись с 'message thread not found')."""
    name = thread.get("title") or "Клиент"
    title = ss.topic_title(thread["id"], name)
    topic = await _safe_call(bot.create_forum_topic,
                             config.SUPPORT_FORUM_CHAT_ID, name=title)
    if topic is None:
        log.error("support: пересоздание топика не удалось (thread=%s)", thread["id"])
        return None
    await ss.set_forum_topic(conn, thread["id"], topic.message_thread_id, title)
    thread["forum_thread_id"] = topic.message_thread_id
    # Пересоздание = старый топик кто-то удалил (бот сам топики форума НЕ трёт).
    # Логируем, чтобы при повторяющихся пропажах было видно частоту/тикеты
    # («кто удаляет топики» — grep 'топик пересоздан').
    log.warning("support: топик пересоздан (тикет #%s, старый удалён) → new_ftid=%s",
                thread["id"], topic.message_thread_id)
    if thread.get("tg_user_id"):
        profile = await ss.profile_by_tg(conn, thread["tg_user_id"]) or {}
        header = ss.thread_header({
            "name": name, "username": profile.get("username"),
            "tg_user_id": thread["tg_user_id"],
            "user_short": profile.get("user_short"), "balance": profile.get("balance"),
        })
    else:
        header = ss.web_intro_header(name)
    await _post_to_topic(bot, topic.message_thread_id, header)
    return topic.message_thread_id


async def _deliver_client_to_forum(bot: Bot, conn, thread: dict, *, text: str | None = None,
                                   file_id: str | None = None, file_type: str | None = None,
                                   caption: str = "", raw: bytes | None = None,
                                   filename: str = ""):
    """Пост сообщения/медиа клиента в топик форума с САМО-ВОССТАНОВЛЕНИЕМ: если топик
    удалён ('message thread not found') — пересоздать его и повторить. `raw` — байты
    веб-аплоада (у бота ещё нет file_id). Возвращает Message|None (из него — file_id)."""
    recreated = False
    for _ in range(3):
        ftid = thread.get("forum_thread_id")
        if not ftid:
            ftid = await _recreate_forum_topic(bot, conn, thread)
            recreated = True
            if not ftid:
                return None
        try:
            if raw is not None or file_id:
                kw = {"message_thread_id": int(ftid)}
                if caption:
                    kw["caption"] = caption[:1024]
                payload = BufferedInputFile(raw, filename=filename or "file") \
                    if raw is not None else file_id
                meth = (bot.send_document if file_type == "document"
                        else bot.send_video if file_type == "video"
                        else bot.send_photo)
                return await meth(config.SUPPORT_FORUM_CHAT_ID, payload, **kw)
            return await bot.send_message(config.SUPPORT_FORUM_CHAT_ID, text or "",
                                          message_thread_id=int(ftid), parse_mode="HTML")
        except TelegramRetryAfter as e:
            await asyncio.sleep(int(e.retry_after) + 1)
        except TelegramBadRequest as e:
            if not recreated and ss.is_topic_deleted_error(e):
                thread["forum_thread_id"] = None             # следующий виток пересоздаст
                continue
            log.warning("support forum deliver soft-fail: %s", e)
            return None
        except Exception as e:                               # noqa: BLE001
            log.warning("support forum deliver error: %s", e)
            return None
    return None


async def _backfill_forum_from_journal(bot: Bot, conn, thread: dict, ftid: int,
                                       *, limit: int = 1000) -> int:
    """Доусылка переписки треда в топик архив-форума ИЗ durable-журнала БД.
    Источник правды — support_messages (его видят оператор и ЛК-клиент), поэтому
    даже если архив опустел (авто-удаление Telegram, ручная чистка, промах реле) —
    восстанавливаем. Текст — с префиксом роли, медиа — по file_id. Возвращает число
    запощенных сообщений. Между постами лёгкий троттл (анти-флуд Telegram)."""
    msgs = await ss.thread_journal(conn, thread["id"], limit)
    posted = 0
    for m in msgs:
        fid = m.get("file_id")
        if fid:
            await _send_media(bot, config.SUPPORT_FORUM_CHAT_ID, fid, m.get("file_type"),
                              caption=ss.forum_archive_caption(m),
                              message_thread_id=int(ftid))
        else:
            line = ss.forum_archive_line(m, limit=config.SUPPORT_MSG_MAX_LEN)
            if not line.strip():
                continue
            await _post_to_topic(bot, int(ftid), line)
        posted += 1
        await asyncio.sleep(0.05)
    return posted


async def _sync_forum_topic(message, text: str) -> None:
    """Владелец: `/sync` в топике тикета → заново выкладывает ВСЮ переписку из
    журнала БД в этот топик. Для восстановления архива, если сообщения пропали
    (напр. включено «Автоудаление сообщений» в настройках форума — тогда сначала
    выключи его, иначе восстановленное снова удалится). Источник — support_messages."""
    topic_id = message.message_thread_id
    if not topic_id:
        await _safe_call(message.reply,
                         "Запустите /sync внутри топика нужного тикета.")
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        thread = await ss.thread_by_forum_topic(
            conn, config.SUPPORT_FORUM_CHAT_ID, int(topic_id))
        if thread is None:
            await _safe_call(message.reply,
                             "Тикет для этого топика не найден в БД.")
            return
        await _post_to_topic(message.bot, int(topic_id),
                             "📋 <i>Восстановление переписки из журнала…</i>")
        n = await _backfill_forum_from_journal(
            message.bot, conn, thread, int(topic_id))
    await _safe_call(message.reply,
                     f"Готово: восстановлено {n} сообщений из журнала.")


async def _open_thread(bot: Bot, conn, message) -> dict | None:
    """Создать тред + топик форума + «шапку». Возвращает строку треда или None."""
    tg_id = message.from_user.id
    profile = await ss.profile_by_tg(conn, tg_id)
    name = ss.display_name(message.from_user.first_name, message.from_user.username,
                           (profile or {}).get("user_short"), tg_id)
    try:
        thread = await ss.create_thread(
            conn, tg_user_id=tg_id, user_id=(profile or {}).get("user_id"),
            web_session=None, person_kind="tg",
            forum_chat_id=config.SUPPORT_FORUM_CHAT_ID, title=name,
        )
    except UniqueViolationError:
        # Гонка: параллельное сообщение уже создало открытый тред — берём его.
        return await ss.find_open_thread_by_tg(conn, tg_id)

    title = ss.topic_title(thread["id"], name)
    topic = await _safe_call(bot.create_forum_topic,
                             config.SUPPORT_FORUM_CHAT_ID, name=title)
    if topic is None:
        log.error("create_forum_topic fail (thread=%s) — закрываю пустой тред", thread["id"])
        await conn.execute("UPDATE support_threads SET status='closed' WHERE id=$1",
                           thread["id"])
        return None
    await ss.set_forum_topic(conn, thread["id"], topic.message_thread_id, title)
    thread["forum_thread_id"] = topic.message_thread_id
    await _post_to_topic(bot, topic.message_thread_id, ss.thread_header({
        "name": name, "username": message.from_user.username, "tg_user_id": tg_id,
        "user_short": (profile or {}).get("user_short"),
        "balance": (profile or {}).get("balance"),
    }))
    return thread


# ─────────────── Клиент (ЛС бота) ───────────────
@dp.message(CommandStart(), F.chat.type == "private")
async def on_start(message):
    await _safe_call(
        message.answer,
        f"👋 Это поддержка {project_settings.brand()}. Опишите ваш вопрос одним сообщением — "
        "ответ придёт сюда же.",
    )
    # Клиент открыл/разблокировал бот поддержки → он видит чат (сброс анти-спама
    # нуджей «вам ответили»), если у него есть открытый тред.
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        th = await ss.find_open_thread_by_tg(conn, message.from_user.id)
        if th:
            await _stamp_read(conn, th["id"])


@dp.message(F.chat.type == "private")
async def on_client_message(message):
    tg_id = message.from_user.id
    res = await ratelimit.check("support_tg_msg", subject=str(tg_id))
    if not res.allowed:
        await _safe_call(message.answer,
                         f"Слишком часто — подождите {res.retry_after}с и повторите.")
        return
    text = message.text or message.caption
    file_id, file_type, media_text = ss.media_of(message)
    if not text and not file_id:
        await _safe_call(message.answer,
                         "Пришлите текст, скриншот или файл — опишите вопрос.")
        return
    display = media_text if file_id else text     # что кладём в журнал/веб
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        thread = await ss.find_open_thread_by_tg(conn, tg_id)
        if thread is None:
            thread = await _open_thread(bot=message.bot, conn=conn, message=message)
        if thread is None:                         # создать тред/топик не удалось
            await _safe_call(message.answer,
                             "Не удалось открыть обращение. Попробуйте позже.")
            return
        await _stamp_read(conn, thread["id"])      # клиент пишет = вовлечён → сброс нуджей
        # forum_thread_id может быть устаревшим (владелец удалил топик) или NULL —
        # _deliver_client_to_forum пересоздаст топик на лету.
        if file_id:                                # фото/файл → в топик форума как медиа
            sent = await _deliver_client_to_forum(
                message.bot, conn, thread, file_id=file_id, file_type=file_type,
                caption=media_text)
        else:
            sent = await _deliver_client_to_forum(
                message.bot, conn, thread,
                text=ss.safe_tg_text(text, limit=config.SUPPORT_MSG_MAX_LEN))
        if sent is not None:
            await ss.touch_thread(conn, thread["id"])
            await _after_client_msg(message.bot, conn, thread, display,
                                    channel="tg", already_stored=False,
                                    file_id=file_id, file_type=file_type)


async def _after_client_msg(bot: Bot, conn, thread: dict, text: str, *,
                            channel: str, already_stored: bool,
                            file_id: str | None = None,
                            file_type: str | None = None) -> None:
    """Общий хвост обработки СООБЩЕНИЯ КЛИЕНТА (из TG или из веба): журнал + SSE-
    синк ЛК-виджета + (Ф3) маршрутизация в сессию/оператору. Форум владельца уже
    получил сообщение у вызывающего (архив). `already_stored` — веб-сообщение уже
    записал /api/support/message (не дублируем). file_id/file_type — вложение."""
    wtext = ss.web_message_cap(text, limit=config.SUPPORT_MSG_MAX_LEN)
    web_cap = ss.reply_targets(thread)["web"]
    # Журнал: под веб-историю (web-capable) и/или под реплей оператору (Ф3).
    rec = None
    if not already_stored and (config.SUPPORT_OPERATORS_ENABLED or web_cap):
        rec = await ss.append_message(conn, thread_id=thread["id"], direction="in",
                                      sender_role="client", channel=channel, text=wtext,
                                      file_id=file_id, file_type=file_type)
    # Живой синк ЛК-виджета: только TG→виджет (веб-сообщение уже видно в своём
    # виджете — эхо не нужно). Медиа из TG отрисуется в ЛК картинкой через прокси,
    # если есть id (журнал записан) — иначе текстовой меткой.
    if channel == "tg" and web_cap:
        ev_ft = file_type if rec else None
        await _publish_web_event(thread["id"], wtext, direction="in",
                                 sender_role="client",
                                 msg_id=(rec or {}).get("id"), file_type=ev_ft)
    # Операторы (Ф3): найти/создать сессию, задиспатчить или релейнуть оператору.
    if config.SUPPORT_OPERATORS_ENABLED:
        await _route_client_to_session(bot, conn, thread, wtext,
                                       file_id=file_id, file_type=file_type)


# ─────────────── Роутер групповых сообщений ───────────────
@dp.message(F.chat.type.in_({"supergroup", "group"}))
async def on_group_message(message):
    """Единая точка для сообщений в группах: форум ВЛАДЕЛЬЦА (архив + ответы +
    команды операторов) и ГРУППЫ ОПЕРАТОРОВ (Ф3). Один хендлер — чтобы не ловить
    команды раньше/позже по порядку регистрации."""
    if message.from_user is None or message.from_user.is_bot:
        return                                            # свои посты не зацикливаем
    if (message.forum_topic_created or message.forum_topic_edited
            or message.forum_topic_closed or message.forum_topic_reopened):
        return                                            # сервисные сообщения
    text = (message.text or message.caption or "").strip()
    if message.chat.id == config.SUPPORT_FORUM_CHAT_ID:
        if text.startswith("/sync"):                      # восстановить архив из журнала
            await _sync_forum_topic(message, text)
            return
        if config.SUPPORT_OPERATORS_ENABLED and text.startswith("/op"):
            await _owner_operator_command(message, text)
            return
        await _on_owner_forum_message(message, text)
        return
    if config.SUPPORT_OPERATORS_ENABLED:
        await _on_operator_group_message(message, text)


async def _on_owner_forum_message(message, text: str) -> None:
    """Ответ ВЛАДЕЛЬЦА/АДМИНА из топика форума-архива — уходит клиенту (TG/веб)."""
    thread_id = message.message_thread_id
    file_id, file_type, media_text = ss.media_of(message)
    if not thread_id or (not text and not file_id):
        return                                            # General / пусто
    caption = (message.caption or "").strip()             # подпись к медиа (без метки)
    jtext = media_text if file_id else text               # что кладём в журнал/веб
    up_name = getattr(getattr(message, "document", None), "file_name", None)
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        thread = await ss.thread_by_forum_topic(conn, message.chat.id, thread_id)
        if thread is None:
            return
        # Куда доставлять: TG-ЛС (есть tg_user_id) и/или веб (у треда есть
        # web-канал). Тред может быть ОБА (залогинен + привязан TG) — шлём в оба.
        targets = ss.reply_targets(thread)
        delivered = False
        tg_sent = False                                   # дошло ли клиенту в бот поддержки
        if targets["tg"]:
            if file_id:                                   # медиа → клиенту как есть
                sent = await _send_media(message.bot, int(thread["tg_user_id"]),
                                         file_id, file_type, caption=caption)
            else:
                # Если последнее сообщение клиента было из ВЕБА (в TG его не видно) —
                # добавляем префикс-подсказку, чтобы клиент понял контекст ответа.
                last_ch = await ss.last_inbound_channel(conn, thread["id"])
                tg_text = ss.tg_reply_with_context(
                    text, last_ch, config.SUPPORT_TG_WEB_REPLY_PREFIX, limit=_TG_LIMIT)
                sent = await _safe_call(message.bot.send_message,
                                        int(thread["tg_user_id"]), tg_text)
            tg_sent = sent is not None
            delivered = delivered or tg_sent
        if targets["web"]:
            # Веб-доставка = запись в журнал (история виджета) + публикация в SSE.
            # Считается доставленной даже при закрытой вкладке: клиент заберёт
            # из истории при возврате (web_session). Медиа в вебе пока — текстовая
            # метка (аплоад файлов в виджет отложен), file_id/file_type в журнале.
            wtext = ss.web_message_cap(jtext, limit=config.SUPPORT_MSG_MAX_LEN)
            rec = await ss.append_message(conn, thread_id=thread["id"], direction="out",
                                          sender_role="owner", channel="web", text=wtext,
                                          file_id=file_id, file_type=file_type,
                                          file_name=up_name)
            await _publish_web_event(thread["id"], wtext, direction="out",
                                     sender_role="owner", msg_id=rec["id"],
                                     file_type=file_type, file_name=up_name)
            delivered = True
        if not delivered:
            await _post_to_topic(
                message.bot, thread_id,
                "⚠️ Не удалось доставить клиенту (возможно, заблокировал бота).")
        else:
            await ss.touch_thread(conn, thread["id"])
        await _notify_client_new_reply(message.bot, conn, thread, tg_delivered=tg_sent)


# ─────────────── Веб-livechat реле (Ф2) ───────────────
async def _publish_web_event(thread_id: int, text: str, *, direction: str,
                             sender_role: str, msg_id: int | None = None,
                             file_type: str | None = None,
                             file_name: str | None = None) -> None:
    """Событие → SSE веб-клиента (support.web_reply:<thread>; sihaweb стримит).
    direction/sender_role задают, как виджет отрисует: `out`/`owner` — ответ
    владельца (слева), `in`/`client` — зеркало своего же TG-сообщения (справа).
    msg_id/file_type/file_name — для рендера вложения через /api/support/file/<id>.
    Форма payload = как message_public."""
    try:
        r = await redis_store.get_redis()
        data = {
            "direction": direction, "sender_role": sender_role, "text": text or "",
            "created_at": utc_now().isoformat(),
        }
        if file_type:
            data["id"] = msg_id
            data["file_type"] = file_type
            data["file_name"] = file_name
        payload = json.dumps(data, ensure_ascii=False)
        await r.publish(ss.web_reply_channel(thread_id), payload)
    except Exception as e:                                   # noqa: BLE001
        log.warning("support publish web event fail (thread=%s): %s", thread_id, e)


async def _ensure_web_topic(bot: Bot, conn, thread: dict, header: str) -> int | None:
    """Лениво создать топик форума для веб-треда (если ещё нет). Возвращает
    forum_thread_id или None. Обработка support.to_forum последовательная
    (pubsub_listen_forever), поэтому гонки создания топика нет."""
    if thread.get("forum_thread_id"):
        return thread["forum_thread_id"]
    name = thread.get("title") or "Клиент"
    title = ss.topic_title(thread["id"], name)
    topic = await _safe_call(bot.create_forum_topic,
                             config.SUPPORT_FORUM_CHAT_ID, name=title)
    if topic is None:
        log.error("web create_forum_topic fail (thread=%s)", thread["id"])
        return None
    await ss.set_forum_topic(conn, thread["id"], topic.message_thread_id, title)
    await _post_to_topic(bot, topic.message_thread_id,
                         header or ss.web_intro_header(name))
    return topic.message_thread_id


async def _handle_to_forum(bot: Bot, raw: dict) -> None:
    """web → форум: клиент написал/загрузил файл из виджета. Создаём топик (если
    первый раз) и постим текст/вложение в топик владельца."""
    try:
        data = json.loads(raw.get("data") or "{}")
    except (ValueError, TypeError):
        return
    thread_id = data.get("thread_id")
    if not thread_id:
        return
    header = data.get("header") or ""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        thread = await ss.thread_by_id(conn, int(thread_id))
        if thread is None:
            return
        ftid = await _ensure_web_topic(bot, conn, thread, header)
        if not ftid:
            return
        thread["forum_thread_id"] = ftid                 # dict мог быть до создания топика
        if data.get("kind") == "upload":
            await _handle_web_upload(bot, conn, thread, data)
            return
        if data.get("kind") == "note":                   # служебная заметка владельцу
            note = ss.safe_tg_text(data.get("text") or "",   # БЕЗ эха клиенту/роутинга
                                   limit=config.SUPPORT_MSG_MAX_LEN)
            if note:
                await _post_to_topic(bot, ftid, "<i>" + note + "</i>")
            return
        text = data.get("text") or ""
        if text:
            # resilient: пересоздаст топик, если владелец удалил его.
            await _deliver_client_to_forum(
                bot, conn, thread,
                text=ss.safe_tg_text(text, limit=config.SUPPORT_MSG_MAX_LEN))
            # Веб-сообщение уже записал /api/support/message (already_stored=True),
            # здесь — маршрутизация в сессию/оператору (Ф3) без дублей в журнале.
            await _after_client_msg(bot, conn, thread, text,
                                    channel="web", already_stored=True)


async def _handle_web_upload(bot: Bot, conn, thread: dict, data: dict) -> None:
    """Веб-аплоад: читаем байты из Redis (base64), шлём в форум владельца, получаем
    file_id → проставляем сообщению → маршрутизируем оператору (Ф3). Байты у нас не
    храним (DEL ключа). Журнал сообщения уже создал /api/support/upload."""
    msg_id = data.get("msg_id")
    if not msg_id:
        return
    file_type = data.get("file_type")
    file_name = data.get("file_name") or ""
    label = data.get("label") or ss.web_upload_label(file_type or "document", file_name)
    key = ss.upload_blob_key(int(msg_id))
    try:
        r = await redis_store.get_redis()
        b64 = await r.get(key)
    except Exception as e:                                   # noqa: BLE001
        log.warning("support upload: redis get fail (msg=%s): %s", msg_id, e)
        return
    if not b64:
        log.warning("support upload: байты не найдены/протухли (msg=%s)", msg_id)
        return
    try:
        rawbytes = base64.b64decode(b64)
    except Exception as e:                                   # noqa: BLE001
        log.warning("support upload: base64 decode fail (msg=%s): %s", msg_id, e)
        return
    sent = await _deliver_client_to_forum(
        bot, conn, thread, raw=rawbytes, file_type=file_type, filename=file_name,
        caption=label)
    if sent is None:
        # Транзиентный сбой (часто — флуд-контроль Telegram на ДВА медиа подряд) →
        # ещё одна попытка после паузы. Ключ НЕ удаляли, байты ещё у нас. Без ретрая
        # второе фото терялось: file_id не проставлялся → на reload битая картинка
        # (баг окт-2026 «отправил 2 фото, дошло одно»).
        await asyncio.sleep(2)
        sent = await _deliver_client_to_forum(
            bot, conn, thread, raw=rawbytes, file_type=file_type, filename=file_name,
            caption=label)
    if sent is None:
        # Не удалили ключ — байты доживут до TTL (вдруг пригодятся для /sync).
        log.warning("support upload: отправка в форум не удалась после ретрая (msg=%s)", msg_id)
        return
    try:
        await r.delete(key)                                 # отправлено — байты больше не нужны
    except Exception:                                       # noqa: BLE001
        pass
    file_id = _file_id_of_sent(sent, file_type)
    if file_id:
        await ss.set_message_file(conn, int(msg_id), file_id, file_type)
    # Маршрутизация оператору (Ф3): журнал уже есть (already_stored=True), медиа
    # отдаём оператору по полученному file_id.
    await _after_client_msg(bot, conn, thread, label, channel="web",
                            already_stored=True, file_id=file_id, file_type=file_type)


# ═══════════════ Операторы (Ф3) ═══════════════
async def _post_to_operator_topic(bot: Bot, group_chat_id: int, topic_id: int,
                                  text: str):
    """Пост в топик сессии в ГРУППЕ оператора (plain — без parse_mode: текст
    клиента показываем как есть, без риска HTML-инъекции)."""
    return await _safe_call(bot.send_message, int(group_chat_id), text[:_TG_LIMIT],
                            message_thread_id=int(topic_id))


async def _profile_for_thread(conn, thread: dict) -> dict:
    if thread.get("tg_user_id"):
        return await ss.profile_by_tg(conn, thread["tg_user_id"]) or {}
    if thread.get("user_id"):
        return await ss.profile_by_user_id(conn, thread["user_id"]) or {}
    return {}


async def _delete_session_topic(bot: Bot, conn, session: dict) -> None:
    """Удалить топик сессии в группе оператора (= «скрыть» при закрытии/протухании)."""
    if session.get("operator_id") and session.get("operator_topic_id"):
        op = await ss.operator_by_tg(conn, session["operator_id"])
        if op and op.get("group_chat_id"):
            await _safe_call(bot.delete_forum_topic, int(op["group_chat_id"]),
                             int(session["operator_topic_id"]))


async def _dispatch_session(bot: Bot, conn, thread: dict | None, session: dict) -> int:
    """Разослать «Принять заявку #N» свободным операторам: до эскалации — FIRST_K
    отдохнувшим, после ESCALATE_MIN мин — всем свободным. Нет свободных → пинг
    владельцу в топик треда. Возвращает число отправленных."""
    free = await ss.free_operators(conn)
    now = utc_now()
    opened = session.get("opened_at") or now
    try:
        elapsed_min = (now - opened).total_seconds() / 60.0
    except Exception:                                        # noqa: BLE001
        elapsed_min = 0.0
    targets = ss.pick_dispatch_targets(
        free, first_k=config.SUPPORT_DISPATCH_FIRST_K, elapsed_min=elapsed_min,
        escalate_after_min=config.SUPPORT_DISPATCH_ESCALATE_MIN)
    if not targets:
        if thread and thread.get("forum_thread_id"):
            await _post_to_topic(bot, thread["forum_thread_id"],
                f"⏳ Заявка #{session['id']}: нет свободных операторов — в очереди.")
        return 0
    group_by = {op["tg_user_id"]: op.get("group_chat_id") for op in free}
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=f"✅ Принять заявку #{session['id']}",
        callback_data=f"sup:accept:{session['id']}")]])
    n = 0
    for op_id in targets:
        gid = group_by.get(op_id)
        if not gid:
            continue
        r = await _safe_call(bot.send_message, int(gid),
                             f"🆕 Новая заявка #{session['id']} в поддержке.",
                             reply_markup=kb)
        if r is not None:
            n += 1
    if n:
        await ss.mark_session_dispatched(conn, session["id"])
    return n


async def _route_client_to_session(bot: Bot, conn, thread: dict, wtext: str, *,
                                   file_id: str | None = None,
                                   file_type: str | None = None) -> None:
    """Сообщение клиента → сессия: создать новую (нет открытой / протухла) и
    задиспатчить, либо релейнуть в топик назначенного оператора. file_id/file_type —
    вложение: в активную сессию отдаём медиа оператору как есть (file_id)."""
    now = utc_now()
    open_sess = await ss.open_session_for_thread(conn, thread["id"])
    if ss.should_start_new_session(open_sess, now, config.SUPPORT_SESSION_GAP_HOURS):
        if open_sess:                                        # протухла — закрыть/скрыть
            await ss.close_session(conn, open_sess["id"], "stale")
            await _delete_session_topic(bot, conn, open_sess)
        session = await ss.create_session(conn, thread["id"])
        await _dispatch_session(bot, conn, thread, session)
        return
    session = open_sess
    await ss.mark_client_msg(conn, session["id"])
    if session.get("status") == "assigned" and session.get("operator_topic_id") \
            and session.get("operator_id"):
        op = await ss.operator_by_tg(conn, session["operator_id"])
        if op and op.get("group_chat_id"):
            if file_id:
                await _send_media(bot, op["group_chat_id"], file_id, file_type,
                                  caption=f"Клиент: {wtext}",
                                  message_thread_id=session["operator_topic_id"])
            else:
                await _post_to_operator_topic(bot, op["group_chat_id"],
                                              session["operator_topic_id"], f"Клиент: {wtext}")


# ─────────────── Команды владельца (в форуме) ───────────────
async def _owner_operator_command(message, text: str) -> None:
    parts = text.split()
    cmd = parts[0].lower()
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        if cmd == "/op_list":
            ops = await ss.list_operators(conn)
            if not ops:
                await _safe_call(message.reply,
                                 "Операторов нет. Добавить: /op_add <tg_id> [имя]")
                return
            lines = []
            for o in ops:
                st = "✅" if o.get("active") else "⛔"
                grp = "группа ✓" if o.get("group_chat_id") else "нет /register"
                lines.append(f"{st} {o.get('name') or o['tg_user_id']} · id "
                             f"{o['tg_user_id']} · {o.get('role')} · {grp}")
            await _safe_call(message.reply, "Операторы:\n" + "\n".join(lines))
            return
        if cmd == "/op_add":
            if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
                await _safe_call(message.reply, "Формат: /op_add <tg_id> [имя]")
                return
            tg_id = int(parts[1])
            name = " ".join(parts[2:]).strip() or f"Оператор {tg_id}"
            await ss.upsert_operator(conn, tg_user_id=tg_id, name=name, role="operator")
            await _safe_call(message.reply,
                f"✅ Оператор {name} (id {tg_id}) добавлен.\nПусть создаст СВОЮ "
                "группу-форум (Темы ON), добавит этого бота админом с правом "
                "«Управление темами» и напишет там /register.")
            return
        if cmd == "/op_del":
            if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
                await _safe_call(message.reply, "Формат: /op_del <tg_id>")
                return
            await ss.set_operator_active(conn, int(parts[1]), False)
            await _safe_call(message.reply, f"⛔ Оператор id {parts[1]} деактивирован.")
            return
    await _safe_call(message.reply,
                     "Команды: /op_list · /op_add <tg_id> [имя] · /op_del <tg_id>")


# ─────────────── Группа оператора ───────────────
async def _operator_register(message) -> None:
    sender = message.from_user.id
    if not getattr(message.chat, "is_forum", False):
        await _safe_call(message.reply,
            "Эта группа должна быть ФОРУМОМ (включите «Темы» в настройках), а бот — "
            "админом с правом «Управление темами».")
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        op = await ss.operator_by_tg(conn, sender)
        if op is None or op.get("role") != "operator" or not op.get("active"):
            await _safe_call(message.reply,
                "Вы не оператор поддержки. Пусть владелец добавит вас: "
                "/op_add <ваш tg_id> в форуме поддержки.")
            return
        await ss.set_operator_group(conn, sender, message.chat.id)
    await _safe_call(message.reply,
                     "✅ Группа привязана. Сюда будут приходить заявки — жмите «Принять».")


# ─────────── Нудж клиенту: «вам ответили» / «обращение закрыто» ───────────
_SUP_REPLY_TG = ("📩 <b>Вам ответили в поддержке {brand_name}</b>\n\n"
                 "Откройте чат поддержки, чтобы прочитать ответ 👇")
_SUP_CLOSED_TG = ("✅ <b>Ваше обращение в поддержку закрыто</b>\n\n"
                  "Если вопрос остался — просто напишите снова.")
_SUP_INAPP_TITLE = "Поддержка"
_SUP_REPLY_INAPP_BODY = "Вам ответили в чате поддержки."
_SUP_CLOSED_INAPP_BODY = "Ваше обращение закрыто. Если вопрос остался — напишите снова."


def _support_open_kb() -> dict | None:
    """Inline-кнопка «Открыть поддержку» → бот поддержки (SUPPORT_URL)."""
    url = (config.SUPPORT_URL or "").strip()
    if not url:
        return None
    return {"inline_keyboard": [[{"text": "📩 Открыть поддержку", "url": url}]]}


async def _drop_inapp(conn, notif_id: int | None) -> None:
    """Погасить колокольчик-нудж «вам ответили» (клиент открыл чат → прочитал)."""
    if not notif_id:
        return
    try:
        await notifications_store.delete(conn, int(notif_id))
    except Exception as e:                           # noqa: BLE001
        log.warning("support drop inapp %s: %s", notif_id, e)


async def _stamp_read(conn, thread_id: int) -> None:
    """Клиент прочитал/открыл чат → сброс анти-спама нуджей + гасим колокольчик."""
    try:
        nid = await ss.stamp_client_read(conn, int(thread_id))
        await _drop_inapp(conn, nid)
    except Exception as e:                           # noqa: BLE001
        log.warning("support stamp read thread=%s: %s", thread_id, e)


async def _notify_client_new_reply(bot: Bot, conn, thread: dict, *,
                                   tg_delivered: bool) -> None:
    """Нудж клиенту о НОВОМ ответе — НЕ дублирует саму доставку. Срабатывают, когда
    ответ НЕ ушёл клиенту в бот поддержки (`tg_delivered=False`: веб-тред ИЛИ бот
    поддержки не запущен/заблокирован). Part 1 (ВПН-бот) — для ЛЮБОГО зарегистрированного
    юзера с привязанным ТГ (`notify_user` сам резолвит `users.tg_id`; веб-клиент с
    привязанным ТГ ТОЖЕ получает нудж в основной бот — не только TG-origin тред).
    Part 2 (колокольчик ЛК → браузер-тост) — для веб-капабельного залогиненного.
    Если ответ доставлен в бот поддержки (`tg_delivered=True`) — ни того, ни другого
    (клиент уже видит в боте поддержки, без дублей). Анти-спам — один нудж на период
    непрочитанного (`ss.should_nudge`, re-arm при чтении чата / новом сообщении в бот)."""
    if not config.SUPPORT_REPLY_NUDGE_ENABLED:
        return
    uid = thread.get("user_id")
    if not uid:
        return                          # незареган → ни ЛК, ни ВПН-бота у него нет
    if tg_delivered:
        return                          # уже доставлено в бот поддержки → без дублей
    read_at = thread.get("client_last_read_at")
    # Part 2 — колокольчик (браузер-тост в ЛК).
    if ss.should_nudge(last_nudge_at=thread.get("web_nudge_at"), client_read_at=read_at):
        try:
            nid = await notifications_store.create(
                conn, kind="personal", title=_SUP_INAPP_TITLE,
                body=_SUP_REPLY_INAPP_BODY, target_user_id=int(uid),
                created_by="system",
                expires_at=utc_now() + timedelta(days=config.NOTIFY_INAPP_TTL_DAYS))
            await ss.mark_web_nudge(conn, thread["id"], nid)
        except Exception as e:                       # noqa: BLE001 — колокольчик не критичен
            log.warning("support web-nudge fail thread=%s: %s", thread["id"], e)
    # Part 1 — ВПН-бот (основной sihabot): для любого зарегистрированного с ТГ.
    try:
        last_other = await notif.last_push_at(conn, int(uid))
        if ss.should_nudge(last_nudge_at=thread.get("tg_nudge_at"),
                           client_read_at=read_at, last_other_at=last_other):
            res = await notif.notify_user(
                int(uid), "support_reply", ref_key=f"supreply:{thread['id']}",
                tg_text=project_settings.expand(_SUP_REPLY_TG), tg_reply_markup=_support_open_kb(), force=True)
            if res.get("status") == "ok":
                await ss.mark_tg_nudge(conn, thread["id"])
    except Exception as e:                           # noqa: BLE001
        log.warning("support tg-nudge fail thread=%s: %s", thread["id"], e)


async def _notify_client_closed(bot: Bot, conn, thread: dict, reason: str) -> None:
    """Уведомить клиента, что обращение закрыто (оператором / по тайм-ауту 12ч).
    Пытаемся прямо в бот поддержки; если не доставили и привязан ТГ — в ВПН-бот +
    колокольчик; веб-виджету — системное сообщение по SSE (видно в открытом чате)."""
    if not config.SUPPORT_REPLY_NUDGE_ENABLED:
        return
    tg_ok = False
    if thread.get("tg_user_id"):
        # _SUP_CLOSED_TG — HTML-шаблон (<b>): у бота поддержки НЕТ дефолтного
        # parse_mode, поэтому без явного parse_mode="HTML" клиент увидел бы сырые
        # теги. Те же строки через ВПН-бот (notify_personal) и так идут HTML.
        sent = await _safe_call(bot.send_message, int(thread["tg_user_id"]),
                                _SUP_CLOSED_TG, parse_mode="HTML")
        tg_ok = sent is not None
    if thread.get("web_session") or thread.get("user_id"):
        await _publish_web_event(thread["id"], _SUP_CLOSED_INAPP_BODY,
                                 direction="out", sender_role="system")
    uid = thread.get("user_id")
    if uid and not tg_ok:                            # бот поддержки не доставил → ВПН-бот + ЛК
        try:
            await notif.notify_personal(
                int(uid), kind="support_closed",
                ref_key=f"supclosed:{thread['id']}:{reason}",
                title=_SUP_INAPP_TITLE, body=_SUP_CLOSED_INAPP_BODY,
                inapp_dedup_key=f"supclosed:{thread['id']}",
                tg_text=_SUP_CLOSED_TG, tg_reply_markup=_support_open_kb())
        except Exception as e:                       # noqa: BLE001
            log.warning("support closed-nudge fail thread=%s: %s", thread["id"], e)


async def _operator_reply(bot: Bot, message, conn, session: dict, op: dict,
                          text: str) -> None:
    """Сообщение оператора в топике сессии → клиенту (TG/веб) + зеркало в форум.
    Фото/файл оператора пересылаем клиенту по file_id (и зеркалим в архив)."""
    thread = await ss.thread_by_id(conn, session["thread_id"])
    if thread is None:
        return
    file_id, file_type, media_text = ss.media_of(message)
    caption = (message.caption or "").strip()                # подпись к медиа (без метки)
    jtext = media_text if file_id else text                  # что кладём в журнал/веб
    up_name = getattr(getattr(message, "document", None), "file_name", None)
    targets = ss.reply_targets(thread)
    wtext = ss.web_message_cap(jtext, limit=config.SUPPORT_MSG_MAX_LEN)
    delivered = False
    tg_sent = False                                          # дошло ли клиенту в бот поддержки
    if targets["tg"]:
        if file_id:                                          # медиа → клиенту как есть
            sent = await _send_media(bot, int(thread["tg_user_id"]), file_id,
                                     file_type, caption=caption)
        else:
            last_ch = await ss.last_inbound_channel(conn, thread["id"])
            tg_text = ss.tg_reply_with_context(text, last_ch,
                config.SUPPORT_TG_WEB_REPLY_PREFIX, limit=_TG_LIMIT)
            sent = await _safe_call(bot.send_message, int(thread["tg_user_id"]), tg_text)
        tg_sent = sent is not None
        delivered = delivered or tg_sent
    ch = "web" if targets["web"] else "tg"
    rec = await ss.append_message(conn, thread_id=thread["id"], direction="out",
                                  sender_role="operator", channel=ch, text=wtext,
                                  file_id=file_id, file_type=file_type, file_name=up_name)
    if targets["web"]:
        await _publish_web_event(thread["id"], wtext, direction="out",
                                 sender_role="operator", msg_id=rec["id"],
                                 file_type=file_type, file_name=up_name)
        delivered = True
    if thread.get("forum_thread_id"):                        # зеркало в архив владельца
        mark = ss.delivery_mark(delivered)                   # дошло ли клиенту (видно владельцу)
        if file_id:
            await _send_media(bot, config.SUPPORT_FORUM_CHAT_ID, file_id, file_type,
                              caption=("👤 Оператор: " + media_text + "\n" + mark)[:1024],
                              message_thread_id=thread["forum_thread_id"])
        else:
            await _post_to_topic(bot, thread["forum_thread_id"],
                "👤 <i>Оператор:</i> "
                + ss.safe_tg_text(text, limit=config.SUPPORT_MSG_MAX_LEN)
                + "\n<i>" + mark + "</i>")
    await ss.mark_operator_reply(conn, session["id"])
    await ss.touch_operator(conn, op["tg_user_id"])
    await ss.touch_thread(conn, thread["id"])
    await _notify_client_new_reply(bot, conn, thread, tg_delivered=tg_sent)
    if not delivered:
        await _safe_call(message.reply, "⚠️ Не удалось доставить клиенту.")


async def _on_operator_group_message(message, text: str) -> None:
    if text.startswith("/register"):
        await _operator_register(message)
        return
    topic_id = message.message_thread_id
    file_id, _ft, _mt = ss.media_of(message)   # для гейта; _operator_reply сам резолвит медиа
    if not topic_id or (not text and not file_id):
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        op = await ss.operator_by_group(conn, message.chat.id)
        if op is None or not op.get("active"):
            return
        session = await ss.session_by_operator_topic(conn, op["tg_user_id"], topic_id)
        if session is None:
            return                                           # не топик активной сессии
        if text.lower().startswith("/close"):
            await _close_session_action(message.bot, conn, session, "operator")
            await _safe_call(message.reply, "✅ Сессия закрыта.")
            return
        await _operator_reply(message.bot, message, conn, session, op, text)


async def _close_session_action(bot: Bot, conn, session: dict, reason: str) -> None:
    closed = await ss.close_session(conn, session["id"], reason)
    if closed is None:
        return
    await _delete_session_topic(bot, conn, session)
    thread = await ss.thread_by_id(conn, session["thread_id"])
    if thread:                                       # уведомить клиента о закрытии
        await _notify_client_closed(bot, conn, thread, reason)


# ─────────────── Callback: принять / закрыть ───────────────
@dp.callback_query(F.data.startswith("sup:"))
async def on_callback(callback):
    parts = (callback.data or "").split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await _safe_call(callback.answer)
        return
    action, session_id = parts[1], int(parts[2])
    if not config.SUPPORT_OPERATORS_ENABLED:
        await _safe_call(callback.answer)
        return
    if action == "accept":
        await _on_accept(callback, session_id)
    elif action == "close":
        await _on_close(callback, session_id)
    else:
        await _safe_call(callback.answer)


async def _on_accept(callback, session_id: int) -> None:
    clicker = callback.from_user.id
    bot = callback.bot
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        op = await ss.operator_by_tg(conn, clicker)
        if op is None or not op.get("active") or op.get("role") != "operator":
            await _safe_call(callback.answer, "Вы не оператор.", show_alert=True)
            return
        if not op.get("group_chat_id"):
            await _safe_call(callback.answer, "Сначала /register в вашей группе.",
                             show_alert=True)
            return
        cnt = await ss.operator_active_count(conn, clicker)
        if not ss.has_free_slot(cnt, op.get("max_slots")
                                or config.SUPPORT_OPERATOR_MAX_SLOTS):
            await _safe_call(callback.answer, "У вас заняты все слоты.", show_alert=True)
            return
        session = await ss.claim_session(conn, session_id, clicker)
        if session is None:
            await _safe_call(callback.answer, "Уже взято другим оператором.",
                             show_alert=True)
            await _safe_call(callback.message.edit_text,
                             f"⛔ Заявка #{session_id} уже взята.")
            return
        topic = await _safe_call(bot.create_forum_topic, int(op["group_chat_id"]),
                                 name=ss.session_topic_title(session_id))
        if topic is None:                                    # откат claim → в очередь
            await conn.execute(
                "UPDATE support_sessions SET operator_id=NULL, status='unassigned', "
                "assigned_at=NULL WHERE id=$1", session_id)
            await _safe_call(callback.answer,
                "Не удалось открыть топик. Группа — форум? Бот — админ с «Управление "
                "темами»?", show_alert=True)
            return
        await ss.set_session_topic(conn, session_id, topic.message_thread_id)
        await ss.touch_operator(conn, clicker)
        thread = await ss.thread_by_id(conn, session["thread_id"])
        profile = await _profile_for_thread(conn, thread) if thread else {}
        await _safe_call(bot.send_message, int(op["group_chat_id"]),
            ss.thread_header_operator(
                {"user_short": profile.get("user_short"), "balance": profile.get("balance")},
                session_id=session_id),
            message_thread_id=topic.message_thread_id, parse_mode="HTML")
        if thread:                                           # реплей ТЕКУЩЕЙ сессии
            msgs = await ss.session_messages(conn, thread["id"], session["opened_at"])
            if msgs:                                         # включая сообщение, создавшее заявку
                await _post_to_operator_topic(bot, op["group_chat_id"],
                    topic.message_thread_id, "📨 Сообщения клиента по этой заявке:")
                for m in msgs:
                    who = "Клиент" if m.get("direction") == "in" else "Вы"
                    line = f"{who}: {m.get('text') or ''}"
                    if m.get("file_id"):                     # скриншот/файл → отдаём как медиа
                        await _send_media(bot, op["group_chat_id"], m["file_id"],
                            m.get("file_type"), caption=line,
                            message_thread_id=topic.message_thread_id)
                    else:
                        await _post_to_operator_topic(bot, op["group_chat_id"],
                            topic.message_thread_id, line)
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="🔒 Закрыть сессию", callback_data=f"sup:close:{session_id}")]])
        await _safe_call(bot.send_message, int(op["group_chat_id"]),
            "Отвечайте в этом топике. Завершите — «Закрыть сессию» или /close.",
            message_thread_id=topic.message_thread_id, reply_markup=kb)
    await _safe_call(callback.answer, "Принято ✅")
    await _safe_call(callback.message.edit_text, f"✅ Заявку #{session_id} взяли вы.")


async def _on_close(callback, session_id: int) -> None:
    bot = callback.bot
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        session = await ss.session_by_id(conn, session_id)
        if session is None or session.get("status") == "closed":
            await _safe_call(callback.answer, "Сессия уже закрыта.")
            return
        if session.get("operator_id") and callback.from_user.id != session["operator_id"]:
            actor = await ss.operator_by_tg(conn, callback.from_user.id)
            if actor is None or actor.get("role") not in ("owner", "admin"):
                await _safe_call(callback.answer, "Это не ваша сессия.", show_alert=True)
                return
        await _close_session_action(bot, conn, session, "operator")
    await _safe_call(callback.answer, "Сессия закрыта ✅")


# ─────────────── Sweep: авто-закрытие 12ч / очередь / ретеншн ───────────────
async def _sweep_once(bot: Bot) -> None:
    now = utc_now()
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        # 1. Авто-закрытие: оператор ответил последним, клиент молчит ≥ idle_hours.
        for s in await ss.sessions_to_autoclose(conn, config.SUPPORT_SESSION_IDLE_HOURS):
            await _close_session_action(bot, conn, s, "idle")
        # 2. Очередь: непринятые — повторная раздача не чаще раза в ESCALATE_MIN.
        for s in await ss.unassigned_sessions(conn):
            last = s.get("last_dispatch_at")
            due = (last is None
                   or (now - last).total_seconds() / 60.0
                   >= config.SUPPORT_DISPATCH_ESCALATE_MIN)
            if not due:
                continue
            thread = await ss.thread_by_id(conn, s["thread_id"])
            await _dispatch_session(bot, conn, thread, s)
        # 3. Ретеншн архива: удалить топик+закрыть тред старше TTL (0 = хранить вечно).
        #    ⚠️ ЕДИНСТВЕННОЕ место, где удаляются топики ГЛАВНОГО форума. Если топики
        #    пропадают «непонятно почему» — здесь, т.к. SUPPORT_ARCHIVE_TTL_DAYS>0.
        #    Дефолт 0 (вечно). Логируем КАЖДОЕ удаление, чтобы причина была видна.
        ttl = config.SUPPORT_ARCHIVE_TTL_DAYS
        if ttl and int(ttl) > 0:
            victims = await ss.threads_to_archive(conn, int(ttl))
            if victims:
                log.warning(
                    "support ретеншн: удаляю %d топик(ов) главного форума старше %d дн "
                    "(SUPPORT_ARCHIVE_TTL_DAYS); поставь 0, чтобы хранить вечно",
                    len(victims), int(ttl))
            for t in victims:
                await _safe_call(bot.delete_forum_topic, config.SUPPORT_FORUM_CHAT_ID,
                                 int(t["forum_thread_id"]))
                await conn.execute(
                    "UPDATE support_threads SET status='closed' WHERE id=$1", t["id"])


async def _sweep_loop(bot: Bot) -> None:
    interval = max(60, int(config.SUPPORT_SWEEP_INTERVAL_SEC))
    while True:
        await asyncio.sleep(interval)
        try:
            await _sweep_once(bot)
        except asyncio.CancelledError:
            raise
        except Exception as e:                               # noqa: BLE001
            log.warning("support sweep error: %s", e)


# ─────────────── Запуск ───────────────
async def main():
    if not config.SUPPORT_TG_ENABLED:
        log.warning("SUPPORT_TG_ENABLED=false — бот поддержки не запускается (гейт выката).")
        return
    token = (config.SUPPORT_BOT_TOKEN or "").strip()
    if not token:
        log.error("SUPPORT_BOT_TOKEN не задан (credstore) — не запускаюсь. "
                  "См. CLAUDE.md → «Добавить новый секрет в credstore».")
        return
    if not config.SUPPORT_FORUM_CHAT_ID:
        log.error("SUPPORT_FORUM_CHAT_ID=0 — форум поддержки не настроен, не запускаюсь.")
        return
    project_task = await project_settings.start(await db.get_pool())
    # Прокси-нода из пула + сторож переключения (см. bot/tg_session.py).
    from bot import tg_session
    bot = await tg_session.make_bot(token, kind="support")
    # Снять вебхук, если бот раньше работал через вебхук-сервис (напр. LivegramBot):
    # polling и webhook взаимоисключающи (getUpdates → 409 Conflict при активном
    # вебхуке). drop_pending_updates=False — НЕ терять сообщения клиентов, присланные
    # во время рестарта/переключения. No-op, если вебхука нет.
    await _safe_call(bot.delete_webhook, drop_pending_updates=False)
    log.info("Бот поддержки проекта запущен (форум=%s)", config.SUPPORT_FORUM_CHAT_ID)

    # Веб-livechat (Ф2): фоновая подписка на support.to_forum — постинг сообщений
    # из веб-виджета в топики форума. Запускается ПАРАЛЛЕЛЬНО polling'у; гейт
    # SUPPORT_WEB_ENABLED (без него веб-виджет не рендерится и реле не нужно).
    relay_task: asyncio.Task | None = None
    if config.SUPPORT_WEB_ENABLED:
        async def _on_to_forum(raw):
            await _handle_to_forum(bot, raw)
        relay_task = asyncio.create_task(redis_store.pubsub_listen_forever(
            ss.TO_FORUM_CHANNEL, _on_to_forum,
            name="support_to_forum", logger=log))
        log.info("Веб-реле поддержки активно (канал %s)", ss.TO_FORUM_CHANNEL)

    # Операторы (Ф3): фоновый sweep — авто-закрытие сессий 12ч, добор очереди,
    # ретеншн архива. ПАРАЛЛЕЛЬНО polling'у; гейт SUPPORT_OPERATORS_ENABLED.
    sweep_task: asyncio.Task | None = None
    if config.SUPPORT_OPERATORS_ENABLED:
        sweep_task = asyncio.create_task(_sweep_loop(bot))
        log.info("Операторы поддержки активны (sweep каждые %sс)",
                 config.SUPPORT_SWEEP_INTERVAL_SEC)

    try:
        await dp.start_polling(bot)
    finally:
        for _t in (relay_task, sweep_task):
            if _t is not None:
                _t.cancel()
                try:
                    await _t
                except asyncio.CancelledError:
                    pass
        project_task.cancel()
        await asyncio.gather(project_task,return_exceptions=True)
        await db.close_pool()


if __name__ == "__main__":
    configure_logging(level=logging.INFO)
    asyncio.run(main())
