"""Telegram-бот SihaVPN.

Тексты и кнопки берутся из БД (bot_messages, bot_buttons) и редактируются в
админ-панели. При недоступности БД — используются дефолты из bot_content.

Все начисления баланса выполняются в одной транзакции с записью в transactions.

Управление устройствами и баланс — через inline-кнопки и FSM (эпик D).
"""

import asyncio
import html as _html
import io
import logging
import secrets
from datetime import datetime
from urllib.parse import quote as _urlquote

import qrcode
from aiogram import Bot, Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand, BotCommandScopeChat, BotCommandScopeDefault,
    BufferedInputFile, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup,
    InputMediaAnimation, InputMediaPhoto,
    KeyboardButton, MenuButtonCommands, MenuButtonWebApp, ReplyKeyboardMarkup,
    WebAppInfo,
)

from bot import bot_content as bc

from core import config

from core import db

from core import app_links

from core import brand

from core import app_registry

from stores import bypass
from stores import bypass_settings
from stores import device_service
from stores import hwid_connections
from stores import trial_store
from stores import partner_store

import json
from core import metrics

from stores import payments

from core import redis_store

from stores import users_store

from core import utils

from prometheus_client import start_http_server

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("bot")


def _start_metrics_server() -> None:
    """Sprint 1.D.1: prometheus_client.start_http_server поднимает отдельный
    HTTP-сервер на отдельном потоке. На METRICS_BIND:METRICS_PORT_BOT
    (по умолчанию 127.0.0.1:9091) отдаёт /metrics — все Counter/Gauge
    из metrics.py + process-метрики (CPU/RAM/FD).

    VictoriaMetrics scrape (Sprint 1.D.3) будет ходить туда раз в 15 сек."""
    try:
        start_http_server(addr=config.METRICS_BIND, port=config.METRICS_PORT_BOT)
        log.info("Metrics server: %s:%s/metrics",
                 config.METRICS_BIND, config.METRICS_PORT_BOT)
    except OSError as e:
        # порт занят / не могу bind — не блокируем бота из-за метрик
        log.warning("Не смог поднять metrics server на %s:%s — %s",
                    config.METRICS_BIND, config.METRICS_PORT_BOT, e)


# ──────────── Контент ────────────
def welcome_bonus_amount() -> float:
    """REG-043: PROMO_MODE=True повышает welcome TG-бонус.
    В режиме sub_trial (3-й бонус) баланс-бонусы заменены пробной подпиской → 0
    (кнопка «🎁 Бонус» / оффер «подписка на канал» скрывается: она рисуется только
    при amount>0)."""
    if not config.balance_bonus_enabled():
        return 0.0
    return float(config.BONUS_SUBSCRIBE_PROMO if config.PROMO_MODE
                 else config.BONUS_SUBSCRIBE)


def legacy_channel_bonus_amount() -> float:
    """Сумма бонуса за подписку на канал для СТАРЫХ юзеров (до go-live) — выдаётся даже в
    режиме sub_trial (переходный период). В отличие от welcome_bonus_amount НЕ гейтится
    balance_bonus_enabled (в sub_trial он False). Правится в business_settings (BONUS_SUBSCRIBE)."""
    return float(config.BONUS_SUBSCRIBE_PROMO if config.PROMO_MODE
                 else config.BONUS_SUBSCRIBE)


def render(text: str, **ctx) -> str:
    text = (text or "").replace("{channel_url}", config.CHANNEL_URL) \
                       .replace("{support_url}", config.SUPPORT_URL) \
                       .replace("{support_email}", config.SUPPORT_EMAIL) \
                       .replace("{bonus_subscribe}", f"{welcome_bonus_amount():.0f}") \
                       .replace("{refund_commission}", f"{config.REFUND_COMMISSION_PERCENT:.0f}")
    for k, v in ctx.items():
        text = text.replace("{" + k + "}", str(v))
    return text


async def msg(key: str, **ctx) -> str:
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        text = await bc.get_message(key, conn)
    return render(text, **ctx)


async def _answer_msg(message: types.Message, key: str,
                       fallback_menu: str | None = "main",
                       **ctx) -> None:
    """Sprint 14: универсальный helper для action handlers. Загружает
    сообщение по ключу, парсит [[...]] в inline-кнопки, если они есть —
    шлёт с inline_kb. Если кнопок в тексте нет — шлёт с reply-меню
    (fallback_menu, по умолчанию main). Передай fallback_menu=None если
    reply-меню не нужно вообще."""
    text = await msg(key, **ctx)
    text, inline_kb = extract_inline_buttons(text)
    if inline_kb:
        await message.answer(text, parse_mode="HTML",
                             disable_web_page_preview=True,
                             reply_markup=inline_kb)
    elif fallback_menu:
        await message.answer(text, parse_mode="HTML",
                             disable_web_page_preview=True,
                             reply_markup=await menu_kb(fallback_menu, message.from_user.id))
    else:
        await message.answer(text, parse_mode="HTML",
                             disable_web_page_preview=True)


# Sprint 3.B.fix12: inline-кнопки из текста админ-сообщений.
# Синтаксис в редакторе bot_messages:
#   [[Текст кнопки|url:https://...]]         — кнопка открывает URL
#   [[Текст кнопки|cmd:NAME]]                — кнопка вызывает action NAME
#                                               (см. ACTION_HANDLERS)
#   [[Текст|cmd:NAME|синий]]                 — + цвет (Bot API 9.4):
#                                               синий/зелёный/красный
# Одна кнопка на строку → одна строка клавиатуры (вертикальный layout).
import re as _re  # лениво чтоб не таскать наверх

_INLINE_BTN_RE = _re.compile(r"\[\[([^|\]]+)\|([^\]]+)\]\]")

# Поддерживает ли установленный aiogram цвет кнопки (InlineKeyboardButton.style,
# Bot API 9.4, aiogram ≥ 3.25). Если нет (старый билд ещё не задеплоен) — style
# просто игнорируем, кнопка обычная (не падаем).
_BTN_STYLE_SUPPORTED = "style" in InlineKeyboardButton.model_fields


def _inline_btn(*, text: str, style: str | None = None,
                **kwargs) -> InlineKeyboardButton:
    """InlineKeyboardButton с опциональным цветом. style уже нормализован
    (bc.resolve_button_style → 'primary'|'success'|'danger'|None). Ставим,
    только если aiogram умеет — иначе кнопка без цвета (graceful degradation)."""
    if style and _BTN_STYLE_SUPPORTED:
        kwargs["style"] = style
    return InlineKeyboardButton(text=text, **kwargs)


# Цвета КОДОВЫХ инлайн-кнопок (не редактируются в bot_messages), по просьбе
# заказчика. Ключ — callback_data: точное совпадение или префикс с ':' (кнопки
# устройства несут id в хвосте). Bot API 9.4: primary(синий)/success(зелёный)/
# danger(красный). Меняешь набор — правь только тут (единый источник).
_CB_STYLE_EXACT = {
    "nav:home":        "primary",   # 🏠 Главное меню (везде, _HOME_BTN)
    "cmd:main_menu":   "primary",   # 🏠 Главное меню (кнопка меню из bot_buttons)
    "cmd:balance":     "success",   # 💰 Баланс
    "cmd:devices":     "success",   # 📱 Устройства
    "cmd:support":     "primary",   # 💬 Поддержка
    "bal:topup":       "success",   # 💸 Пополнить (меню баланса)
    "dev_addok":       "success",   # ✅ Добавить (подтверждение создания устройства)
    "dev_addcancel":   "danger",    # ❌ Отмена
    "dev_addpickback": "primary",   # « Другое приложение (синий)
}
_CB_STYLE_PREFIX = {
    "dev:resume:":     "success",   # ▶️ Возобновить
    "dev:buygb:":      "success",   # ➕ Докупить трафик
    "dev:qr:":         "success",   # 🔗 Получить ссылку и QR-код (основное — зелёный)
    "dev:upkey:":      "danger",    # 🔄 Обновить ключ (открывает подтверждение — красный, как Удалить)
    "dev:upkeyok:":    "danger",    # 🔄 Обновить ключ — подтверждение ротации (красный)
    "dev:users:":      "primary",   # 👥 Изменить кол-во пользователей
    "dev:del:":        "danger",    # 🗑 Удалить
    "promo:pexlist:":  "success",   # ➕ Продлить существующую (ведёт к выбору/подтверждению)
    "promo:pext:":     "success",   # ➕ Выбор конкретной бонусной подписки (при 2+)
    "promo:pextc:":    "success",   # ✅ Подтверждение продления выбранной подписки (финал)
    # promo:pnew (🆕 Создать новое) — БЕЗ цвета (вторичное, серая по умолчанию).
}


def _cb_style(cb: str | None) -> str | None:
    """Чистая: цвет кнопки по её callback_data (точное совпадение → префикс)."""
    if not cb:
        return None
    st = _CB_STYLE_EXACT.get(cb)
    if st:
        return st
    for pfx, style in _CB_STYLE_PREFIX.items():
        if cb.startswith(pfx):
            return style
    return None


def _colorize_kb(kb: "InlineKeyboardMarkup | None") -> "InlineKeyboardMarkup | None":
    """Проставляет style кодовым кнопкам по callback_data (_cb_style),
    централизованно и DRY. Пропускает URL/кнопки без cb и УЖЕ покрашенные
    (напр. админский [[…|цвет]]). No-op, если aiogram не умеет style."""
    if kb is None or not _BTN_STYLE_SUPPORTED:
        return kb
    for row in kb.inline_keyboard:
        for b in row:
            if getattr(b, "style", None):
                continue
            st = _cb_style(getattr(b, "callback_data", None))
            if st:
                b.style = st
    return kb


def extract_inline_buttons(text: str,
                            skip_actions: set[str] | None = None,
                            ) -> tuple[str, "InlineKeyboardMarkup | None"]:
    """Возвращает (clean_text без [[...]], InlineKeyboardMarkup|None).
    skip_actions: множество cmd:NAME которые не добавлять в kb (например,
    {'bonus_subscribe'} если юзер уже получил бонус)."""
    matches = list(_INLINE_BTN_RE.finditer(text or ""))
    if not matches:
        return text, None
    skip = skip_actions or set()
    rows: list[list[InlineKeyboardButton]] = []
    for m in matches:
        label = m.group(1).strip()
        raw = m.group(2).strip()
        # Опциональный 3-й сегмент — цвет кнопки: [[Текст|cmd:NAME|синий]]
        # (Bot API 9.4 style). Первый '|' отделяет target от style; сам target
        # (cmd:/url:) '|' не содержит, поэтому split по первому '|' безопасен.
        target, _, style_raw = raw.partition("|")
        target = target.strip()
        style = bc.resolve_button_style(style_raw)
        if ":" not in target:
            continue
        prefix, value = target.split(":", 1)
        prefix = prefix.strip().lower()
        value = value.strip()
        if not label or not value:
            continue
        if prefix in ("cmd", "action") and value in skip:
            continue
        if prefix == "url":
            if value.startswith(("http://", "https://", "tg://")):
                rows.append([_inline_btn(text=label, url=value, style=style)])
        elif prefix in ("cmd", "action"):
            # action: и cmd: — синонимы (разные exmples в доках; обои работают)
            # callback_data ≤ 64 байт — value уже короткий action name
            if len(value) <= 60:
                rows.append([_inline_btn(text=label,
                                         callback_data=f"cmd:{value}", style=style)])
    cleaned = _INLINE_BTN_RE.sub("", text or "").strip()
    cleaned = _re.sub(r"\n{3,}", "\n\n", cleaned)
    if not rows:
        return cleaned, None
    return cleaned, InlineKeyboardMarkup(inline_keyboard=rows)


def build_reply_keyboard(rows) -> ReplyKeyboardMarkup:
    kb = [[KeyboardButton(text=b["text"]) for b in row] for row in rows]
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)


async def _get_menu_state(tg_id: int | None) -> dict:
    """REG-018: единый источник истины для динамических флагов меню.
    Возвращает dict с ключами bonus_given/has_email_or_login — используется
    в menu_kb, inline_menu_kb, update_user_commands. Раньше каждая
    из трёх функций делала свой SELECT — это давало рассинхрон
    (reply-keyboard скрывала «Бонус», а chat-menu — нет).

    tg_id=None → state по умолчанию (всё видно, как для свежего юзера)."""
    state = {"bonus_given": False, "has_email_or_login": False, "is_partner": False}
    if tg_id is None:
        return state
    try:
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT bonus_given, email, login, COALESCE(is_partner, FALSE) AS is_partner
                   FROM users WHERE tg_id = $1 AND is_deleted = FALSE""",
                int(tg_id),
            )
        if row:
            state["bonus_given"] = bool(row["bonus_given"])
            state["has_email_or_login"] = bool(row["email"] or row["login"])
            state["is_partner"] = bool(row["is_partner"])
    except Exception as e:
        log.warning("_get_menu_state failed tg_id=%s: %s", tg_id, e)
    # sub_trial: баланс-бонусы off → прячем кнопку/команду «🎁 Бонус» у всех
    # (единый чок-пойнт: menu_kb, inline_menu_kb, update_user_commands читают
    # bonus_given отсюда). Пробную кнопку добавляем отдельно (см. trial_store).
    if not config.balance_bonus_enabled():
        state["bonus_given"] = True
    return state


def _filter_menu_rows(rows, *, bonus_given: bool):
    """Удаляет кнопку bonus_subscribe из rows если bonus_given=TRUE.
    Чистая трансформация — один и тот же фильтр для reply/inline."""
    if bonus_given:
        rows = [[b for b in row if b["action"] != "bonus_subscribe"] for row in rows]
        rows = [row for row in rows if row]
    return rows


async def inline_menu_kb(menu: str, tg_id: int | None = None) -> InlineKeyboardMarkup | None:
    """Inline-вариант menu_kb: те же кнопки из bot_buttons, но как inline под
    сообщением. callback_data = cmd:<action>, обработка через cb_inline_cmd.
    Используется в act_help (раздел помощи) — там reply-меню не нужно,
    нужны кликабельные кнопки прямо в сообщении.
    Возвращает None если в меню нет кнопок."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        rows = await bc.get_menu_rows(menu, conn)
    if menu == "main":
        state = await _get_menu_state(tg_id)
        rows = _filter_menu_rows(rows, bonus_given=state["bonus_given"])
    if not rows:
        return None
    kb_rows = [
        [InlineKeyboardButton(text=b["text"], callback_data=f"cmd:{b['action']}")
         for b in row]
        for row in rows
    ]
    return _colorize_kb(InlineKeyboardMarkup(inline_keyboard=kb_rows))


async def menu_kb(menu: str, tg_id: int | None = None) -> ReplyKeyboardMarkup:
    """Если передан tg_id и меню — main, прячем «Бонус 25₽» когда бонус
    уже получен (bonus_given=TRUE). Один источник истины (_get_menu_state)
    с inline_menu_kb и update_user_commands — REG-018."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        rows = await bc.get_menu_rows(menu, conn)
    if menu == "main":
        state = await _get_menu_state(tg_id)
        rows = _filter_menu_rows(rows, bonus_given=state["bonus_given"])
        # Бот v2: нижнее меню — одна кнопка «Главное меню», разделы живут
        # инлайном в экранах (BOT_MENU_HOME_ONLY=false вернёт прежнее).
        if config.BOT_MENU_HOME_ONLY and await _bot_v2(tg_id):
            rows = bc.home_only_rows(rows)
    return build_reply_keyboard(rows)


# ── Спец-клавиатуры (не редактируются) ──
# Sprint 2.B hotfix: Telegram 11.x группирует bot-сообщения по эмодзи кнопок
# reply-keyboard, образуя «топики» («📱 Устройства», «💰 Баланс»). Из топика
# юзеру тяжело вернуться (нужно жать «Все»), поэтому добавляем единый
# inline-row «🏠 Главное меню» в концовку каждого topic-сообщения.
_HOME_BTN = _inline_btn(text="🏠 Главное меню", callback_data="nav:home", style="primary")


def _home_kb() -> InlineKeyboardMarkup:
    """Клавиатура с единственной кнопкой «🏠 Главное меню» — вешаем на терминальные
    сообщения (промокод, ошибки, подтверждения), чтобы из любого экрана был выход."""
    return InlineKeyboardMarkup(inline_keyboard=[[_HOME_BTN]])


def _insufficient_balance_kb(required: float, balance: float,
                             site_url: str | None = None) -> InlineKeyboardMarkup:
    """Клавиатура при нехватке баланса. `site_url` задан (PAY_SITE_ONLY_ENABLED) →
    единственная кнопка «Пополнить в кабинете на сайте» + «Главное меню» (оплата
    внутри Telegram убрана, комплаенс ToS §6.2). Иначе — легаси: [Пополнить N₽]
    (точная нужная сумма, ≥ минимума, сразу создаёт платёж bal:topupset:{N}) /
    [Другая сумма] / [Главное меню]."""
    if site_url:
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🖥 Пополнить в кабинете на сайте", url=site_url)],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="cmd:main_menu")],
        ])
    needed = payments.topup_needed(required, balance)
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💳 Пополнить {needed}₽",
                              callback_data=f"bal:topupset:{needed}")],
        [InlineKeyboardButton(text="✏️ Другая сумма",
                              callback_data="bal:topupset:custom")],
        [InlineKeyboardButton(text="🏠 Главное меню", callback_data="cmd:main_menu")],
    ])


def inline_cabinet_kb(url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🖥 Перейти в Личный кабинет", url=url)],
        [_HOME_BTN],
    ])


def _site_topup_kb(url: str) -> InlineKeyboardMarkup:
    """Кнопка «Пополнить в кабинете на сайте» (PAY_SITE_ONLY_ENABLED — вынос
    оплаты из Telegram: платёж доступен только на сайте в браузере)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🖥 Пополнить в кабинете на сайте", url=url)],
        [_HOME_BTN],
    ])


def subscribe_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Подписаться на канал", url=config.CHANNEL_URL)],
        [InlineKeyboardButton(text="✅ Я подписался!", callback_data="check_sub_bonus")],
    ])


# ── Картинка/видео НА ЭКРАНАХ меню (бот v2) ──
# Экран бота = ОДНО сообщение, и владелец хотел, чтобы картинка в меню была
# ПОСТОЯННО. Поэтому «страничные» экраны уходят как МЕДИА С ПОДПИСЬЮ (видео +
# текст + инлайн-кнопки под ним), а навигация правит подпись того же
# сообщения — картинка не мигает и не плодит сообщений. Адрес решает чистая
# `bc.screen_media_url` (карта `BOT_SCREEN_MEDIA`: дефолт — наш бренд-баннер,
# `off` — без медиа, своя картинка на экран), метод отправки — `bc.banner_kind`.
# Подпись к медиа у Telegram — 1024 единицы UTF-16 (у обычного сообщения 4096),
# поэтому длинные экраны (Правила/Политика/Соглашение/история) остаются
# ТЕКСТОВЫМИ: текст экрана важнее картинки.
#
# Какая картинка на каком сообщении — помним в процессе: Telegram отдаёт
# file_id, а не исходный URL, и без этого нельзя отличить «та же картинка»
# (правим подпись) от «другая» (editMessageMedia).
_SCREEN_MEDIA_SEEN: dict[tuple[int, int], str] = {}
_SCREEN_MEDIA_SEEN_MAX = 2000


def _remember_screen_media(chat_id: int, message_id: int, url: str) -> None:
    if len(_SCREEN_MEDIA_SEEN) >= _SCREEN_MEDIA_SEEN_MAX:
        # Память дороже точности: максимум — один экран обновит подпись вместо
        # картинки (при одной картинке на все экраны это вообще не видно).
        _SCREEN_MEDIA_SEEN.clear()
    _SCREEN_MEDIA_SEEN[(int(chat_id), int(message_id))] = url


async def _screen_media(screen: str, tg_id: int | None,
                        override: str = "") -> tuple[str, str] | None:
    """(адрес, метод) медиа для экрана меню; None — экран остаётся текстовым.

    `override` — адрес, заданный на самой карточке (мастер инструкции): он
    важнее карты `BOT_SCREEN_MEDIA`, `"off"` = карточка без медиа.
    """
    if not (screen or override) or not tg_id:
        return None
    try:
        if not await _bot_v2(tg_id):
            return None
        ov = (override or "").strip()
        if ov.lower() == "off":
            return None
        default = bc.banner_url(config.BOT_WELCOME_BANNER, config.CABINET_BASE_URL,
                                brand.asset_version("bot-banner.mp4"))
        url = ov or bc.screen_media_url(config.BOT_SCREEN_MEDIA, screen, default)
        kind = bc.banner_kind(url)
        return (url, kind) if kind else None
    except Exception as e:
        log.warning("Медиа экрана %s не определено: %s", screen, e)
        return None


def _caption_kwargs(kwargs: dict) -> dict:
    """kwargs текстового экрана → допустимые для ПОДПИСИ к медиа.

    У подписи нет `disable_web_page_preview`/`link_preview_options` (их шлём
    в текстовых экранах) — передать их в sendPhoto/editMessageCaption значит
    получить TypeError и потерять экран.
    """
    return {k: v for k, v in kwargs.items()
            if k in ("parse_mode", "caption_entities", "show_caption_above_media")}


async def _send_media_screen(message: types.Message, url: str, kind: str, text: str,
                             reply_markup=None, **kwargs) -> bool:
    """Шлёт экран ОДНИМ сообщением «медиа + подпись + кнопки». True — ушло."""
    try:
        send = message.bot.send_animation if kind == "animation" else message.bot.send_photo
        m = await send(message.chat.id, url, caption=text,
                       reply_markup=reply_markup, **_caption_kwargs(kwargs))
        if m is not None:
            _remember_screen_media(message.chat.id, m.message_id, url)
        return True
    except Exception as e:
        log.warning("Экран-медиа не отправлен (%s): %s", url, e)
        return False


async def _edit_media_screen(message: types.Message, url: str, kind: str, text: str,
                             reply_markup=None, **kwargs) -> bool:
    """Правит МЕДИА-экран на месте: та же картинка → подпись, другая →
    editMessageMedia. True — экран обновлён (новое сообщение не нужно)."""
    cur = _SCREEN_MEDIA_SEEN.get((int(message.chat.id), int(message.message_id)))
    try:
        if cur is not None and cur != url:
            cls = InputMediaAnimation if kind == "animation" else InputMediaPhoto
            await message.edit_media(
                media=cls(media=url, caption=text, **_caption_kwargs(kwargs)),
                reply_markup=reply_markup)
            _remember_screen_media(message.chat.id, message.message_id, url)
            return True
        await message.edit_caption(caption=text, reply_markup=reply_markup,
                                   **_caption_kwargs(kwargs))
        _remember_screen_media(message.chat.id, message.message_id, url)
        return True
    except TelegramBadRequest as e:
        if "not modified" in str(e).lower():
            return True
        log.warning("Правка медиа-экрана не удалась: %s", e)
        return False
    except Exception as e:
        log.warning("Правка медиа-экрана не удалась: %s", e)
        return False


_ORIG_MSG_EDIT_TEXT = types.Message.edit_text


async def _msg_edit_text_media_aware(self: types.Message, text: str, **kwargs):
    """`edit_text`, умеющий медиа-экран. ЕДИНАЯ точка — патч метода aiogram.

    Текстовое сообщение → прежнее поведение байт-в-байт (а без медиа-экранов
    других и не бывает). У МЕДИА-сообщения editMessageText отвечает «there is
    no text in the message to edit», поэтому правим ПОДПИСЬ — так вся
    навигация вглубь (подписки, баланс, история) работает поверх одной
    картинки без правок в ~380 местах, где вызывается edit_text. Текст не
    влезает в подпись → экран пересоздаём текстовым сообщением.
    """
    is_media = bool(self.animation or self.photo or self.video or self.document)
    if self.text is not None or not is_media:
        return await _ORIG_MSG_EDIT_TEXT(self, text, **kwargs)
    kb = kwargs.pop("reply_markup", None)
    if bc.banner_caption_fits(text):
        try:
            return await self.edit_caption(caption=text, reply_markup=kb,
                                           **_caption_kwargs(kwargs))
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():
                return None
            log.warning("Подпись медиа-экрана не обновилась: %s", e)
        except Exception as e:
            log.warning("Подпись медиа-экрана не обновилась: %s", e)
    m = await self.answer(text, reply_markup=kb, **kwargs)
    try:
        await self.delete()
    except Exception:
        pass
    return m


types.Message.edit_text = _msg_edit_text_media_aware


# ── Edit-in-place для inline-навигации ──
# Оборачивает callback.message так, что ПЕРВЫЙ .answer() редактирует само
# сообщение (правка «как страница», без нового сообщения), а последующие
# .answer()/.answer_photo()/… шлют новые. Это позволяет переиспользовать
# act_*-хендлеры (зовущие message.answer) и в reply-flow (новое сообщение),
# и в inline-flow (правка на месте) без единой правки в самих act_*.
#
# Правим на месте только когда: ещё не редактировали в этом вызове, разметка
# инлайновая или отсутствует (edit_text не умеет ReplyKeyboardMarkup) и
# исходное сообщение текстовое. «message is not modified» глотаем (контент уже
# такой) — новое сообщение при этом НЕ шлём, чтобы не плодить дубли меню.
class _EditProxy:
    def __init__(self, message: types.Message, from_user: types.User,
                 screen: str = "", edit: bool = True, media: str = ""):
        self._message = message
        self.from_user = from_user
        self._used = False
        # Имя экрана (action) — для картинки меню (`BOT_SCREEN_MEDIA`); пусто →
        # экран текстовый, как раньше. `edit=False` — носитель это сообщение
        # ЮЗЕРА (reply-кнопка): правим/удаляем его нельзя, только отвечаем.
        self._screen = screen or ""
        self._edit = bool(edit)
        # `media` — адрес ПОВЕРХ карты экранов: карточка мастера инструкции
        # носит свой ролик/картинку (у INCY на iPhone и на Android они разные).
        # "off" — карточка без медиа; пусто → общее правило по имени экрана.
        self._media = (media or "").strip()

    async def answer(self, text: str, reply_markup=None, **kwargs):
        inline_ok = (reply_markup is None
                     or isinstance(reply_markup, InlineKeyboardMarkup))
        # Экран с картинкой (бот v2): одно сообщение «медиа + подпись + кнопки».
        if (self._screen or self._media) and not self._used and inline_ok \
                and bc.banner_caption_fits(text):
            media = await _screen_media(self._screen,
                                        getattr(self.from_user, "id", None),
                                        override=self._media)
            if media:
                url, kind = media
                if (self._edit and self._message.text is None
                        and (self._message.animation or self._message.photo
                             or self._message.video)):
                    # Экран уже медиа — правим на месте (картинка не мигает).
                    if await _edit_media_screen(self._message, url, kind, text,
                                                reply_markup, **kwargs):
                        self._used = True
                        return None
                elif await _send_media_screen(self._message, url, kind, text,
                                              reply_markup, **kwargs):
                    # Текстовое сообщение в медиа превратить нельзя (Telegram) —
                    # шлём новое и только ПОСЛЕ успеха убираем прежний экран,
                    # чтобы при сбое юзер не остался без экрана.
                    self._used = True
                    if self._edit:
                        try:
                            await self._message.delete()
                        except Exception:
                            pass
                    return None
        can_edit = (
            not self._used
            and inline_ok
            and self._message.text is not None
        )
        if can_edit:
            self._used = True
            try:
                return await self._message.edit_text(
                    text, reply_markup=reply_markup, **kwargs)
            except TelegramBadRequest as e:
                if "message is not modified" in str(e).lower():
                    return None
                return await self._message.answer(
                    text, reply_markup=reply_markup, **kwargs)
        return await self._message.answer(text, reply_markup=reply_markup, **kwargs)

    def __getattr__(self, name):
        # Всё, что не переопределено (answer_photo, chat, bot, message_id, …),
        # делегируем реальному сообщению.
        return getattr(self._message, name)


# Действия, которые ВСЕГДА шлют новое сообщение (не edit-in-place): у них
# несколько сообщений или сложный многошаговый flow. cabinet шлёт 2 сообщения
# (ссылка + «меню 👇»). bonus_subscribe теперь edit-in-place (правит welcome на
# «Бонус начислён»); reply-keyboard follow-up он шлёт только для /bonus-команды
# (см. _act_bonus_subscribe_impl). Всё остальное (invite_friend, topup,
# add_device) тоже правит на месте.
_NO_EDIT_ACTIONS = {"cabinet"}

# Пагинация списков — сколько элементов на страницу.
_DEV_PAGE_SIZE = 5      # устройства
# Мастер инструкции, шаг 2: сколько подписок показывать кнопками-копированием
# (экран должен оставаться читаемым; у кого больше — копирует из «📱 Подписки»).
_HOWTO_SUBS_MAX = 6
_HIST_PAGE_SIZE = 10    # операции в истории баланса
_MENU_PAGE_SIZE = 5     # кнопок (строк) главного меню на страницу (при пагинации)
_MENU_NO_PAGER_MAX = 6  # до скольких кнопок показываем без пагинации (≤6 — все сразу)


def _pagination_row(prefix: str, page: int, total_pages: int) -> list[InlineKeyboardButton]:
    """Строка навигации по страницам: ◀ | N/total | ▶. Пусто если 1 страница.
    prefix — префикс callback_data (напр. 'dev:list' → 'dev:list:<page>').
    Индикатор шлёт callback 'noop' (см. cb_noop) — просто гасит «часики»."""
    if total_pages <= 1:
        return []
    row: list[InlineKeyboardButton] = []
    if page > 0:
        row.append(InlineKeyboardButton(text="◀", callback_data=f"{prefix}:{page - 1}"))
    row.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        row.append(InlineKeyboardButton(text="▶", callback_data=f"{prefix}:{page + 1}"))
    return row


def _paginate_menu_kb(kb: InlineKeyboardMarkup, page: int) -> InlineKeyboardMarkup:
    """Пагинация кнопок главного меню. Правило:
      • ≤ _MENU_NO_PAGER_MAX (6) кнопок → показываем ВСЕ, без пагинации;
      • ≥ 7 → по _MENU_PAGE_SIZE (5) кнопок на страницу + 6-я строка навигации
        (◀ N/total ▶, callback menu:page:<n>).
    Кнопки в меню идут по одной на строку ([[…]] = строка), так что «строка» =
    «кнопка»."""
    rows = kb.inline_keyboard
    if len(rows) <= _MENU_NO_PAGER_MAX:
        return kb
    total_pages = (len(rows) + _MENU_PAGE_SIZE - 1) // _MENU_PAGE_SIZE
    page = max(0, min(page, total_pages - 1))
    start = page * _MENU_PAGE_SIZE
    shown = rows[start:start + _MENU_PAGE_SIZE]
    return InlineKeyboardMarkup(
        inline_keyboard=[*shown, _pagination_row("menu:page", page, total_pages)])


def _ensure_id_line(text: str, tg_id: int) -> str:
    """Вставляет строку «🆔 ID: <tg-spoiler>{id}</tg-spoiler>» под заголовком
    меню. ID замазан Telegram-спойлером — виден только по тапу. Текст меню
    живёт в БД (bot_messages) и ID там нет — рисуем в коде. Если строка уже
    есть (тот же маркер) — не дублируем."""
    uid = str(tg_id)
    marker = f"<tg-spoiler>{uid}</tg-spoiler>"
    if marker in text:
        return text
    id_line = f"🆔 ID: {marker}"
    head, sep, rest = text.partition("\n")
    if sep:
        return f"{head}\n\n{id_line}\n{rest.lstrip(chr(10))}"
    return f"{head}\n\n{id_line}"


# ──────────── Вспомогательные ────────────
async def check_channel_subscription(bot: Bot, user_id: int) -> bool:
    if config.CHANNEL_ID == 0:
        log.warning("CHANNEL_ID не настроен в .env — проверка подписки невозможна")
        return False
    try:
        member = await bot.get_chat_member(chat_id=config.CHANNEL_ID, user_id=user_id)
        return member.status not in ("left", "kicked", "restricted")
    except (TelegramForbiddenError, TelegramBadRequest) as e:
        log.warning("Не могу проверить подписку: %s", e)
        return False


async def ensure_user_ex(conn, tg_id: int, username: str,
                         full_name: str | None = None) -> tuple[int, bool]:
    """REG-046: расширенная версия ensure_user. Возвращает (user_id, is_new).
    is_new=True ТОЛЬКО когда в этом вызове реально создана новая строка
    в users (не UPDATE существующей, не reactivation soft-deleted, не
    ON CONFLICT-вариант INSERT'а от race-condition).

    Нужно для рефералки: invited_by должен ставиться строго один раз —
    при создании юзера. Существующий юзер, перешедший по ?start=ref_XYZ,
    рефералом стать не должен.

    Используется ensure_user как wrapper (return int) для всех остальных
    callsites которые не интересуются is_new.

    См. ensure_user для семантики (старая docstring).
    """
    own = _own_bot_id()
    if own and int(tg_id) == own:
        log.warning("REG-014 ensure_user refused for own bot tg_id=%s username=%s",
                    tg_id, username)
        raise RuntimeError("ensure_user refused: own bot tg_id")
    # 1) Если уже есть строка с этим tg_id — обновляем username, оживляем,
    # возвращаем существующий user_id (для email+TG он ≠ tg_id).
    # REG-023/024: если строка была soft-deleted (is_deleted=TRUE) — выставляем
    # resurrected_at=NOW() + resurrected_via='tg' (юзер доказал доступ к TG),
    # чтобы открыть 7-дневное окно смены email. Если уже активный юзер —
    # resurrected_at не трогаем (CASE гарантия идемпотентности).
    # CTE old фиксирует pre-UPDATE значение is_deleted чтобы потом отличить
    # реактивацию (was_deleted=TRUE) от обычного UPDATE active-юзера.
    # RETURNING из UPDATE возвращает POST-update строку, поэтому без CTE
    # узнать «было ли is_deleted=TRUE» нельзя.
    row = await conn.fetchrow(
        """WITH old AS (
               SELECT tg_id, is_deleted FROM users WHERE tg_id = $1
           )
           UPDATE users
           SET username = COALESCE(NULLIF($2, ''), username),
               full_name = COALESCE(NULLIF($3, ''), full_name),
               is_deleted = FALSE,
               is_inactive = FALSE,
               broadcast_failures = 0,
               inactive_since = NULL,
               resurrected_at = CASE WHEN users.is_deleted = TRUE
                                     THEN NOW()
                                     ELSE resurrected_at END,
               resurrected_via = CASE WHEN users.is_deleted = TRUE
                                      THEN 'tg'
                                      ELSE resurrected_via END
           FROM old
           WHERE users.tg_id = $1 AND old.tg_id = users.tg_id
           RETURNING users.user_id,
                     COALESCE(old.is_deleted, FALSE) AS was_deleted""",
        int(tg_id), username, (full_name or ""),
    )
    if row:
        # REG-043 QA: лог «Аккаунт восстановлен» в transactions при
        # реактивации soft-deleted юзера через бота. Аналогично REG-041
        # логам «Telegram отвязан» / «Email сменён».
        if row["was_deleted"]:
            await conn.execute(
                """INSERT INTO transactions (user_id, type, title, description)
                   VALUES ($1, 'action', 'Аккаунт восстановлен',
                           'Возврат через Telegram')""",
                int(row["user_id"]),
            )
        # UPDATE существующей строки — не новый юзер. Soft-deleted
        # реактивация тоже считается «не новой» (запись была раньше →
        # invited_by уже мог быть проставлен; правильно сохраняем его
        # как есть, новый ref игнорируется).
        return int(row["user_id"]), False
    # 2) Нет такого tg_id — INSERT нового TG-юзера.
    # REG-025/029: user_id из SEQUENCE (nextval), user_short детерминированно
    # из user_id. Старые юзера (user_id = tg_id из исторического контракта)
    # остаются как есть.
    # REG-046: xmax = 0 в RETURNING — стандартный PG-трюк отличить реальный
    # INSERT от ON CONFLICT DO UPDATE (race с параллельным handler'ом):
    # при INSERT xmax строки = 0; при UPDATE из ON CONFLICT — xmax = id
    # текущей транзакции (ненулевой).
    new_uid = await users_store.allocate_user_id(conn)
    user_short = users_store.derive_user_short(new_uid)
    inserted_row = await conn.fetchrow(
        """INSERT INTO users (user_id, tg_id, username, user_short, full_name)
           VALUES ($1, $2, $3, $4, NULLIF($5, ''))
           ON CONFLICT (tg_id) DO UPDATE
              SET username = EXCLUDED.username,
                  full_name = COALESCE(EXCLUDED.full_name, users.full_name),
                  user_short = COALESCE(users.user_short, EXCLUDED.user_short),
                  is_deleted = FALSE,
                  is_inactive = FALSE,
                  broadcast_failures = 0,
                  inactive_since = NULL
           RETURNING user_id, (xmax = 0) AS truly_inserted""",
        new_uid, int(tg_id), username, user_short, (full_name or ""),
    )
    real_uid = int(inserted_row["user_id"])
    is_new = bool(inserted_row["truly_inserted"])
    # REG-024/027: remember_identity сама наследует received_bonus от
    # исторических записей с тем же tg_id. Дополнительно — если history
    # говорит «уже получал», сразу выставляем users.bonus_given=TRUE на
    # новой записи: чтобы /bonus отвечал корректно даже если act_bonus_subscribe
    # потеряет state-sync, и чтобы кнопка «Бонус» в меню скрывалась сразу.
    await users_store.remember_identity(conn, real_uid, "tg", int(tg_id))
    if await users_store.identity_received_bonus(conn, "tg", int(tg_id)):
        await conn.execute(
            "UPDATE users SET bonus_given = TRUE WHERE user_id = $1",
            real_uid,
        )
    return real_uid, is_new


async def ensure_user(conn, tg_id: int, username: str,
                      full_name: str | None = None) -> int:
    """Backward-compat wrapper над ensure_user_ex для callsites,
    которым is_new не нужен. Возвращает только user_id."""
    uid, _ = await ensure_user_ex(conn, tg_id, username, full_name)
    return uid


def _tg_full_name(fu) -> str:
    """Отображаемое имя TG-пользователя (first + last) — БЕЗ @username/телефона.
    Для рефералки (инвайтер видит имя, не кликабельный handle)."""
    if fu is None:
        return ""
    fn = getattr(fu, "full_name", None)
    if fn:
        return str(fn).strip()
    first = getattr(fu, "first_name", "") or ""
    last = getattr(fu, "last_name", "") or ""
    return (first + (" " + last if last else "")).strip()


def _make_qr_png(text: str) -> bytes:
    """Генерирует PNG-байты QR-кода для подписочной ссылки."""
    qr = qrcode.QRCode(box_size=10, border=2)
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ─── Экран выбора приложения (app-picker) ───
def _app_picker_kb(os_value: str, device_id: str) -> InlineKeyboardMarkup:
    """Клавиатура выбора приложения под ОС устройства. Набор/бейджи — из
    core/apps.json (app_registry, пофайлово по ОС). Каждая кнопка →
    `appsel:{app_id}:{device_id}` (app_id/device_id без двоеточий)."""
    rows = []
    for a in app_registry.os_layout(os_value):
        label = f"{a['title']} — {a['badge']}" if a["badge"] else a["title"]
        rows.append([InlineKeyboardButton(
            text=label, callback_data=f"appsel:{a['app_id']}:{device_id}",
        )])
    rows.append([InlineKeyboardButton(text="« К подпискам", callback_data="dev:list"),
                 _HOME_BTN])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _trial_button_row(tg_id: int) -> list | None:
    """Ряд с inline-кнопкой «Получить пробный доступ» если она видна юзеру
    (BONUS_MODE=sub_trial, новый с go-live, ещё не получал). Иначе None."""
    try:
        user_id = await _resolve_user_id(tg_id)
        if not user_id:
            return None
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            st = await trial_store.user_trial_state(conn, user_id)
        if not st["visible"]:
            return None
        days = int(st["days"])
        return [InlineKeyboardButton(
            text=f"🎁 Получить бонус ({days} дн.)",
            callback_data="trial:start")]
    except Exception as e:
        log.warning("trial button check failed tg=%s: %s", tg_id, e)
        return None


def _welcome_bonus_offer_text() -> str:
    """Мод-режим бонус-оффера в welcome (текст). cpa → «Дарим N₽ за подписку на канал»;
    sub_trial/revshare → пусто (в sub_trial welcome_bonus_amount()==0, CTA — кнопка триала
    отдельно; кнопка бонуса в cpa приходит из reply-меню). Сумма из config, без хардкода.
    Форматирование — чистая bc.format_bonus_offer_line (тест = боевой путь)."""
    return bc.format_bonus_offer_line(welcome_bonus_amount())


# Кнопка «Ввести промокод» БОЛЬШЕ не вшивается кодом во все меню. Промокод
# доступен командой /promo всегда, а кнопку админ добавляет туда, где нужно,
# вставив [[🎫 Ввести промокод|cmd:promo]] в текст сообщения через админку
# (cmd:promo → cb_inline_cmd → _open_promo_fsm, тот же flow, что /promo).


async def _maybe_grant_legacy_channel_bonus(bot: Bot, tg_id: int) -> None:
    """Переходный период sub_trial: СТАРЫЙ юзер (рег. до MODE3_TRIAL_SINCE), ещё не получивший
    денежный бонус за подписку на канал, получает его АВТОМАТИЧЕСКИ при заходе в бота, если
    подписан. Новые (после go-live) — только 1-дневный триал. Событийно (не скан); throttle
    раз/сутки + eligibility атомарным SQL-claim'ом (race-safe); getChatMember вне транзакции;
    fail-soft. Вызывается fire-and-forget из act_main_menu."""
    try:
        if config.bonus_mode() != "sub_trial":
            return  # обычный режим — работает штатная кнопка «проверить подписку»
        amount = legacy_channel_bonus_amount()
        if amount <= 0:
            return
        since = trial_store.parse_since(config.MODE3_TRIAL_SINCE)
        if since is None:
            return
        user_id = await _resolve_user_id(tg_id)
        if not user_id:
            return
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            # Атомарный claim: только СТАРЫЙ (created_at<since), не получавший бонус, и не
            # проверявшийся сутки. RETURNING → выиграл ровно один (защита от гонки кликов).
            claimed = await conn.fetchval(
                "UPDATE users SET channel_bonus_checked_at = NOW() "
                "WHERE user_id = $1 AND COALESCE(bonus_given, FALSE) = FALSE "
                "  AND created_at IS NOT NULL AND created_at < $2 "
                "  AND (channel_bonus_checked_at IS NULL "
                "       OR channel_bonus_checked_at < NOW() - INTERVAL '1 day') "
                "RETURNING user_id", user_id, since)
            if not claimed:
                return
        # getChatMember — сеть, вне транзакции. Не подписан → выходим (перепроверим завтра).
        if not await check_channel_subscription(bot, tg_id):
            return
        granted = False
        async with pool.acquire() as conn:
            async with conn.transaction():
                await db.lock_user(conn, user_id)
                already = await conn.fetchval(
                    "SELECT bonus_given FROM users WHERE user_id = $1", user_id)
                if not already:
                    already = await users_store.identity_received_bonus(conn, "tg", int(tg_id))
                if not already:
                    await users_store.add_balance(
                        conn, user_id, amount, "Бонус за подписку", "Подписка на канал",
                        is_bonus=True)
                    await conn.execute(
                        "UPDATE users SET bonus_given = TRUE WHERE user_id = $1", user_id)
                    await users_store.mark_identity_bonused(conn, user_id, "tg", int(tg_id))
                    granted = True
        if not granted:
            return
        try:
            metrics.bonuses_granted_total.labels(type="subscribe").inc()
        except Exception:
            pass
        try:
            await update_user_commands(bot, tg_id, tg_id)  # убрать /bonus из меню
        except Exception:
            pass
        await bot.send_message(
            tg_id,
            f"🎁 Бонус за подписку на канал начислен: <b>+{amount:.0f}₽</b> на баланс.",
            parse_mode="HTML")
    except Exception as e:
        log.warning("legacy channel bonus check failed tg=%s: %s", tg_id, e)


def _trial_os_kb() -> InlineKeyboardMarkup:
    """Выбор ОС для пробного доступа (минуем имя/тариф → сразу ОС → выдача)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🍎 iOS / Mac", callback_data="trial:os:iOS")],
        [InlineKeyboardButton(text="🤖 Android", callback_data="trial:os:Android")],
        [InlineKeyboardButton(text="🪟 Windows", callback_data="trial:os:Windows")],
        [InlineKeyboardButton(text="✖️ Отмена", callback_data="trial:os:cancel")],
    ])


_SAFE_URL_SCHEMES = ("https://", "http://", "tg://")


def _safe_btn_url(url: str) -> bool:
    """Telegram принимает в inline-кнопках только http(s)/tg:// — иначе
    sendMessage падает BUTTON_URL_INVALID и роняет ВЕСЬ экран. Фильтруем, чтобы
    опечатка/кастомная схема в apps.json не ломала экран приложения."""
    return isinstance(url, str) and url.strip().lower().startswith(_SAFE_URL_SCHEMES)


def _app_store_groups_safe(app_id: str) -> list[dict]:
    """store_groups с отфильтрованными по http(s)/tg опциями (пустые группы
    убраны). Единый источник кнопок «Скачать» в боте (вложенность)."""
    out: list[dict] = []
    for g in app_registry.store_groups(app_id):
        opts = [o for o in g["options"] if _safe_btn_url(o.get("url", ""))]
        if opts:
            out.append({**g, "options": opts})
    return out


async def _render_app_screen(app_id: str, device_id: str, os_value: str):
    """Экран конкретного приложения — ТЕКСТОВЫЙ (edit-in-place, не плодим
    сообщения): (text, keyboard). build_app_link_cached никогда не бросает,
    ссылка кэшируется по (device_id, app_id). Кнопки:
      • «➕ Добавить в <app>» — https-бридж `/app/...` (302 → deep-link, сразу
        импорт подписки в приложение), только если у ссылки есть deep-link;
      • «📷 QR-код» — страница `/connect/{id}?app=` на сайте с QR-кодом;
      • «⬇️ Скачать» — магазин ВЫБРАННОЙ ОС (store-URL из apps.json), если задан;
      • «« Выбрать другое приложение» → назад к списку приложений; «Меню»."""
    base = config.CABINET_BASE_URL
    sub_url = await device_service._sub_url(device_id)
    link = await app_links.build_app_link_cached(device_id, app_id, sub_url, os_value)
    meta = app_registry.app_meta(app_id) or {}
    app_title = meta.get("title", app_id)
    lock = "🔒 " if link.encrypted else ""
    text = await msg("device_app_caption", app=app_title,
                     link=link.qr_payload, lock=lock)
    rows = []
    # «Добавить в <app>» — бридж (Telegram не пускает кастомные схемы напрямую).
    if getattr(link, "deeplink", None):
        rows.append([InlineKeyboardButton(
            text=f"➕ Добавить в {app_title}",
            url=f"{base}/app/{app_id}/{device_id}")])
    # «QR-код» — открыть страницу с QR на сайте (скрин 2).
    rows.append([InlineKeyboardButton(
        text="📷 QR-код", url=f"{base}/connect/{device_id}?app={app_id}")])
    # «Скачать» (вложенность): ровно одна прямая ссылка → сразу кнопка-ссылка;
    # иначе «Скачать» → меню групп/вариантов (appdl). Единый источник — apps.json.
    groups = _app_store_groups_safe(app_id)
    if len(groups) == 1 and len(groups[0]["options"]) == 1:
        o = groups[0]["options"][0]
        rows.append([InlineKeyboardButton(
            text=f"⬇️ Скачать ({o['label']})", url=o["url"])])
    elif groups:
        rows.append([InlineKeyboardButton(
            text="⬇️ Скачать", callback_data=f"appdl:{app_id}:{device_id}")])
    rows.append([InlineKeyboardButton(
        text="« Выбрать другое приложение", callback_data=f"appback:{device_id}")])
    rows.append([_HOME_BTN])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _device_os_for_user(device_id: str, user_id: int) -> str | None:
    """ОС устройства с проверкой владения. None = нет устройства / чужое;
    '' = устройство есть, ОС не задана."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT os FROM devices WHERE id = $1 AND user_id = $2",
            device_id, user_id,
        )
    if not row:
        return None
    return row["os"] or ""


async def _resolve_user_id(tg_id: int) -> int | None:
    """Возвращает user_id по tg_id. У email-зарегистрированного юзера
    после привязки TG user_id ≠ tg_id (user_id = выделенный по
    allocate_email_user_id), поэтому handlers ОБЯЗАНЫ резолвить
    user_id через эту функцию, а не использовать tg_id как user_id
    напрямую. Для чистых TG-юзеров (user_id = tg_id) тоже работает —
    SELECT находит ту же строку."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT user_id FROM users WHERE tg_id = $1 AND is_deleted = FALSE",
            int(tg_id),
        )


def _split_long_text(text: str, limit: int = 4000) -> list[str]:
    """Разбивает длинный текст на куски ≤ limit символов, по границе \\n\\n.
    Если отдельный абзац длиннее limit — режем по символам (крайний случай).
    Telegram лимит — 4096; берём 4000 с запасом на HTML-теги."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    buf = ""
    for para in text.split("\n\n"):
        sep = "\n\n" if buf else ""
        if len(buf) + len(sep) + len(para) > limit:
            if buf:
                chunks.append(buf)
                buf = ""
            while len(para) > limit:
                chunks.append(para[:limit])
                para = para[limit:]
        buf = (buf + sep + para) if buf else para
    if buf:
        chunks.append(buf)
    return chunks


async def send_long(message: types.Message, text: str, *,
                    reply_markup=None, **kwargs) -> None:
    """Отправляет текст, при необходимости разбивая на несколько сообщений.
    reply_markup ставим только на последний кусок — чтобы клавиатура не
    дублировалась."""
    chunks = _split_long_text(text)
    last = len(chunks) - 1
    for i, chunk in enumerate(chunks):
        kw = dict(kwargs)
        if i == last and reply_markup is not None:
            kw["reply_markup"] = reply_markup
        await message.answer(chunk, **kw)


# ──────────── FSM состояния ────────────
class AddDevice(StatesGroup):
    waiting_name = State()
    waiting_os = State()
    waiting_plan = State()
    waiting_users = State()   # Phase 5: число пользователей месячного обход-тарифа
    waiting_confirm = State()  # окт-2026: выбор приложения + подтверждение ДО создания


def _plan_tiers(plan) -> list[tuple[int, float]]:
    """Сетка цен месячного тарифа → отсортированный [(N, цена)]. Сетка плана
    (price_tiers) поверх business_settings; для подневного/без сетки → []."""
    if not plan or plan.get("billing_period") != "month":
        return []
    grid = bypass.effective_tier_prices(
        plan.get("price_tiers"), bypass_settings.tier_prices())
    out: list[tuple[int, float]] = []
    for k, v in (grid or {}).items():
        try:
            out.append((int(k), float(v)))
        except (TypeError, ValueError):
            continue
    return sorted(out)


def _tier_gb(plan, n: int) -> int:
    """Квота трафика (ГБ) для тира N: per-тир override (quota_tiers) поверх общей
    data_quota_gb тарифа. 0 = без лимита."""
    return bypass.tier_quota_gb(
        n, plan.get("quota_tiers"), plan.get("data_quota_gb"))


def _tier_button_label(plan, n: int, price: float, *, mark: bool = False) -> str:
    """Подпись кнопки выбора тира: «N устройств · X₽/мес · Y ГБ» (ГБ показываем,
    чтобы клиент видел месячный трафик при покупке; 0 → «без лимита»). Тир = сколько
    УСТРОЙСТВ обслуживает подписка — подпись из чистой bypass.devices_label."""
    gb = _tier_gb(plan, n)
    quota = f"{gb} ГБ" if gb > 0 else "без лимита"
    return (f"{'✅ ' if mark else ''}{bypass.devices_label(n)} · "
            f"{int(price)}₽/мес · {quota}")


def _plan_price_str(p) -> str:
    """Подпись цены тарифа: подневный → «X.XX ₽/день», месячный → «от N ₽/мес».
    Единый источник — bypass.plan_price_label (тест test_plan_price_label)."""
    grid = bypass.effective_tier_prices(
        p.get("price_tiers"), bypass_settings.tier_prices())
    return bypass.plan_price_label(
        p.get("billing_period"), p.get("price_per_day"), grid)


def _plan_button_label(p) -> str:
    """Подпись тарифа в кнопке бота: «Name · X.XX ₽/день» / «Name · от N ₽/мес»."""
    return f"{p['name']} · {_plan_price_str(p)}"


# TG show_alert ~200 символов — длиннее не влезает; выше порога ведём на сайт.
_PLAN_DESC_ALERT_LIMIT = 180


def _plan_info_button(plan_id, desc: str) -> InlineKeyboardButton:
    """Кнопка «ℹ️» описания тарифа: короткое описание → всплывашка (callback,
    не выходя из чата), длинное (режется TG-alert'ом) → сайт с полным текстом
    `/pricing?plan=<id>` (авто-открытие модалки). Единый выбор для мастера
    добавления и списка тарифов."""
    if len((desc or "").strip()) > _PLAN_DESC_ALERT_LIMIT:
        return InlineKeyboardButton(
            text="ℹ️", url=f"{config.CABINET_BASE_URL}/pricing?plan={plan_id}")
    return InlineKeyboardButton(text="ℹ️", callback_data=f"dev_plandesc:{plan_id}")


class RenameDevice(StatesGroup):
    waiting_name = State()


class TopupAmount(StatesGroup):
    waiting_amount = State()


class BuyGb(StatesGroup):
    """Ввод произвольного количества ГБ для докупки трафика (обход-подписка)."""
    waiting_amount = State()


class PromoActivate(StatesGroup):
    """П.13: ожидание текста промокода после команды /promo или кнопки «Промокод»."""
    waiting_code = State()


class PartnerFSM(StatesGroup):
    """Партнёрская вкладка: вывод USDT (сеть выбрана инлайн → сумма → адрес →
    memo для TON) и перевод в баланс ЛК (сумма)."""
    w_amount = State()
    w_address = State()
    w_memo = State()
    t_amount = State()
    new_code = State()


# ──────────── Диспетчер ────────────
def _build_fsm_storage():
    """FSM-хранилище бота. RedisStorage с TTL (bounded, шарится между инстансами,
    переживает рестарт) вместо MemoryStorage (in-process defaultdict — запись на
    каждого юзера НИКОГДА не удалялась → утечка RAM, рост с числом юзеров). Fallback
    на MemoryStorage, если Redis/RedisStorage недоступны — бот не должен падать на старте."""
    try:
        from aiogram.fsm.storage.redis import RedisStorage
        from redis.asyncio import Redis
        r = Redis(host=config.REDIS_HOST, port=config.REDIS_PORT,
                  db=config.REDIS_DB_BOT_FSM)
        # state_ttl/data_ttl → заброшенные flow-стейты сами протухают (не копятся).
        return RedisStorage(redis=r,
                            state_ttl=config.BOT_FSM_TTL_SEC,
                            data_ttl=config.BOT_FSM_TTL_SEC)
    except Exception as e:
        logging.getLogger("bot").warning(
            "RedisStorage init failed (%s) — fallback MemoryStorage (RAM-утечка на масштабе!)", e)
        return MemoryStorage()


dp = Dispatcher(storage=_build_fsm_storage())


def _own_bot_id() -> int | None:
    """REG-014: id текущего бота из BOT_TOKEN (формат `<bot_id>:<auth>`).
    Используется defense-in-depth в ensure_user — последний рубеж,
    если апдейт-middleware пропустит."""
    token = (config.BOT_TOKEN or "").strip()
    if not token or ":" not in token:
        return None
    try:
        return int(token.split(":", 1)[0])
    except ValueError:
        return None


@dp.update.outer_middleware()
async def _drop_bot_updates(handler, event, data):
    """REG-014: silent-drop апдейтов где from_user.is_bot. Иначе ensure_user
    создаёт запись бота в users (например при @-mention или добавлении в чат).
    Проверяем ВСЕ типы апдейтов, не только Message/Callback — иначе
    chosen_inline_result / message_reaction / chat_join_request могут
    обойти фильтр."""
    candidates = (
        event.message, event.edited_message,
        event.channel_post, event.edited_channel_post,
        event.callback_query, event.inline_query, event.chosen_inline_result,
        event.shipping_query, event.pre_checkout_query,
        event.poll_answer,
        event.chat_member, event.my_chat_member, event.chat_join_request,
        getattr(event, "message_reaction", None),
        getattr(event, "message_reaction_count", None),
    )
    own_bot_id = _own_bot_id()
    for c in candidates:
        if c is None:
            continue
        fu = getattr(c, "from_user", None)
        if not fu:
            continue
        if getattr(fu, "is_bot", False):
            log.info("REG-014 drop update from bot: tg_id=%s username=%s",
                     fu.id, fu.username)
            return
        # Доп. защита: tg_id совпадает с нашим собственным bot_id —
        # тоже дропаем (как будто is_bot=True).
        if own_bot_id and fu.id == own_bot_id:
            log.info("REG-014 drop update from self-bot tg_id=%s", fu.id)
            return
    return await handler(event, data)


async def _try_link_email_account(message: types.Message, link_token: str) -> bool:
    """Привязка TG к email-аккаунту по one-time токену из ЛК.
    Тонкая обёртка над users_store.attach_tg_via_token — единая точка merge-
    логики (используется и /start link_*, и /attach <TOKEN>).
    Возвращает True если cmd_start больше ничего делать не должен."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        result = await users_store.attach_tg_via_token(
            conn,
            sender_tg_id=message.from_user.id,
            sender_username=message.from_user.username or message.from_user.first_name,
            token=link_token,
        )
    await _send_attach_result(message, result)
    # REG-016: после успешного attach/merge bonus_given может поменяться
    # (antifraud OR-merge в attach_tg_via_token). Переустанавливаем per-chat
    # команды чтобы /bonus актуально скрылся / показался.
    if result.get("status") in ("ok", "self"):
        await update_user_commands(message.bot, message.chat.id, message.from_user.id)
    # При expired продолжаем регистрацию TG как обычно (старая совместимость
    # /start link_OLD-TOKEN). При остальных статусах cmd_start завершается.
    return result["status"] != "expired"


async def _send_attach_result(message: types.Message, result: dict) -> None:
    """Форматирует ответ юзеру по статусу attach_tg_via_token."""
    status = result["status"]
    if status == "expired":
        await message.answer(
            "❌ Ссылка устарела или неверна. Откройте кабинет и сгенерируйте новую."
        )
        return
    if status == "already_used":
        await message.answer(
            "⚠️ Эта ссылка уже использована — TG к этому аккаунту уже привязан."
        )
        return
    if status == "support_needed":
        await message.answer(
            "⚠️ На обоих аккаунтах есть баланс. Объединение запрещено.\n\n"
            f"Свяжитесь с поддержкой: {config.SUPPORT_URL}"
        )
        return
    if status == "tg_has_other_email":
        # REG-035: TG-юзер уже привязал свой email — нельзя «угнать» его
        # в другой email-аккаунт через /attach.
        sender_email = result.get("sender_email") or ""
        target_email = result.get("email") or ""
        await message.answer(
            f"⚠️ К этому Telegram уже привязан email "
            f"<code>{sender_email}</code>. Сначала отвяжите его "
            f"в ЛК (⋯ → «Сменить email»), затем повторите /attach.\n\n"
            f"Привязка к <code>{target_email}</code> отклонена.",
            parse_mode="HTML",
        )
        return
    if status == "self":
        email = result.get("email") or ""
        await message.answer(
            f"✅ Вы уже привязаны к этому аккаунту <code>{email}</code>.",
            parse_mode="HTML",
            reply_markup=await menu_kb("main", message.from_user.id),
        )
        return
    if status == "ok":
        email = result.get("email") or ""
        merged = result.get("merged")
        prefix = "✅ <b>Telegram привязан</b>"
        if email:
            prefix += f" к аккаунту <code>{email}</code>"
        prefix += "."
        if merged:
            prefix += "\n\nАккаунты объединены — второй (без баланса) удалён."
        await message.answer(
            prefix + "\n\nДоступные бонусы — в меню ниже.",
            parse_mode="HTML",
            reply_markup=await menu_kb("main", message.from_user.id),
        )
        return
    await message.answer("❌ Не удалось привязать. Попробуйте ещё раз позже.")


# Sprint 3.B.fix9: slash-команды из bot-меню. Каждая просто вызывает соответствующий
# action handler — UX-эквивалент клика по reply-keyboard кнопке.
@dp.message(Command("cabinet"))
async def cmd_cabinet(message: types.Message, bot: Bot, state: FSMContext):
    await state.clear()
    await act_cabinet(message, bot)


@dp.message(Command("balance"))
async def cmd_balance(message: types.Message, bot: Bot, state: FSMContext):
    await state.clear()
    await act_balance(message, bot)


@dp.message(Command("devices"))
async def cmd_devices(message: types.Message, bot: Bot, state: FSMContext):
    await state.clear()
    await act_devices(message, bot)


@dp.message(Command("plans"))
async def cmd_plans(message: types.Message, bot: Bot, state: FSMContext):
    await state.clear()
    await act_plans(message, bot)


@dp.message(Command("help"))
async def cmd_help(message: types.Message, bot: Bot, state: FSMContext):
    await state.clear()
    await act_help(message, bot)


@dp.message(Command("support"))
async def cmd_support(message: types.Message, bot: Bot, state: FSMContext):
    await state.clear()
    await act_support(message, bot)


@dp.message(Command("bonus"))
async def cmd_bonus(message: types.Message, bot: Bot, state: FSMContext):
    await state.clear()
    await act_bonus_subscribe(message, bot)


@dp.message(Command("menu"))
async def cmd_menu(message: types.Message, bot: Bot, state: FSMContext):
    """REG-037: отдельная команда «Главное меню» — показывает баланс,
    устройства, тарифы. Отличается от /start, который запускает
    welcome-flow для новых юзеров."""
    await state.clear()
    await act_main_menu(_EditProxy(message, message.from_user,
                                   screen="main_menu", edit=False), bot)
    # Способ вернуть нижние кнопки, не перезапуская бота: экраны v2 инлайновые,
    # клавиатуру им нести нечем (см. _ensure_menu_keyboard).
    if await _bot_v2(message.from_user.id):
        await _ensure_menu_keyboard(bot, message.chat.id, message.from_user.id)


@dp.message(Command("invite"))
async def cmd_invite(message: types.Message, bot: Bot, state: FSMContext):
    await state.clear()
    await act_invite_friend(message, bot)


@dp.message(Command("unlock"))
async def cmd_unlock(message: types.Message, bot: Bot, state: FSMContext):
    """Разблокировать текущий IP для входа в админку из любого места. Гейт —
    ADMIN_UNLOCK_TG_IDS (.env). Выдаёт одноразовую ссылку; открыть её С ТОГО же
    устройства/сети, откуда будешь заходить в админку (ловит реальный IP)."""
    await state.clear()
    from stores import admin_unlock
    uid = message.from_user.id if message.from_user else 0
    if not config.ADMIN_UNLOCK_ENABLED or not admin_unlock.tg_allowed(uid, config.ADMIN_UNLOCK_TG_IDS):
        # Чужим/при выключенной фиче — как нераспознанная команда (не светим /unlock).
        await _answer_msg(message, "unknown_message")
        return
    token = await admin_unlock.issue_token(uid)
    base = (config.MAIN_DOMAIN or "").strip().rstrip("/")
    link = f"https://{base}/unlock/{token}"
    tier_hint = " + код из письма" if admin_unlock.clamp_tier(config.ADMIN_UNLOCK_TIER) == 1 else ""
    await message.answer(
        "🔓 <b>Разблокировка входа в админку</b>\n\n"
        "Открой ссылку <b>с того устройства/сети, откуда будешь заходить в админку</b> "
        f"(IP должен совпасть):\n{link}\n\n"
        f"Ссылка одноразовая, {config.ADMIN_UNLOCK_TOKEN_TTL_MIN} мин. После неё — вход на "
        f"/admin/login (пароль{tier_hint}), доступ {max(1, config.ADMIN_UNLOCK_TTL_HOURS)} ч.\n"
        "Снять все разблокировки — /lock.",
        parse_mode="HTML", disable_web_page_preview=True)


@dp.message(Command("lock"))
async def cmd_lock(message: types.Message, bot: Bot, state: FSMContext):
    """Снять ВСЕ разблокировки IP админки сразу (парный к /unlock)."""
    await state.clear()
    from stores import admin_unlock
    uid = message.from_user.id if message.from_user else 0
    if not config.ADMIN_UNLOCK_ENABLED or not admin_unlock.tg_allowed(uid, config.ADMIN_UNLOCK_TG_IDS):
        await _answer_msg(message, "unknown_message")   # чужим — не светим /lock
        return
    r = await admin_unlock.clear_all()
    await message.answer("🔒 Все разблокировки IP сняты." if r.get("ok")
                         else "Не удалось снять разблокировки (см. логи sihabot).")


# ─────────── бот v2: гейт раскатки + оферта ───────────
async def _bot_v2(tg_id: int | None, user_id: int | None = None) -> bool:
    """Показывать ли ЭТОМУ юзеру новый бот (оферта, новый экран оплаты, меню).

    Один механизм со списком способов оплаты — `utils.rollout_on`: пусто →
    никому (бот работает как раньше), `all` → всем, иначе список id. Совпадает
    и tg_id, и user_id — владельцу не нужно помнить, какой номер где.
    """
    return utils.rollout_on(config.BOT_V2_USERS, user_id, tg_id)


async def _tg_user_exists(tg_id: int) -> bool:
    """Есть ли уже запись юзера (в т.ч. soft-deleted — он условия уже принимал)."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        return bool(await conn.fetchval(
            "SELECT 1 FROM users WHERE tg_id = $1", int(tg_id)))


async def _send_offer(message: types.Message, bot: Bot,
                      invited_by: int | None) -> None:
    """Экран оферты: баннер + условия + «Принимаю»/«Не принимаю».

    Аккаунта ещё НЕТ — он создаётся только в обработчике «Принимаю»
    (реферер несём в callback_data, чтобы не плодить состояние)."""
    fu = message.from_user
    terms_url, privacy_url = bc.legal_urls(config.CABINET_BASE_URL)
    text = await msg("offer_prompt", full_name=_tg_full_name(fu),
                     terms_url=terms_url, privacy_url=privacy_url)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_inline_btn(text="✅ Принимаю",
                     callback_data=f"offer:ok:{invited_by or ''}", style="primary")],
        [InlineKeyboardButton(text="❌ Не принимаю", callback_data="offer:no")],
    ])
    if not await _send_banner(bot, message.chat.id, caption=text, reply_markup=kb):
        await bot.send_message(message.chat.id, text, reply_markup=kb,
                               parse_mode="HTML", disable_web_page_preview=True)


async def _send_banner(bot: Bot, chat_id: int, *, caption: str | None = None,
                       reply_markup: InlineKeyboardMarkup | None = None) -> bool:
    """Баннер SIHA VPN на экране приветствия/оферты. Ключ пуст → наш бренд-баннер,
    `off` → без баннера; Telegram не принял картинку → просто пропускаем (экран
    важнее баннера).

    С `caption` баннер и текст экрана уходят ОДНИМ сообщением (видео с подписью
    и инлайн-кнопками под ним) — так это выглядит у других ботов, и «Принимаю»
    на оферте удаляет весь экран, а не только текст. Возвращает True, если
    подпись УШЛА вместе с баннером; False — если текст надо отправить отдельным
    сообщением (баннера нет, подпись не влезла в лимит Telegram или отправка
    медиа не удалась).
    """
    url = bc.banner_url(config.BOT_WELCOME_BANNER, config.CABINET_BASE_URL,
                        brand.asset_version("bot-banner.mp4"))
    kind = bc.banner_kind(url)
    if not kind:
        return False
    cap = caption if bc.banner_caption_fits(caption) else None
    if caption and cap is None:
        # Текст экрана правится в админке (bot_messages) и мог перерасти лимит
        # подписи — экран распадётся на два сообщения, причину видно в логе.
        log.warning("Текст экрана не влез в подпись баннера (%d > %d) — "
                    "шлём двумя сообщениями",
                    len(caption.encode("utf-16-le")) // 2,
                    bc.BANNER_CAPTION_LIMIT)
    try:
        send = bot.send_animation if kind == "animation" else bot.send_photo
        await send(chat_id, url, caption=cap, parse_mode="HTML" if cap else None,
                   reply_markup=reply_markup if cap else None)
        return cap is not None
    except Exception as e:
        log.warning("Баннер приветствия не отправлен (%s): %s", url, e)
        return False


@dp.callback_query(F.data.startswith("offer:ok"))
async def cb_offer_accept(callback: types.CallbackQuery, bot: Bot):
    """Согласие с условиями → ТОЛЬКО ТЕПЕРЬ создаём аккаунт."""
    raw = callback.data.split(":", 2)[2] if callback.data.count(":") >= 2 else ""
    try:
        invited_by = int(raw) if raw else None
    except ValueError:
        invited_by = None
    await callback.answer()
    try:
        await callback.message.delete()
    except Exception:
        pass
    await _register_new_tg_user(callback.message, invited_by=invited_by,
                                from_user=callback.from_user, bot=bot,
                                show_banner=False)


@dp.callback_query(F.data == "offer:no")
async def cb_offer_decline(callback: types.CallbackQuery, bot: Bot):
    await callback.answer()
    try:
        await callback.message.delete()
    except Exception:
        pass
    await bot.send_message(callback.message.chat.id, await msg("offer_declined"),
                           parse_mode="HTML")


# Текст служебного сообщения, которым ставится нижняя reply-клавиатура.
_MENU_KB_HINT = "🌐 Кабинет · ⌘ меню"


async def _ensure_menu_keyboard(b: Bot, chat_id: int, tg_id: int) -> None:
    """Поставить нижнюю reply-клавиатуру в боте v2 (кнопки навигации).

    У одного сообщения разметка либо inline-, либо reply-, а экраны v2 —
    инлайновые (часто ещё и медиа), поэтому носителя у клавиатуры нет: у
    юзера v2 нижних кнопок не было вовсе (боевой дек-2026). Шлём служебное
    сообщение с клавиатурой — и ОСТАВЛЯЕМ его (режим `message`, дефолт):
    удаление формально клавиатуру не уносит, но кнопка «не успевает
    появиться» (владелец, дек-2026), поэтому `silent` (send+delete) —
    только явный выбор. Режим — `BOT_MENU_KEYBOARD_V2`
    (`bot_content.menu_keyboard_mode`), `off` выключает вовсе.
    Fail-soft: любая ошибка Telegram не трогает сам экран.
    """
    mode = bc.menu_keyboard_mode(getattr(config, "BOT_MENU_KEYBOARD_V2", ""))
    if mode == "off":
        return
    try:
        m = await b.send_message(chat_id, _MENU_KB_HINT,
                                 reply_markup=await menu_kb("main", tg_id))
    except Exception as e:                      # noqa: BLE001 — экран важнее меню
        log.warning("menu-keyboard: не поставил клавиатуру chat=%s: %s: %s",
                    chat_id, type(e).__name__, e)
        return
    if mode != "silent":
        return
    try:
        await b.delete_message(chat_id, m.message_id)
    except Exception as e:                      # noqa: BLE001 — останется как в `message`
        log.debug("menu-keyboard: подсказку не удалил: %s: %s", type(e).__name__, e)


async def _register_new_tg_user(
    message: types.Message,
    invited_by: int | None = None,
    *,
    from_user: types.User | None = None,
    bot: Bot | None = None,
    show_banner: bool = True,
) -> None:
    """Регистрация нового TG-юзера (или оживление soft-deleted): ensure_user
    обрабатывает оба случая корректно (UPDATE по tg_id оживляет, INSERT
    для новой записи). bonus_given сохраняется при soft-delete — повторный
    subscribe-бонус не выдаст; balance уже обнулён в soft_delete_user.

    BUG-9 fix: для callback'ов передавайте from_user=callback.from_user и
    bot=bot. Иначе fallback на message.from_user, который для callback.message
    = сам бот → REG-014 guard в ensure_user раняет handler. REG-012/014/016.
    """
    fu = from_user or message.from_user
    b = bot or message.bot
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        user_id, is_new = await ensure_user_ex(
            conn, fu.id, fu.username or fu.first_name, _tg_full_name(fu),
        )
        new_referral_user_id: int | None = None
        # Реф-атрибуция (окт-2026): единый хелпер users_store.attribute_referral —
        # cap КРОМЕ партнёров, self-guard, write-when-NULL (без перезатирания). Раньше
        # (REG-046) реф писался ТОЛЬКО новому юзеру (is_new) → реактивированный/
        # существующий без реферера терял привязку. Теперь ставим всем с invited_by IS
        # NULL. Промо-код-путь не ломается (тоже IS NULL, first-writer-wins).
        if invited_by is not None:
            new_referral_user_id = await users_store.attribute_referral(
                conn, user_id, invited_by)
    # REG-043 рефералка v2: уведомление инвайтеру об успешной регистрации.
    # Только если invited_by реально проставлен в этом вызове. Вне tx —
    # нотификация делает сетевой запрос, не должна блокировать commit.
    if new_referral_user_id is not None:
        try:
            from stores import notifications

            await notifications.notify_ref_registered(
                int(invited_by), int(new_referral_user_id),
            )
        except Exception as e:
            log.warning("notify_ref_registered fail (inviter=%s, ref=%s): %s",
                        invited_by, new_referral_user_id, e)
    # REG-016: ensure_user мог оживить soft-deleted юзера у которого
    # bonus_given=TRUE. update_user_commands ДО ensure_user видел старый
    # SELECT (is_deleted=TRUE → bonus_given считался FALSE) → /bonus
    # «залипал» в чат-меню. Переустанавливаем команды по актуальному
    # состоянию ПОСЛЕ ensure_user.
    await update_user_commands(b, message.chat.id, fu.id)
    # Меню-кнопка «🌐 Кабинет» у поля ввода → Main Mini App (inline, initData-auth).
    await _set_site_menu_button(b, message.chat.id)
    full_name = fu.full_name if hasattr(fu, "full_name") else (
        (fu.first_name or "") + ((" " + fu.last_name) if fu.last_name else "")
    )
    # Баннер SIHA VPN на экране приветствия (бот v2). После оферты его уже
    # показали на экране согласия — второй раз не шлём. Отправка — НИЖЕ,
    # вместе с текстом: баннер и приветствие уходят одним сообщением.
    v2 = await _bot_v2(fu.id, user_id)
    want_banner = bool(show_banner and v2)
    text = await msg("welcome", full_name=full_name)
    # Мод-режим: bonus_subscribe-кнопку из редактируемого текста показываем ТОЛЬКО в cpa
    # (в sub_trial/revshare баланс-бонусы off → прячем, как act_main_menu:3703). Оффер-текст
    # 100₽ тоже добавляется кодом по режиму (не вшит в текст) — _welcome_bonus_offer_text.
    skip = None if config.balance_bonus_enabled() else {"bonus_subscribe"}
    text, inline_kb = extract_inline_buttons(text, skip_actions=skip)
    text += _welcome_bonus_offer_text()  # cpa → оффер 100₽; sub_trial/revshare → пусто
    rows = list(inline_kb.inline_keyboard) if inline_kb else []
    # sub_trial: заметная кнопка «Получить пробный доступ» первой строкой welcome
    # (только новым с go-live, кто ещё не получал — см. trial_store.user_trial_state).
    trial_row = await _trial_button_row(fu.id)
    if trial_row:
        rows.insert(0, trial_row)
    inline_kb = InlineKeyboardMarkup(inline_keyboard=rows)
    if inline_kb:
        # Welcome с инлайн-кнопками (бонус-оффер) — одним сообщением; при
        # баннере это ОДНО сообщение «видео + подпись + кнопки».
        if not (want_banner and await _send_banner(
                b, message.chat.id, caption=text, reply_markup=inline_kb)):
            if want_banner:
                await _send_banner(b, message.chat.id)
            await b.send_message(message.chat.id, text, reply_markup=inline_kb,
                                 parse_mode="HTML", disable_web_page_preview=True)
        # Служебная подсказка «🌐 Кабинет · ⌘ меню» — НЕ-inline сообщение,
        # которым ставится нижняя reply-клавиатура (у неё нет другого носителя:
        # у одного сообщения либо inline-, либо reply-разметка).
        # ⚠️ В боте v2 её НЕ шлём: экран приветствия должен быть ОДНИМ
        # сообщением (владелец, дек-2026: «всё равно два сообщения»), а нижнее
        # меню v2 — одна кнопка «Главное меню», её поставит любой следующий
        # экран бота (разделы и так живут инлайн-кнопками).
        if not v2:
            await b.send_message(message.chat.id, _MENU_KB_HINT,
                                 reply_markup=await menu_kb("main", fu.id))
        else:
            # …но САМА клавиатура нужна и в v2 (кнопки навигации): ставим её
            # служебным сообщением, которое тут же удаляем — экран остаётся одним.
            await _ensure_menu_keyboard(b, message.chat.id, fu.id)
    else:
        if want_banner:
            await _send_banner(b, message.chat.id)
        await b.send_message(message.chat.id, text,
                             reply_markup=await menu_kb("main", fu.id),
                             parse_mode="HTML", disable_web_page_preview=True)


@dp.message(Command("start"))
async def cmd_start(message: types.Message, bot: Bot, state: FSMContext):
    await state.clear()
    # Sprint 3.B.fix11: обновляем per-chat меню (dynamic /bonus).
    await update_user_commands(bot, message.chat.id, message.from_user.id)
    args = message.text.split()
    arg = args[1] if len(args) > 1 else ""

    # Привязка TG к email-аккаунту через one-time token
    if arg.startswith("link_"):
        linked = await _try_link_email_account(message, arg[len("link_"):])
        if linked:
            return
        # При expired — продолжаем обычный flow ниже (зарегистрируем TG-юзера).

    # Реферал
    invited_by = None
    if arg.startswith("ref_"):
        short = arg[len("ref_"):].strip().upper()
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            # Резолвим одновременно user_id + tg_id инвайтера. tg_id нужен
            # для КОРРЕКТНОГО self-guard: сравнение inviter.user_id с
            # message.from_user.id (это tg_id!) работало только для
            # legacy юзеров, у которых user_id == tg_id. Для новых после
            # REG-025/029 (user_id из sequence) сравнение всегда True.
            inviter_row = await conn.fetchrow(
                "SELECT user_id, tg_id FROM users "
                "WHERE user_short = $1 AND is_deleted = FALSE",
                short,
            )
            existing_uid = await conn.fetchval(
                "SELECT user_id FROM users "
                "WHERE tg_id = $1 AND is_deleted = FALSE",
                message.from_user.id,
            )
        if inviter_row:
            inv_uid = int(inviter_row["user_id"])
            inv_tg = int(inviter_row["tg_id"]) if inviter_row["tg_id"] else None
            # 1) Self-ref: юзер пришёл по своей же ссылке. Показываем
            #    объяснение и уходим — welcome ему не нужен, он существующий.
            if inv_tg is not None and inv_tg == message.from_user.id:
                log.info("Self-referral by tg=%s (short=%s)",
                         message.from_user.id, short)
                await _answer_msg(message, "ref_self_not_allowed",
                                  fallback_menu="main")
                return
            # 2) Юзер уже зарегистрирован. Раньше (REG-046) ref игнорился совсем;
            #    теперь атрибутируем, если реферер ещё НЕ задан (пришёл по ссылке,
            #    но раньше уже открыл бота). Уже есть реферер / cap / self → None.
            if existing_uid is not None:
                async with pool.acquire() as conn:
                    _nr = await users_store.attribute_referral(
                        conn, existing_uid, inv_uid)
                if _nr is not None:
                    log.info("Ref attributed to existing user tg=%s (inviter=%s)",
                             message.from_user.id, inv_uid)
                    try:
                        from stores import notifications
                        await notifications.notify_ref_registered(
                            int(inv_uid), int(_nr))
                    except Exception as e:
                        log.warning("notify_ref_registered (existing) fail: %s", e)
                    await _answer_msg(message, "ref_attributed_existing",
                                      fallback_menu="main")
                else:
                    await _answer_msg(message, "ref_existing_user_only_new",
                                      fallback_menu="main")
                return
            invited_by = inv_uid
    elif arg and not arg.startswith("link_"):
        # legacy: старые ссылки с числовым user_id.
        # Self-guard здесь тоже сравнивает user_id с tg_id — оставляем
        # как есть, потому что этот путь работал только с историческими
        # юзерами (user_id == tg_id) и после compact_user_ids фактически
        # мёртвый: числовой аргумент из старой ссылки не найдёт нового
        # инвайтера (legacy user_ids ушли из sequence).
        try:
            invited_by = int(arg)
            if invited_by == message.from_user.id:
                invited_by = None
        except ValueError:
            pass

    # UX: без лишних кликов — /start СРАЗУ создаёт ЛК (без экрана выбора
    # «Создать / Привязать»). Привязка существующего email-кабинета остаётся
    # через: deep-link из ЛК (start=link_… выше), скрытую команду /attach <token>
    # и слияние 2 ЛК (users_store.attach_tg_via_token, balance-правила).
    # REG-012: soft-deleted юзер оживляется внутри _register_new_tg_user
    # (ensure_user, bonus_given сохранён).
    # Бот v2: НОВОМУ юзеру сначала оферта — аккаунт заведём после «Принимаю».
    if (config.BOT_OFFER_ENABLED and await _bot_v2(message.from_user.id)
            and not await _tg_user_exists(message.from_user.id)):
        await _send_offer(message, bot, invited_by)
        return
    await _register_new_tg_user(message, invited_by=invited_by)


@dp.message(Command("attach"))
async def cmd_attach(message: types.Message, state: FSMContext):
    """Привязка существующего email-кабинета к этому TG. Поддерживает merge —
    если у TG уже есть свой ЛК, при одном из двух аккаунтов без баланса
    второй удаляется, identifier'ы объединяются."""
    await state.clear()
    parts = (message.text or "").split(maxsplit=1)
    token = parts[1].strip() if len(parts) > 1 else ""
    if not token:
        await message.answer(
            "Использование: <code>/attach &lt;TOKEN&gt;</code>\n\n"
            "Команду можно получить в кабинете на sihavpn.site:\n"
            "⋯ → «Привязать Telegram» → «Скопировать команду».",
            parse_mode="HTML",
        )
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        result = await users_store.attach_tg_via_token(
            conn,
            sender_tg_id=message.from_user.id,
            sender_username=message.from_user.username or message.from_user.first_name,
            token=token,
        )
    await _send_attach_result(message, result)


async def _open_promo_fsm(message: types.Message, state: FSMContext) -> None:
    """Открывает FSM ожидания промокода. Единый путь для callback-кнопки
    «промо:enter» и для admin-вставленной [[…|cmd:promo]] в тексте сообщения
    (тот же activation-flow, что /promo → _try_activate_promo)."""
    await state.set_state(PromoActivate.waiting_code)
    await message.answer(
        "🎫 <b>Активация промокода</b>\n\n"
        "Отправь код одним сообщением (латиница A-Z и цифры).\n\n"
        "Отмена: /cancel",
        parse_mode="HTML",
        reply_markup=_home_kb(),
    )


@dp.callback_query(F.data == "promo:enter")
async def cb_promo_enter(callback: types.CallbackQuery, state: FSMContext):
    """Кнопка «🎫 Ввести промокод» (welcome/главное меню) → FSM ожидания кода.
    Тот же путь активации, что /promo (cmd_promo_receive → _try_activate_promo)."""
    await _open_promo_fsm(callback.message, state)
    await callback.answer()


@dp.message(Command("promo"))
async def cmd_promo(message: types.Message, state: FSMContext):
    """П.13: /promo — просит ввести текст промокода. Активация — общий
    promo_store.activate (тот же ACID + advisory lock + 6h cooldown что и веб)."""
    await state.clear()
    parts = (message.text or "").split(maxsplit=1)
    inline_code = parts[1].strip() if len(parts) > 1 else ""
    if inline_code:
        # /promo XXXXX — активируем сразу, без FSM.
        await _try_activate_promo(message, inline_code)
        return
    await state.set_state(PromoActivate.waiting_code)
    await message.answer(
        "🎫 <b>Активация промокода</b>\n\n"
        "Отправь код одним сообщением (латиница A-Z и цифры).\n\n"
        "Отмена: /cancel",
        parse_mode="HTML",
        reply_markup=_home_kb(),
    )


@dp.message(PromoActivate.waiting_code)
async def cmd_promo_receive(message: types.Message, state: FSMContext):
    """Получили текст промокода в состоянии ожидания. /cancel → выход."""
    text = (message.text or "").strip()
    if text.lower() in ("/cancel", "отмена", "cancel"):
        await state.clear()
        await message.answer("Отменено.")
        return
    await state.clear()
    await _try_activate_promo(message, text)


async def _try_activate_promo(message: types.Message, code: str) -> None:
    """Активация с обработкой всех PromoError-статусов. Общая логика для
    inline /promo XXXX и FSM-flow."""
    from stores import promo_store

    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            # Гарантируем что юзер существует в БД (для тех кто /promo раньше /start).
            user_id, _is_new = await ensure_user_ex(
                conn,
                message.from_user.id,
                message.from_user.username or message.from_user.first_name or "",
            )
            # Партнёрка: партнёрский код — реферал + бонус-подписка (без денег на баланс).
            # Есть активное устройство → продлеваем его (стек дней, дефолт по ТЗ), иначе —
            # новое устройство. Ссылку/выбор приложения юзер берёт в разделе устройств.
            _pk = await promo_store.code_kind(conn, code)
            if _pk in ("partner", "gift"):
                # Промо-подписка: партнёрский код (реферал+бонус) или подарочный (фикс. дата).
                # Bug A fix: продлеваем ТОЛЬКО бонусные устройства (is_bonus=TRUE) и только по
                # ЯВНОМУ выбору. Есть бонусные → выбор «продлить / создать»; нет → сразу новое
                # (без ложного «продлено»). Раньше авто-продлевал любое не-на-паузе → врал.
                try:
                    if _pk == "gift":
                        info = await promo_store.validate_gift_code(conn, user_id, code)
                    else:
                        info = await promo_store.validate_partner_code(conn, user_id, code)
                except promo_store.PromoError as e:
                    await message.answer(f"❌ {e.msg}", reply_markup=_home_kb())
                    return
                # Защита от дурака (окт-2026). Чистая promo_store.eligible_bonus_for_extend
                # отбирает АКТИВНЫЕ (expires_at NULL/будущее) и НЕ на паузе бонусные подписки
                # (пауза = конвертированная платная → промо не воскрешает её бесплатно; боевой
                # кейс: клиент продлил промокодом месячную СВОБОДУ на паузе). Дальше:
                #   • 0 кандидатов → сразу НОВАЯ промо-подписка (вопрос не задаём — продлевать
                #     нечего);
                #   • ≥1 кандидат → спрашиваем «Создать новую / Продлить существующую». Новую →
                #     новое устройство; Продлить → если 1 кандидат: подтверждение → продление,
                #     если 2+: выбор какую → подтверждение → продление (шаги в promo:pexlist/
                #     promo:pext/promo:pextc). Промокод здесь НЕ расходуем.
                bonus_devs = await conn.fetch(
                    "SELECT id, device_short, name, expires_at, is_paused, created_at "
                    "FROM devices WHERE user_id = $1 "
                    "AND COALESCE(is_bonus, FALSE) = TRUE "
                    "ORDER BY created_at ASC",
                    user_id,
                )
                eligible = promo_store.eligible_bonus_for_extend(bonus_devs)
                if eligible:
                    if len(eligible) == 1:
                        _q = (f"У тебя есть активная бонусная подписка. Продлить её этим "
                              f"промокодом или создать новую подписку на {info['days']} дн.?")
                    else:
                        _q = (f"У тебя есть активные бонусные подписки. Продлить одну из них "
                              f"этим промокодом или создать новую на {info['days']} дн.?")
                    await message.answer(_q, reply_markup=_promo_new_or_extend_kb(code))
                    return
                # 0 активных бонусных → продлевать нечего → сразу новая промо-подписка.
                try:
                    pres = await _activate_partner_or_gift(conn, user_id, code)
                except promo_store.PromoError as e:
                    await message.answer(f"❌ {e.msg}", reply_markup=_home_kb())
                    return
                await message.answer(
                    f"✅ <b>Промокод активирован!</b>\n\n"
                    f"Бонусная подписка добавлена — <b>{pres['days']} дн.</b>\n"
                    f"Открой раздел «Мои подписки» — там ссылка и выбор приложения.",
                    parse_mode="HTML",
                    reply_markup=_home_kb(),
                )
                return
            try:
                result = await promo_store.activate(conn, user_id, code)
            except promo_store.PromoError as e:
                await message.answer(f"❌ {e.msg}", reply_markup=_home_kb())
                return
        credited = int(result["bonus_credited"])
        await message.answer(
            f"✅ <b>Промокод активирован!</b>\n\n"
            f"Начислено: <b>+{credited}₽</b> на бонусный баланс\n"
            f"Код: <code>{result['code']}</code>",
            parse_mode="HTML",
            reply_markup=_home_kb(),
        )
    except Exception:
        log.exception("promo activate failed uid=%s", message.from_user.id)
        await message.answer("❌ Внутренняя ошибка. Попробуй позже.", reply_markup=_home_kb())


async def _activate_partner_or_gift(conn, user_id, code, *, extend_device_id=None):
    """Активировать промокод-подписку по его типу: партнёрский (реферал+бонус) или
    подарочный (фикс. дата). Общий путь для бот-выбора «продлить/создать»."""
    from stores import promo_store
    kind = await promo_store.code_kind(conn, code)
    if kind == "gift":
        return await promo_store.activate_gift_code(
            conn, user_id, code, extend_device_id=extend_device_id)
    return await promo_store.activate_partner_code(
        conn, user_id, code, extend_device_id=extend_device_id)


def _promo_dev_label(d) -> str:
    """Короткая подпись бонусной подписки для кнопки выбора продления:
    4-симв. идентификатор + дата окончания (или «бессрочно»). Fail-soft по дате."""
    short = d.get("device_short") or "—"
    exp = d.get("expires_at")
    try:
        when = f"до {exp.strftime('%d.%m.%Y')}" if exp is not None else "бессрочно"
    except Exception:
        when = "бессрочно"
    return f"{short} · {when}"


def _promo_new_or_extend_kb(code: str) -> InlineKeyboardMarkup:
    """Верхний вопрос при ≥1 активной бонусной: продлить существующую ИЛИ создать новую.
    «Продлить» → promo:pexlist (далее 1→подтверждение / 2+→выбор); «Новая» → promo:pnew."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [_inline_btn(text="➕ Продлить существующую", style="success",
                     callback_data=f"promo:pexlist:{code}")],
        [_inline_btn(text="🆕 Создать новую подписку", callback_data=f"promo:pnew:{code}")],
    ])


def _promo_extend_choice_kb(code: str, devices) -> InlineKeyboardMarkup:
    """Выбор при 2+ активных бонусных (после «Продлить существующую»): КАКУЮ подписку
    продлить. Каждая кнопка → экран подтверждения (cb_promo_extend). Плюс «создать новую»
    как escape-hatch (эквивалент верхнего «Новая»)."""
    rows = [[_inline_btn(text=f"➕ {_promo_dev_label(d)}",
                         callback_data=f"promo:pext:{code}:{d.get('device_short')}",
                         style="success")]
            for d in devices]
    rows.append([_inline_btn(text="🆕 Создать новую подписку",
                             callback_data=f"promo:pnew:{code}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data.startswith("promo:pexlist:"))
async def cb_promo_extend_list(callback: types.CallbackQuery, bot: Bot):
    """«Продлить существующую» на верхнем вопросе → если активная бонусная ОДНА, сразу
    показываем ПОДТВЕРЖДЕНИЕ её продления; если 2+ — показываем ВЫБОР какую (далее
    подтверждение). Промокод здесь НЕ расходуем (это на финале promo:pextc)."""
    from stores import promo_store
    try:
        _, _, code = callback.data.split(":", 2)
    except ValueError:
        await callback.answer()
        return
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            user_id = await ensure_user(conn, callback.from_user.id,
                                        callback.from_user.username or callback.from_user.first_name)
            bonus_devs = await conn.fetch(
                "SELECT id, device_short, name, expires_at, is_paused, created_at "
                "FROM devices WHERE user_id = $1 AND COALESCE(is_bonus, FALSE) = TRUE "
                "ORDER BY created_at ASC", user_id)
    except Exception as e:
        log.exception("promo extend list fail uid=%s: %s", callback.from_user.id, e)
        await callback.answer("Ошибка. Попробуй позже.", show_alert=True)
        return
    eligible = promo_store.eligible_bonus_for_extend(bonus_devs)
    if not eligible:
        # Пока думал — все подписки истекли/встали на паузу. Продлевать нечего.
        await callback.answer(
            "Нет активных бонусных подписок для продления. Создай новую.", show_alert=True)
        return
    if len(eligible) == 1:
        short = eligible[0]["device_short"]
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [_inline_btn(text="✅ Да, продлить", style="success",
                         callback_data=f"promo:pextc:{code}:{short}")],
            [_inline_btn(text="❌ Отмена", style="danger", callback_data="cmd:main_menu")],
        ])
        await callback.message.edit_text(
            f"Точно продлить бонусную подписку <b>{short}</b> этим промокодом?",
            parse_mode="HTML", reply_markup=kb)
        await callback.answer()
        return
    # 2+ активных → выбор какую (затем подтверждение).
    await callback.message.edit_text(
        "Выбери, какую бонусную подписку продлить этим промокодом:",
        reply_markup=_promo_extend_choice_kb(code, eligible))
    await callback.answer()


@dp.callback_query(F.data.startswith("promo:pext:"))
async def cb_promo_extend(callback: types.CallbackQuery, bot: Bot):
    """Выбор КОНКРЕТНОЙ бонусной подписки (из 2+) → показываем ПОДТВЕРЖДЕНИЕ «точно эту?»
    (защита от дурака — не продлить не ту по невнимательности). Само продление — в
    cb_promo_extend_confirmed (promo:pextc)."""
    try:
        _, _, code, short = callback.data.split(":", 3)
    except ValueError:
        await callback.answer()
        return
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            user_id = await ensure_user(conn, callback.from_user.id,
                                        callback.from_user.username or callback.from_user.first_name)
            # Валидируем годность ДО показа подтверждения (на случай устаревшей кнопки):
            # продлить можно ТОЛЬКО активную НЕ на паузе бонусную (на паузе =
            # платная/конвертированная — промо её бесплатно не воскрешает).
            dev = await conn.fetchrow(
                "SELECT device_short FROM devices WHERE user_id = $1 AND device_short = $2 "
                "AND COALESCE(is_bonus, FALSE) = TRUE "
                "AND COALESCE(is_paused, FALSE) = FALSE "
                "AND (expires_at IS NULL OR expires_at > NOW())", user_id, short)
    except Exception as e:
        log.exception("promo extend pick fail uid=%s: %s", callback.from_user.id, e)
        await callback.answer("Ошибка. Попробуй позже.", show_alert=True)
        return
    if not dev:
        await callback.answer(
            "Эту подписку уже нельзя продлить (на паузе/истекла). Выбери другую.",
            show_alert=True)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_inline_btn(text="✅ Да, продлить эту", style="success",
                     callback_data=f"promo:pextc:{code}:{short}")],
        [_inline_btn(text="❌ Отмена", style="danger", callback_data="cmd:main_menu")],
    ])
    await callback.message.edit_text(
        f"Точно продлить бонусную подписку <b>{dev['device_short']}</b> этим промокодом?",
        parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("promo:pextc:"))
async def cb_promo_extend_confirmed(callback: types.CallbackQuery, bot: Bot):
    """Шаг 2/2: ПОДТВЕРЖДЁННОЕ продление выбранной бонусной подписки промокодом.
    Повторно валидирует годность (устаревшая/подделанная кнопка) и расходует промокод."""
    from stores import promo_store
    try:
        _, _, code, short = callback.data.split(":", 3)
    except ValueError:
        await callback.answer()
        return
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            user_id = await ensure_user(conn, callback.from_user.id,
                                        callback.from_user.username or callback.from_user.first_name)
            dev = await conn.fetchrow(
                "SELECT id FROM devices WHERE user_id = $1 AND device_short = $2 "
                "AND COALESCE(is_bonus, FALSE) = TRUE "
                "AND COALESCE(is_paused, FALSE) = FALSE "
                "AND (expires_at IS NULL OR expires_at > NOW())", user_id, short)
            if not dev:
                await callback.answer(
                    "Эту подписку уже нельзя продлить (на паузе/истекла).", show_alert=True)
                return
            pres = await _activate_partner_or_gift(
                conn, user_id, code, extend_device_id=dev["id"])
    except promo_store.PromoError as e:
        await callback.answer(e.msg, show_alert=True)
        return
    except Exception as e:
        log.exception("promo extend confirm fail uid=%s: %s", callback.from_user.id, e)
        await callback.answer("Ошибка. Попробуй позже.", show_alert=True)
        return
    await callback.message.edit_text(
        f"✅ Бонусная подписка {short} продлена на <b>{pres['days']} дн.</b>",
        parse_mode="HTML", reply_markup=_home_kb())
    await callback.answer()


@dp.callback_query(F.data.startswith("promo:pnew:"))
async def cb_promo_new(callback: types.CallbackQuery, bot: Bot):
    """Bug A / Feature E: создать НОВОЕ бонусное устройство по промокоду."""
    from stores import promo_store
    try:
        _, _, code = callback.data.split(":", 2)
    except ValueError:
        await callback.answer()
        return
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            user_id = await ensure_user(conn, callback.from_user.id,
                                        callback.from_user.username or callback.from_user.first_name)
            pres = await _activate_partner_or_gift(conn, user_id, code)
    except promo_store.PromoError as e:
        await callback.answer(e.msg, show_alert=True)
        return
    except Exception as e:
        log.exception("promo new fail uid=%s: %s", callback.from_user.id, e)
        await callback.answer("Ошибка. Попробуй позже.", show_alert=True)
        return
    await callback.message.edit_text(
        f"✅ <b>Промокод активирован!</b>\n\n"
        f"Бонусная подписка добавлена — <b>{pres['days']} дн.</b>\n"
        f"Открой раздел «Мои подписки» — там ссылка и выбор приложения.",
        parse_mode="HTML", reply_markup=_home_kb())
    await callback.answer()


@dp.callback_query(F.data == "check_sub_bonus")
async def callback_check_sub_bonus(callback: types.CallbackQuery, bot: Bot):
    """REG-026: try/except поверх логики бонуса. Раньше любая DB-ошибка
    (permission denied / lock-таймаут / etc) всплывала до dispatcher
    и юзер видел модалку «Ошибка обработки»."""
    try:
        await _callback_check_sub_bonus_impl(callback, bot)
    except Exception as e:
        log.exception("callback_check_sub_bonus failed uid=%s: %s",
                      callback.from_user.id, e)
        try:
            await callback.answer("Не удалось выдать бонус. Попробуйте позже.",
                                  show_alert=True)
        except Exception:
            pass


async def _callback_check_sub_bonus_impl(callback: types.CallbackQuery, bot: Bot):
    if not await check_channel_subscription(bot, callback.from_user.id):
        await callback.answer("❌ Вы ещё не подписались на канал!", show_alert=True)
        return
    # Sprint 1.C: lock + повторная проверка bonus_given под lock'ом —
    # защита от двойного бонуса при двух быстрых кликах.
    pool = await db.get_pool()
    bonus_granted = False
    async with pool.acquire() as conn:
        user_id = await ensure_user(conn, callback.from_user.id,
                                    callback.from_user.username or callback.from_user.first_name)
        async with conn.transaction():
            await db.lock_user(conn, user_id)
            already_locked = await conn.fetchval(
                "SELECT bonus_given FROM users WHERE user_id = $1",
                user_id,
            )
            # REG-042 antifraud для TG-бонуса под lock'ом — только tg-канал.
            if not already_locked:
                already_locked = await users_store.identity_received_bonus(
                    conn, "tg", callback.from_user.id,
                )
            # welcome_bonus_amount()==0 в режиме sub_trial → бонус не выдаём
            # (оффер и так скрыт; это защита от /bonus вручную / стухшей кнопки).
            if not already_locked and welcome_bonus_amount() > 0:
                amount = welcome_bonus_amount()
                await users_store.add_balance(
                    conn, user_id, amount,
                    "Бонус за подписку", "Подписка на канал",
                    is_bonus=True,
                )
                await conn.execute(
                    "UPDATE users SET bonus_given = TRUE WHERE user_id = $1",
                    user_id,
                )
                # REG-042: помечаем ТОЛЬКО tg-identity (не email) — чтобы
                # email-bonus оставался доступным независимо.
                await users_store.mark_identity_bonused(
                    conn, user_id, "tg", callback.from_user.id,
                )
                bonus_granted = True
    if not bonus_granted:
        text = await msg("bonus_already_got")
        text, inline_kb = extract_inline_buttons(text)
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=inline_kb)
        return
    metrics.bonuses_granted_total.labels(type="subscribe").inc()
    # Sprint 3.B.fix11: убираем /bonus из per-chat меню — юзер его уже получил.
    await update_user_commands(bot, callback.message.chat.id, callback.from_user.id)
    text = await msg("bonus_granted", amount=f"{welcome_bonus_amount():.0f}")
    text, inline_kb = extract_inline_buttons(text)
    # edit_text может только один reply_markup — inline_kb приоритет.
    if inline_kb:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=inline_kb)
    else:
        await callback.message.edit_text(text, parse_mode="HTML")
    # Bug-fix: edit_text не меняет reply-клавиатуру юзера — она осталась
    # с прошлого сообщения с «🎁 Бонус». Отдельным follow-up отправляем
    # обновлённую клавиатуру: menu_kb → _get_menu_state видит уже
    # закоммиченный bonus_given=TRUE и скроет кнопку бонуса.
    try:
        await callback.message.answer(
            "🏠 Главное меню",
            reply_markup=await menu_kb("main", callback.from_user.id),
        )
    except Exception as e:
        log.warning("bonus follow-up menu_kb fail cb uid=%s: %s",
                    callback.from_user.id, e)


# ──────────── Действия кнопок ────────────
def _mini_app_url() -> str:
    """URL для меню-кнопки «🌐 Кабинет» → тот же Main Mini App, что кнопка «Open».
    Прямой `{CABINET_BASE_URL}/tgapp` (зарегистрированный в BotFather Main App
    URL), а НЕ `t.me/<bot>?startapp`: t.me-deep-link внутри `MenuButtonWebApp`
    из меню-кнопки не запускается (мёртвый тап на Telegram Web/десктопе). Прямой
    web-app URL Telegram открывает как Mini App, дописывает `#tgWebAppData=…`,
    `/tgapp` авторизует по initData → ЛК (`api/web` `GET /tgapp` +
    `POST /api/auth/tgwebapp`). Персональный entry-token тут не нужен, Mini App
    сам определяет юзера подписанными данными Telegram."""
    return f"{config.CABINET_BASE_URL}/tgapp"


def _site_menu_button(url: str) -> MenuButtonWebApp:
    """Меню-кнопка «🌐 Кабинет» → Mini App (Telegram Web App)."""
    return MenuButtonWebApp(text="🌐 Кабинет", web_app=WebAppInfo(url=url))


async def _set_site_menu_button(bot: Bot, chat_id: int) -> None:
    """Ставит на ЧАТ кнопку «🌐 Кабинет» → Main Mini App (inline, initData-auth).
    Раньше вела на персональный `/auth/from_bot/{token}` — на десктопе Telegram
    открывал её внешней ссылкой (диалог подтверждения); теперь это тот же
    Mini App, что кнопка «Open», и открывается inline. URL статичный, поэтому
    обновлять кнопку при пересоздании ЛК-ссылки больше не нужно.
    Fail-soft: сбой меню-кнопки не роняет флоу."""
    try:
        await bot.set_chat_menu_button(
            chat_id=chat_id, menu_button=_site_menu_button(_mini_app_url()),
        )
    except Exception as e:
        log.warning("set_site_menu_button fail chat=%s: %s", chat_id, e)


async def _lk_base_url(conn) -> str:
    """База ссылки ЛК (`https://<host>`, БЕЗ пути): при LK_EDGE_DOMAINS_ENABLED —
    round-robin по edge-доменам с галкой serve_lk (`edge_domains.lk_link_domains` +
    `pick_lk_domain`, счётчик `lk:rr` в Redis); иначе/пусто/сбой — `CABINET_BASE_URL`.
    Ссылка ЛК генерится заново на каждое нажатие → sticky не нужен. Такой домен ДОЛЖЕН
    проксировать маршруты ЛК (включается галкой + «Раскатать живьём»)."""
    if not config.LK_EDGE_DOMAINS_ENABLED:
        return config.CABINET_BASE_URL
    try:
        from stores import edge_domains as ed
        domains = await ed.lk_link_domains(conn)
        counter = await redis_store.incr("lk:rr")
        chosen = ed.pick_lk_domain(domains, counter)
        if chosen and chosen.get("name"):
            return f"https://{chosen['name']}"
    except Exception as e:  # fail-soft: любой сбой → легаси-хост, ссылка ЛК не ломается
        log.warning("lk edge host resolve failed: %s", e)
    return config.CABINET_BASE_URL


async def _entry_token_url(uid: int, *, reuse: bool = True, anchor: str = "") -> str:
    """Ссылка на ЛК НА САЙТЕ через entry_token (как act_cabinet) — для выноса
    пополнения из Telegram (PAY_SITE_ONLY_ENABLED). `reuse=True`: переиспользуем
    активный токен юзера (`entry:user:{uid}`), если он есть, — чтобы «Пополнить» не
    убивало ссылку «Личный кабинет» и наоборот; нет активного → минтим новый
    (ротация старого, семантика act_cabinet). `anchor` (напр. '#topup') — фрагмент
    для авто-открытия нужной секции ЛК на сайте."""
    token = None
    if reuse:
        try:
            token = await redis_store.get(f"entry:user:{uid}")
        except Exception:
            token = None
    if not token:
        token = secrets.token_urlsafe(32)
        ttl = config.ENTRY_TOKEN_TTL_DAYS * 86400
        old = await redis_store.getdel(f"entry:user:{uid}")
        if old:
            await redis_store.delete(f"entry:tg:{old}")
        await redis_store.setex(f"entry:tg:{token}", str(uid), ttl)
        await redis_store.setex(f"entry:user:{uid}", token, ttl)
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        lk_base = await _lk_base_url(conn)
    return f"{lk_base}/auth/from_bot/{token}{anchor}"


async def _user_is_frozen(uid: int) -> bool:
    """Аккаунт заморожен из-за спора (Platega Disputed)? Блокируем действия в
    боте (добавление подписки и т.п.) — VPN и так off через /sub. Fail-soft→False."""
    try:
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            return bool(await conn.fetchval(
                "SELECT COALESCE(is_frozen, FALSE) FROM users WHERE user_id = $1",
                int(uid)))
    except Exception:
        return False


_FROZEN_BOT_MSG = (
    "🧊 Аккаунт временно заморожен: по вашему платежу открыт спор. Действия "
    "недоступны до его разрешения. Вопросы — в поддержку."
)


async def _site_only_topup(uid: int) -> bool:
    """Оплата только на сайте для ЭТОГО юзера: PAY_SITE_ONLY_ENABLED И он ещё НЕ
    платил (≥1 успешный платёж оставляет оплату в боте). Fail-soft → True (ведём
    на сайт — безопасно для комплаенса). Запрос дешёвый (индекс idx_payments_user)."""
    if not config.PAY_SITE_ONLY_ENABLED:
        return False
    try:
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            return not await payments.user_has_paid(conn, int(uid))
    except Exception:
        return True


async def act_cabinet(message: types.Message, bot: Bot):
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        uid = await ensure_user(conn, message.from_user.id,
                                message.from_user.username or message.from_user.first_name)
    # Sprint 3.B: вместо magic_token в URL (90 дней TTL без инвалидации =
    # утечка скриншота = постоянный bypass) — выдаём entry_token который:
    #   - живёт ENTRY_TOKEN_TTL_DAYS дней (90 по умолчанию)
    #   - multi-use (можно заходить много раз пока живёт)
    #   - НОВОЕ нажатие «Личный кабинет» инвалидирует прежний токен
    #     (юзер всегда имеет один активный токен)
    # uid = user_id из БД (для email+TG ≠ tg_id). Web-сторона по этому
    # ключу создаёт сессию, ей нужен PK таблицы users, не tg_id.
    new_token = secrets.token_urlsafe(32)
    ttl_seconds = config.ENTRY_TOKEN_TTL_DAYS * 86400
    # Атомарно: убиваем старый токен (если был), пишем новый + индекс per-user
    old_token = await redis_store.getdel(f"entry:user:{uid}")
    if old_token:
        await redis_store.delete(f"entry:tg:{old_token}")
    await redis_store.setex(f"entry:tg:{new_token}", str(uid), ttl_seconds)
    await redis_store.setex(f"entry:user:{uid}", new_token, ttl_seconds)
    # Sprint 3.B.fix4: инвалидируем legacy magic_token из БД — все старые
    # ссылки `/cabinet/{magic_token}` (в скриншотах, истории браузера) тоже
    # перестают работать. Хотим единого источника истины: «нажал ЛК → старое мертво».
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET magic_token_expires_at = NOW() - INTERVAL '1 second' "
            "WHERE user_id = $1",
            uid,
        )
        # Хост ссылки ЛК: edge-домен с serve_lk (round-robin) или CABINET_BASE_URL.
        lk_base = await _lk_base_url(conn)
    log.info("act_cabinet: новый entry_token для uid=%s (TTL %d дней, magic_token invalidated)",
             uid, config.ENTRY_TOKEN_TTL_DAYS)
    personal_url = f"{lk_base}/auth/from_bot/{new_token}"
    log.info("act_cabinet: uid=%s URL=%s", uid, personal_url)
    # Кнопка «🌐 Кабинет» у поля ввода → Main Mini App (inline, initData-auth).
    # URL статичный (не зависит от entry_token) — здесь только бэкфилл для
    # юзеров, зарегавшихся до появления кнопки; сама ссылка ЛК ниже отдельная.
    await _set_site_menu_button(bot, message.chat.id)
    caption_text = await msg("cabinet_caption")
    try:
        await message.answer(caption_text,
                             reply_markup=inline_cabinet_kb(personal_url),
                             parse_mode="HTML")
    except TelegramBadRequest as e:
        # HTML-теги сломаны в админ-редакторе (например юзер написал <b>
        # без </b>). Шлём plain text чтобы юзер хотя бы получил ссылку.
        log.warning("cabinet_caption HTML broken: %s — шлю plain text", e)
        await message.answer(caption_text,
                             reply_markup=inline_cabinet_kb(personal_url))
    # Короткая подсказка для нижнего меню — заодно гарантирует что
    # reply-keyboard видна (Telegram её прячет после inline-сообщений
    # если не была переустановлена).
    await message.answer("меню 👇",
                         reply_markup=await menu_kb("main", message.from_user.id))


async def act_bonus_subscribe(message: types.Message, bot: Bot):
    """REG-026: единый try/except поверх всей логики бонуса. Раньше любой
    OperationalError (Postgres permission, FK конфликт, lock-таймаут)
    всплывал до dispatcher и юзер видел модалку «Ошибка обработки»."""
    try:
        await _act_bonus_subscribe_impl(message, bot)
    except Exception as e:
        log.exception("act_bonus_subscribe failed uid=%s: %s",
                      message.from_user.id, e)
        try:
            await message.answer(
                "⚠️ Не удалось обработать бонус. Попробуйте позже или напишите в поддержку.",
            )
        except Exception:
            pass


async def _act_bonus_subscribe_impl(message: types.Message, bot: Bot):
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        user_id = await ensure_user(conn, message.from_user.id,
                                    message.from_user.username or message.from_user.first_name)
        row = await conn.fetchrow(
            "SELECT bonus_given FROM users WHERE user_id = $1", user_id,
        )
        already = bool(row and row["bonus_given"])
        # REG-042 antifraud для TG-бонуса — ТОЛЬКО tg-канал:
        #   1. users.bonus_given (флаг получения TG-бонуса).
        #   2. identity_history по tg_id (вечный blocklist для tg).
        # email_bonus_given и email-identity не учитываем — апгрейд
        # email→email+TG разрешён (юзер получает свой TG-бонус).
        if not already:
            already = await users_store.identity_received_bonus(
                conn, "tg", message.from_user.id,
            )
            if already:
                await conn.execute(
                    "UPDATE users SET bonus_given = TRUE WHERE user_id = $1",
                    user_id,
                )
    if already:
        # REG-018: даже если /bonus отвечает «уже получили» — обновляем
        # chat-menu (вдруг там осталась /bonus из прошлого session'а,
        # когда bonus_given был FALSE).
        await update_user_commands(bot, message.chat.id, message.from_user.id)
        await _answer_msg(message, "bonus_already_got")
        return
    if not await check_channel_subscription(bot, message.from_user.id):
        await message.answer(
            "📢 Для получения бонуса нужно подписаться на канал!\n\n"
            "После подписки нажми <b>«Я подписался!»</b>",
            reply_markup=subscribe_kb(), parse_mode="HTML",
        )
        return
    # Sprint 1.C: lock + повторная проверка bonus_given под lock'ом — защита от
    # двойного бонуса при двух одновременных нажатиях кнопки.
    bonus_granted = False
    async with pool.acquire() as conn:
        async with conn.transaction():
            await db.lock_user(conn, user_id)
            already_locked = await conn.fetchval(
                "SELECT bonus_given FROM users WHERE user_id = $1",
                user_id,
            )
            # REG-042 antifraud для TG-бонуса под lock'ом — только tg-канал.
            if not already_locked:
                already_locked = await users_store.identity_received_bonus(
                    conn, "tg", message.from_user.id,
                )
            # welcome_bonus_amount()==0 в режиме sub_trial → бонус не выдаём
            # (оффер и так скрыт; это защита от /bonus вручную / стухшей кнопки).
            if not already_locked and welcome_bonus_amount() > 0:
                amount = welcome_bonus_amount()
                await users_store.add_balance(conn, user_id, amount,
                                  "Бонус за подписку", "Подписка на канал",
                                  is_bonus=True)
                await conn.execute(
                    "UPDATE users SET bonus_given = TRUE WHERE user_id = $1",
                    user_id,
                )
                await users_store.mark_identity_bonused(
                    conn, user_id, "tg", message.from_user.id,
                )
                bonus_granted = True
    if not bonus_granted:
        await _answer_msg(message, "bonus_already_got")
        return
    metrics.bonuses_granted_total.labels(type="subscribe").inc()
    # Sprint 3.B.fix11: убираем /bonus из per-chat меню.
    await update_user_commands(bot, message.chat.id, message.from_user.id)
    text = await msg("bonus_granted", amount=f"{welcome_bonus_amount():.0f}")
    text, inline_kb = extract_inline_buttons(text)
    # Bug-fix: reply-клавиатура должна перестроиться из свежего state
    # (bonus_given=TRUE уже закоммичен) — иначе кнопка «🎁 Бонус» повиснет.
    # menu_kb внутри читает БД (не кэш) — SELECT увидит уже свежий флаг.
    fresh_menu = await menu_kb("main", message.from_user.id)
    if inline_kb:
        # У bonus_granted есть [[…|cmd:…]] — inline имеет приоритет. При клике
        # инлайн-кнопки «Получить бонус» (message = _EditProxy) правим welcome на
        # месте — одно эволюционирующее сообщение, без follow-up. Reply-keyboard
        # follow-up нужен только когда шлём НОВОЕ сообщение (команда /bonus):
        # иначе на нижней клавиатуре повиснет старая кнопка «🎁 Бонус».
        await message.answer(text, parse_mode="HTML", reply_markup=inline_kb)
        if not isinstance(message, _EditProxy):
            try:
                await message.answer("🏠 Главное меню", reply_markup=fresh_menu)
            except Exception as e:
                log.warning("bonus follow-up menu_kb fail uid=%s: %s",
                            message.from_user.id, e)
    else:
        await message.answer(text, parse_mode="HTML", reply_markup=fresh_menu)


# ─── Баланс ───
def balance_kb(site_only: bool = True) -> InlineKeyboardMarkup:
    # site_only (PAY_SITE_ONLY_ENABLED И юзер ещё не платил) → кнопка ведёт на сайт
    # (ссылку строит cb_balance_topup, здесь только подпись-сигнал); платившим/флаг
    # off → обычное внутри-бот пополнение.
    topup_label = "🖥 Пополнить на сайте" if site_only else "💸 Пополнить"
    return _colorize_kb(InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=topup_label, callback_data="bal:topup")],
        # Одна кнопка «История» → четыре: общая + три фильтра. Открывает
        # тот же экран, но с активным типом (SQL WHERE + подпись).
        [InlineKeyboardButton(text="📖 Вся история", callback_data="bal:history:all")],
        [
            InlineKeyboardButton(text="📥 Пополнения", callback_data="bal:history:income"),
            InlineKeyboardButton(text="📤 Списания",  callback_data="bal:history:expense"),
        ],
        [InlineKeyboardButton(text="⚙️ Действия", callback_data="bal:history:action")],
        [_HOME_BTN],
    ]))


async def act_balance(message: types.Message, bot: Bot):
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        user_id = await ensure_user(conn, message.from_user.id,
                                    message.from_user.username or message.from_user.first_name)
        row = await conn.fetchrow(
            """SELECT balance_main::float8 AS main, balance_bonus::float8 AS bonus
               FROM users WHERE user_id = $1""",
            user_id,
        )
        main = float(row["main"]) if row else 0.0
        bonus = float(row["bonus"]) if row else 0.0
        total = round(main + bonus, 2)
        # Эффективная дневная стоимость (подневные + ПЛАТНЫЕ месячные/30; бонусные
        # бесплатны) + остаток подписки (прогноз отключения ПОСЛЕДНЕЙ платной подписки
        # с учётом ∞) + счётчики — одним запросом (users_store.subscription_overview).
        ov = await users_store.subscription_overview(conn, user_id, total)
        # Платившим (≥1 успешный платёж) оставляем оплату в боте (кнопка-пресеты),
        # неплатившим при PAY_SITE_ONLY_ENABLED — ведём на сайт.
        _site_only = payments.site_only_for_user(
            config.PAY_SITE_ONLY_ENABLED,
            await payments.user_has_paid(conn, user_id),
        )
    daily_cost = ov["eff_daily_cost"]
    device_count = ov["device_count"]
    days_left = ov["days_left"]
    text = (
        f"💰 <b>Ваш баланс</b>\n\n"
        f"Основной: <b>{main:.2f}₽</b>\n"
        f"Бонусный: <b>{bonus:.2f}₽</b>\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"Итого: <b>{total:.2f}₽</b>"
    )
    if device_count == 0:
        text += "\n\nУстройств нет — стоимость 0₽/день."
    else:
        _dc = f"{daily_cost:.2f}" if daily_cost > 0 else "0"
        text += (
            f"\n\nЕжедневная стоимость: {_dc}₽\n"
            f"Остаток подписки: <b>"
            f"{utils.format_subscription_left(days_left, approx=ov['days_approx'])}</b>"
        )
    await message.answer(text, parse_mode="HTML", reply_markup=balance_kb(_site_only))


def _topup_presets_kb(balance_main: float) -> InlineKeyboardMarkup:
    """Динамическая клавиатура пресетов — берём суммы из payments.topup_presets()
    (общий хелпер с web), отбрасывая те что не попадают в лимит."""
    presets = payments.topup_presets(balance_main)
    rows: list[list[InlineKeyboardButton]] = []
    # По 2 кнопки в ряд
    for i in range(0, len(presets), 2):
        rows.append([
            InlineKeyboardButton(text=f"{v}₽", callback_data=f"bal:topupset:{v}")
            for v in presets[i:i + 2]
        ])
    rows.append([InlineKeyboardButton(text="✏️ Другая сумма",
                                       callback_data="bal:topupset:custom")])
    rows.append([_HOME_BTN])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _topup_methods_kb(methods: list[dict], amount: float) -> InlineKeyboardMarkup:
    """Выбор способа оплаты ПЕРЕД созданием платежа (реестр payment_methods.json).

    Раньше метод выбирался на форме провайдера; теперь клиент выбирает у нас, и
    провайдер открывает сразу нужный способ. Сумма едет в callback_data — платёж
    создаётся только после выбора (одно нажатие = один платёж).
    """
    rows = [[InlineKeyboardButton(
        text=f"{m['emoji']} {m['title']}".strip(),
        callback_data=f"bal:pm:{m['id']}:{amount:.2f}")] for m in methods]
    rows.append([_HOME_BTN])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# Снятие кнопки «Оплатить» по истечении срока счёта. Висящая задача стоит
# копейки (sleep), но на 100к юзеров пусть будет потолок — лишние просто не
# ставим (кнопка тогда доживёт до нажатия, как раньше).
_PAY_EXPIRE_MAX = 500
_pay_expire_inflight = 0


async def _drop_message(message: types.Message | None) -> None:
    """Удалить сообщение, если получится (в личке бот может удалять и свои,
    и входящие). Не вышло — молча живём дальше, это косметика."""
    if message is None:
        return
    try:
        await message.delete()
    except Exception:
        pass


def _pay_kb(url: str, amount: float) -> InlineKeyboardMarkup:
    """Экран созданного платежа (бот v2): оплата + выход без тупика.

    Отдельной кнопки «Отменить оплату» нет — уход с экрана И ЕСТЬ отмена
    (счёт у провайдера не трогаем, он протухнет сам), поэтому одна кнопка
    с явной подписью. После истечения срока экран меняется на «время
    истекло», и там кнопка уже обычная «Главное меню»."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💳 Оплатить {amount:.0f}₽", url=url)],
        [InlineKeyboardButton(text=bc.pay_button_label(), callback_data="bal:paycancel")],
    ])


async def _expire_pay_message(message: types.Message, amount: float,
                              delay: int) -> None:
    """Через `delay` секунд заменить экран оплаты на «время истекло» — кнопка
    «Оплатить» по протухшей ссылке только злит. Сообщение могли удалить или
    уже оплатить — любая ошибка здесь безобидна."""
    global _pay_expire_inflight
    try:
        await asyncio.sleep(delay)
        await message.edit_text(
            await msg("pay_expired", amount=f"{amount:.0f}"),
            parse_mode="HTML", reply_markup=_topup_again_kb(),
        )
    except Exception:
        pass
    finally:
        _pay_expire_inflight -= 1


def _topup_again_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💸 Пополнить снова", callback_data="bal:topup")],
        [_HOME_BTN],
    ])


@dp.callback_query(F.data == "bal:paycancel")
async def cb_pay_cancel(callback: types.CallbackQuery, bot: Bot):
    """«Отменить оплату» — убираем экран и возвращаем в главное меню."""
    await callback.answer()
    await _drop_message(callback.message)
    await act_main_menu(_EditProxy(callback.message, callback.from_user,
                                   screen="main_menu", edit=False), bot)


@dp.callback_query(F.data == "bal:topup")
async def cb_balance_topup(callback: types.CallbackQuery):
    # Правим текущее сообщение на месте (не плодим) — и из меню баланса, и из
    # админской inline-кнопки [[…|cmd:topup]]. Ссылка на оплату (следующий шаг)
    # уходит отдельным сообщением-квитанцией. «🏠 Главное меню» — чтобы не
    # застрять на экране пополнения.
    target = _EditProxy(callback.message, callback.from_user)
    _home = InlineKeyboardMarkup(inline_keyboard=[[_HOME_BTN]])
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    # PAY_SITE_ONLY_ENABLED + юзер ещё НЕ платил (комплаенс Telegram ToS §6.2) →
    # уводим на ЛК НА САЙТЕ; платившим — обычный внутри-бот флоу ниже.
    if await _site_only_topup(user_id):
        url = await _entry_token_url(user_id, reuse=True, anchor="#topup")
        await target.answer(await msg("topup_site_only"), parse_mode="HTML",
                            disable_web_page_preview=True,
                            reply_markup=_site_topup_kb(url))
        await callback.answer()
        return
    if not payments.is_configured():
        await target.answer(
            "💸 <b>Пополнение баланса</b>\n\n"
            "Платёжная система ещё не подключена.\n"
            f"Свяжитесь с поддержкой: {config.SUPPORT_URL}",
            parse_mode="HTML", disable_web_page_preview=True, reply_markup=_home,
        )
        await callback.answer()
        return
    pool = await db.get_pool()
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    async with pool.acquire() as conn:
        balance_main = float(await conn.fetchval(
            "SELECT balance_main FROM users WHERE user_id = $1", user_id,
        ) or 0)
    available = payments.max_topup_for(balance_main)
    if available != float("inf") and available < config.MIN_TOPUP_AMOUNT:
        await target.answer(
            f"💸 <b>Пополнение временно недоступно</b>\n\n"
            f"Основной баланс {balance_main:.2f}₽ близок к лимиту "
            f"{config.MAX_MAIN_BALANCE:.0f}₽. Потратьте текущий баланс и "
            "попробуйте снова.",
            parse_mode="HTML", reply_markup=_home,
        )
        await callback.answer()
        return
    limit_note = (
        f"\nДоступно для пополнения: до <b>{available:.2f}₽</b>"
        if available != float("inf") else ""
    )
    await target.answer(
        f"💸 <b>Пополнение баланса</b>\n\n"
        f"Выберите сумму (минимум {config.MIN_TOPUP_AMOUNT:.0f}₽). "
        "Зачисление автоматическое."
        f"{limit_note}",
        parse_mode="HTML",
        reply_markup=_topup_presets_kb(balance_main),
    )
    await callback.answer()


async def _create_topup_and_send(message: types.Message, user_id: int, amount: float,
                                 method_id: str | None = None) -> None:
    # Бот v2: экран пополнения не копится в переписке — предыдущее сообщение
    # (экран сумм / выбор способа / введённая юзером сумма) удаляем и шлём
    # новое. Владелец выбрал именно удаление, а не правку на месте.
    v2 = await _bot_v2(message.chat.id, user_id)
    if v2:
        await _drop_message(message)
    # PAY_SITE_ONLY_ENABLED: единый choke-point создания платежа. Неплатившему юзеру
    # внутри Telegram платёж НЕ создаём — уводим на ЛК на сайте (defense-in-depth:
    # даже если какой-то путь досюда дошёл). Платившим — пропускаем (создаём в боте).
    if await _site_only_topup(user_id):
        url = await _entry_token_url(user_id, reuse=True, anchor="#topup")
        await message.answer(await msg("topup_site_only"), parse_mode="HTML",
                             disable_web_page_preview=True,
                             reply_markup=_site_topup_kb(url))
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        balance_main = float(await conn.fetchval(
            "SELECT balance_main FROM users WHERE user_id = $1", user_id,
        ) or 0)
    ok, msg_err = payments.validate_topup(amount, balance_main)
    if not ok:
        # v2: под ошибкой — выход в меню (не тупик); вне v2 — как было.
        await message.answer(f"❌ {msg_err}",
                             reply_markup=_home_kb() if v2 else None)
        return
    # Способ оплаты выбирает клиент (если включено для него) — показываем экран
    # выбора и ждём нажатия; платёж создаём уже с методом.
    methods = (payments.enabled_methods()
               if payments.method_picker_on(user_id, config.PAYMENT_METHOD_PICKER_USERS)
               else [])
    method = payments.method_by_id(methods, method_id or "") if methods else None
    if methods and method is None:
        await message.answer(f"💳 Пополнение на <b>{amount:.0f}₽</b> — выберите способ оплаты:",
                             parse_mode="HTML",
                             reply_markup=_topup_methods_kb(methods, amount))
        return
    try:
        result = await payments.create_payment(user_id=user_id, amount=amount, method=method)
    except payments.PaymentError as e:
        await message.answer(f"❌ {e}", reply_markup=_home_kb() if v2 else None)
        return
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO payments (user_id, provider, provider_payment_id,
                                      amount, currency, status, payment_url, meta)
               VALUES ($1, $2, $3, $4, 'RUB', 'pending', $5, $6)""",
            user_id, (method or {}).get("provider", "platega"),
            result["transactionId"], round(amount, 2),
            result.get("url"), json.dumps({"create_response": result, "source": "bot",
                                           "method": (method or {}).get("id"),
                                           # наш orderId (LAVA): вебхук может прийти только с ним
                                           **({"order_id": result["orderId"]}
                                              if result.get("orderId") else {})}),
        )
    # Event-triggered реконсайлер: покрывает потерю webhook'а Platega
    # (best-effort доставка). Fire-and-forget, fail-soft.
    from core import arq_client
    await arq_client.enqueue_payment_reconcile()
    # v2: под оплатой — выход из экрана («Отменить оплату» / «Главное меню»),
    # иначе прежняя одинокая кнопка оплаты.
    kb = _pay_kb(result["url"], amount) if v2 else InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💳 Оплатить {amount:.0f}₽", url=result["url"])],
    ])
    # Срок жизни ссылки показываем КОНКРЕТНО (до какого часа и сколько это
    # минут), а не «ограниченное время»: считаем из того же значения, по
    # которому снимаем кнопку «Оплатить» (expiresIn провайдера / дефолт).
    # ⚠️ Строка срока — ТОЛЬКО в v2 (раздельное версионирование): обычный
    # юзер видит прежний текст экрана оплаты без изменений.
    _exp_sec = payments.pay_expire_seconds(result.get("expiresIn"),
                                           config.BOT_PAY_EXPIRE_MIN)
    _exp_line = ("\n\n" + bc.pay_expire_line(_exp_sec, datetime.now())) if v2 else ""
    sent = await message.answer(
        f"💸 Платёж на <b>{amount:.0f}₽</b> создан.\n\n"
        "Перейдите по кнопке ниже, выберите способ оплаты и завершите перевод. "
        "Баланс пополнится автоматически после подтверждения." + _exp_line,
        parse_mode="HTML", reply_markup=kb,
    )
    # v2: когда счёт протухнет — сами меняем экран на «время оплаты истекло»
    # (кнопка по мёртвой ссылке хуже её отсутствия).
    global _pay_expire_inflight
    if v2 and sent is not None and _pay_expire_inflight < _PAY_EXPIRE_MAX:
        _pay_expire_inflight += 1
        asyncio.create_task(_expire_pay_message(sent, amount, _exp_sec))


@dp.callback_query(F.data.startswith("bal:topupset:"))
async def cb_balance_topup_set(callback: types.CallbackQuery, state: FSMContext):
    val = callback.data.split(":", 2)[2]
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    if val == "custom":
        # Подтягиваем текущий balance_main → реальный максимум, который можно
        # сейчас пополнить (а не «100000» с потолка).
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            balance_main = float(await conn.fetchval(
                "SELECT balance_main FROM users WHERE user_id = $1", user_id,
            ) or 0)
        available = payments.max_topup_for(balance_main)
        max_str = (
            f"{available:.0f}" if available != float("inf") else "100000"
        )
        await state.set_state(TopupAmount.waiting_amount)
        prompt = await callback.message.answer(
            f"Введите сумму в рублях (минимум {config.MIN_TOPUP_AMOUNT:.0f}, "
            f"максимум {max_str}):"
        )
        # Бот v2: запомним просьбу ввести сумму — удалим её вместе с ответом
        # юзера, чтобы в переписке остался только экран платежа.
        await state.update_data(prompt_mid=getattr(prompt, "message_id", None),
                                prompt_chat=callback.message.chat.id)
        await callback.answer()
        return
    try:
        amount = float(val)
    except ValueError:
        await callback.answer("Некорректная сумма", show_alert=True)
        return
    await callback.answer("Создаю платёж…")
    await _create_topup_and_send(callback.message, user_id, amount)


@dp.callback_query(F.data.startswith("bal:pm:"))
async def cb_topup_method(callback: types.CallbackQuery):
    """Выбран способ оплаты → создаём платёж именно этим методом."""
    try:
        _, _, method_id, amount_s = callback.data.split(":", 3)
        amount = float(amount_s)
    except ValueError:
        await callback.answer("Некорректный выбор", show_alert=True)
        return
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    await callback.answer("Создаю платёж…")
    await _create_topup_and_send(callback.message, user_id, amount, method_id=method_id)


@dp.message(TopupAmount.waiting_amount)
async def fsm_topup_amount(message: types.Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    # v2: убираем «Введите сумму…» (сообщение юзера с суммой удалит
    # _create_topup_and_send — там же, где и прочие экраны пополнения).
    mid, chat_id = data.get("prompt_mid"), data.get("prompt_chat")
    if mid and chat_id and await _bot_v2(message.chat.id):
        try:
            await message.bot.delete_message(chat_id, mid)
        except Exception:
            pass
    try:
        amount = float((message.text or "").replace(",", ".").strip())
    except ValueError:
        await message.answer("Не понял сумму — попробуйте ещё раз кнопкой «💰 Баланс».")
        return
    user_id = await _resolve_user_id(message.from_user.id)
    if not user_id:
        await message.answer("Аккаунт не найден.")
        return
    await _create_topup_and_send(message, user_id, amount)


def _history_back_kb(pag_row: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    """Клавиатура истории: строка пагинации (если есть) + «Баланс»/«Главное меню».
    «« Баланс» = cmd:balance → cb_inline_cmd → act_balance с edit-in-place."""
    rows: list[list[InlineKeyboardButton]] = []
    if pag_row:
        rows.append(pag_row)
    rows.append([
        InlineKeyboardButton(text="« Баланс", callback_data="cmd:balance"),
        _HOME_BTN,
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# Фильтры для истории операций. `all` — без WHERE; остальные — WHERE type=...
# (income/expense/action соответствуют колонке transactions.type). Ключ идёт
# в callback data как bal:history:<key>[:<page>]; заголовок — в шапку
# «📖 Вся история» / «📥 Пополнения» / «📤 Списания» / «⚙️ Действия».
_HISTORY_FILTERS: dict[str, tuple[str, str]] = {
    # key : (заголовок, WHERE-фрагмент без 'AND type = ...' или пусто)
    "all":     ("📖 Вся история", ""),
    "income":  ("📥 Пополнения",  "AND type = 'income'"),
    "expense": ("📤 Списания",    "AND type = 'expense'"),
    "action":  ("⚙️ Действия",    "AND type = 'action'"),
}


async def _render_history(
    user_id: int, page: int = 0, filter_key: str = "all",
) -> tuple[str, InlineKeyboardMarkup]:
    """История операций постранично (_HIST_PAGE_SIZE на страницу).
    Возвращает (text, kb) — рендерится edit-in-place в cb_balance_history.
    filter_key ∈ {all, income, expense, action} — фильтр по transactions.type."""
    if filter_key not in _HISTORY_FILTERS:
        filter_key = "all"
    title_head, where_type = _HISTORY_FILTERS[filter_key]
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        total = await conn.fetchval(
            f"SELECT COUNT(*) FROM transactions WHERE user_id = $1 {where_type}",
            user_id,
        ) or 0
        total_pages = max(1, (total + _HIST_PAGE_SIZE - 1) // _HIST_PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        # created_at — TIMESTAMP naive (UTC в БД), а бот показывает МСК-
        # время юзерам в РФ. Двойная конверсия naive→UTC→MSK: без неё в
        # истории списание в полночь МСК показывалось как 21:00.
        rows = await conn.fetch(
            f"""SELECT id, type, title, amount,
                      TO_CHAR(
                          created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Moscow',
                          'DD.MM HH24:MI'
                      ) AS ts
               FROM transactions WHERE user_id = $1 {where_type}
               ORDER BY created_at DESC
               LIMIT $2 OFFSET $3""",
            user_id, _HIST_PAGE_SIZE, page * _HIST_PAGE_SIZE,
        )
        # Детали списаний с текущей страницы (блок D). Одним запросом
        # тянем transaction_items для всех expense-транзакций с заголовком
        # «Списание за день» — потом группируем по transaction_id и
        # вставляем в HTML-spoiler после каждой такой карточки. TG-spoiler
        # (<tg-spoiler>) — native фича клиента: юзер тапает по замазанному
        # тексту → раскрывается, повторный тап — сворачивается.
        expense_ids = [
            int(r["id"]) for r in rows
            if r["type"] == "expense" and r["title"] == "Списание за день"
        ]
        items_by_txn: dict[int, list] = {}
        if expense_ids:
            item_rows = await conn.fetch(
                """SELECT transaction_id, device_short, device_name,
                          plan_name, price_per_day::float8 AS price_per_day
                     FROM transaction_items
                    WHERE transaction_id = ANY($1::int[])
                    ORDER BY transaction_id, id""",
                expense_ids,
            )
            for it in item_rows:
                items_by_txn.setdefault(int(it["transaction_id"]), []).append(it)
    if total == 0:
        # Показываем шапку с типом фильтра — юзер понимает что именно пусто
        # (например «Пополнений пока нет»), не «вся история пуста».
        empty_line = f"<b>{title_head}</b>: пока пусто."
        return empty_line, _history_back_kb([])
    header = f"<b>{title_head}</b> ({total}):"
    if total_pages > 1:
        header += f" · стр. {page + 1}/{total_pages}"
    lines = [header, ""]
    for r in rows:
        icon = "📥" if r["type"] == "income" else "📤" if r["type"] == "expense" else "⚙️"
        # Блок D: expense «Списание за день» с items — ВСЕГДА
        # разворачивается в N отдельных строк, по одной на устройство.
        # Формат: «📤 ts ▸ SHORT · Имя · Тариф · -X.XX₽». Timestamp/иконка
        # копируются от родительской транзакции. Legacy без items —
        # обычная карточка (backward compat).
        items = items_by_txn.get(int(r["id"]), [])
        is_daily = (
            r["type"] == "expense"
            and r["title"] == "Списание за день"
            and items
        )
        if is_daily:
            # HTML-escape: plan_name/device_name/device_short задаются
            # через админку и БД, могут содержать <>& — parse_mode="HTML"
            # без escape уронится.
            for it in items:
                sid = _html.escape(it["device_short"] or "——")
                nm = _html.escape(it["device_name"] or "")
                plan = _html.escape(it["plan_name"] or "—")
                price = it["price_per_day"] or 0
                nm_part = f" · {nm}" if nm else ""
                lines.append(
                    f"{icon} {r['ts']} ▸ <code>{sid}</code>{nm_part} · "
                    f"{plan} · <code>-{price:.2f}₽</code>"
                )
            continue

        # Обычная карточка (income/action/expense без items).
        # У action-записей нет amount — без «—».
        line = f"{icon} {r['ts']} · {r['title']}"
        if r["amount"]:
            line += f" <code>{r['amount']}</code>"
        lines.append(line)
    # Пагинация сохраняет активный filter (последний сегмент = page для
    # _pagination_row → callback вида bal:history:<filter>:<page>).
    pag = _pagination_row(f"bal:history:{filter_key}", page, total_pages)
    return "\n".join(lines), _history_back_kb(pag)


@dp.callback_query(F.data.startswith("bal:history"))
async def cb_balance_history(callback: types.CallbackQuery):
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    # Форматы callback (в порядке появления):
    #   bal:history                          — legacy, all/page=0
    #   bal:history:<page:int>               — legacy пагинация, all
    #   bal:history:<filter>                 — новый вход, page=0
    #   bal:history:<filter>:<page:int>      — новый + пагинация
    parts = callback.data.split(":")
    filter_key = "all"
    page = 0
    if len(parts) >= 3:
        # parts[2] — либо число (legacy), либо filter key (all/income/expense/action)
        if parts[2].isdigit():
            page = int(parts[2])
        elif parts[2] in _HISTORY_FILTERS:
            filter_key = parts[2]
            if len(parts) >= 4 and parts[3].isdigit():
                page = int(parts[3])
    text, kb = await _render_history(user_id, page, filter_key)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()




# ─── Устройства ───
def _device_status_icon(os: str) -> str:
    return {"iOS": "🍎", "Android": "🤖", "Windows": "🪟"}.get(os, "📱")


async def _render_devices_list(user_id: int, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        devices = await device_service.list_user_devices(conn, user_id)
        sub_stopped = bool(await conn.fetchval(
            "SELECT COALESCE(subscription_stopped, FALSE) "
            "FROM users WHERE user_id = $1", user_id,
        ))
    if not devices:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="➕ Добавить подписку", callback_data="dev:add")],
            [_HOME_BTN],
        ])
        return "📱 <b>У вас пока нет подписок.</b>\n\nДобавьте первую:", kb

    # Пагинация: _DEV_PAGE_SIZE устройств на страницу. list_user_devices
    # отдаёт стабильный порядок (created_at DESC), поэтому страницы не «скачут».
    total = len(devices)
    total_pages = (total + _DEV_PAGE_SIZE - 1) // _DEV_PAGE_SIZE
    page = max(0, min(page, total_pages - 1))
    start = page * _DEV_PAGE_SIZE
    chunk = devices[start:start + _DEV_PAGE_SIZE]

    rows = []
    _default_grid = bypass_settings.tier_prices()   # дефолтная сетка цен (месячные)
    for d in chunk:
        # Статус по общей двухуровневой модели (device_service). Вместо точки-
        # кружочка красим САМУ кнопку (по просьбе заказчика): активно → зелёная,
        # не активно (стоп/нехватка) → красная, осознанная пауза → нейтральная + ⏸
        # в тексте. Глобальный стоп (subscription_stopped) бьёт по всем.
        _st = device_service.device_display_status(
            sub_stopped, bool(d.get("is_paused")),
            bool(d.get("auto_renew", True)),
        )
        btn_style = device_service.device_list_button_style(_st)
        pause_prefix = "⏸ " if _st == "paused_manual" else ""
        # Цена подписки вместо бейджа (по просьбе заказчика): подневный —
        # «X.XX₽/сутки», месячный — «<цена по тиру user_count>₽/мес», бонус —
        # «🎁 бонус». Чистая device_service.device_price_label.
        price_label = device_service.device_price_label(d, _default_grid)
        label = (
            f"{pause_prefix}{_device_status_icon(d['os'])} {d.get('device_short') or '—'} "
            f"{d['name'] or ''} · {d.get('plan_name') or '—'} · {price_label}"
        ).strip()
        rows.append([_inline_btn(text=label, callback_data=f"dev:view:{d['id']}",
                                 style=btn_style)])
    pag = _pagination_row("dev:list", page, total_pages)
    if pag:
        rows.append(pag)
    rows.append([InlineKeyboardButton(text="➕ Добавить подписку", callback_data="dev:add")])
    rows.append([_HOME_BTN])

    # «активно X из Y»: активно = не глобальный стоп и не на паузе.
    active_total = 0 if sub_stopped else sum(
        1 for d in devices if not d.get("is_paused")
    )
    title = f"📱 <b>Ваши подписки:</b> активно {active_total} из {total}"
    if total_pages > 1:
        title += f" · стр. {page + 1}/{total_pages}"
    return title, InlineKeyboardMarkup(inline_keyboard=rows)


async def act_devices(message: types.Message, bot: Bot):
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        user_id = await ensure_user(conn, message.from_user.id,
                                    message.from_user.username or message.from_user.first_name)
    text, kb = await _render_devices_list(user_id)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


def _device_actions_kb(device_id: str, auto_renew: bool = True,
                       is_paused: bool = False,
                       billing_period: str = "day") -> InlineKeyboardMarkup:
    ar_label = ("🔁 Автопродление: ✅ вкл" if auto_renew
                else "🔁 Автопродление: ❌ выкл")
    rows = []
    # «Возобновить»: подневные — partial-billing пауза (is_paused + ✓автопродление);
    # месячные — только при ✗автопродлении (с галочкой возвращаются сами при
    # пополнении). Единое правило — device_service.show_resume_button (тест=бой).
    if device_service.show_resume_button(is_paused, auto_renew, billing_period):
        rows.append([InlineKeyboardButton(
            text="▶️ Возобновить", callback_data=f"dev:resume:{device_id}")])
    rows += [
        [InlineKeyboardButton(text="🔗 Получить ссылку и QR-код",
                              callback_data=f"dev:qr:{device_id}")],
        [InlineKeyboardButton(text="📱 Подключённые устройства", callback_data=f"dev:conns:{device_id}")],
        [InlineKeyboardButton(text="✏️ Переименовать", callback_data=f"dev:rename:{device_id}")],
        [InlineKeyboardButton(text="🔄 Обновить ключ", callback_data=f"dev:upkey:{device_id}")],
    ]
    # Месячный (обход) тариф — вместо «Сменить тариф» кнопка «Изменить кол-во
    # пользователей» (разный биллинг; тариф между дневным/месячным не меняем).
    if billing_period == "month":
        rows.append([InlineKeyboardButton(
            text="👥 Докупить устройства",
            callback_data=f"dev:users:{device_id}")])
        rows.append([InlineKeyboardButton(
            text="➕ Докупить трафик",
            callback_data=f"dev:buygb:{device_id}")])
    else:
        rows.append([InlineKeyboardButton(
            text="🏷 Сменить тариф", callback_data=f"dev:plan:{device_id}")])
    rows += [
        [InlineKeyboardButton(text=ar_label, callback_data=f"dev:autorenew:{device_id}")],
        [InlineKeyboardButton(text="🗑 Удалить", callback_data=f"dev:del:{device_id}")],
        [InlineKeyboardButton(text="« К списку", callback_data="dev:list"),
         _HOME_BTN],
    ]
    return _colorize_kb(InlineKeyboardMarkup(inline_keyboard=rows))


def _device_status_label(is_paused: bool, auto_renew: bool = True) -> str:
    """Человекочитаемый статус устройства для бота (карточка/список).
    Пауза (is_paused=TRUE) выставляется биллингом при нехватке средств ИЛИ
    когда юзер выключил автопродление (F3) — различаем по auto_renew, чтобы
    показать верную причину."""
    if not is_paused:
        return "🟢 Активно"
    if auto_renew:
        return "🔴 Неактивно (пополните баланс)"
    return "🔴 Отключено (автопродление выкл)"


async def _device_connections(conn, device_id: str) -> dict | None:
    """HWID-подключения устройства ({cap, used, free, items}) для бота. fail-soft."""
    try:
        row = await conn.fetchrow(
            """SELECT d.id, COALESCE(p.billing_period, 'day') AS billing_period,
                      COALESCE(d.user_count, 1) AS user_count, p.device_slots,
                      d.hwid, d.app_name, d.device_os, d.device_model,
                      d.app_version, d.os_version, d.hwid_bound_at, d.hwid_last_seen
                 FROM devices d LEFT JOIN plans p ON p.id = d.plan_id
                WHERE d.id = $1""", device_id)
        if not row:
            return None
        return await hwid_connections.list_connections(conn, dict(row))
    except Exception as e:  # noqa: BLE001 — счётчик не критичен
        log.warning("bot device connections %s: %s", device_id, e)
        return None


def _device_view_text(d: dict, quota: dict | None = None,
                      conns: dict | None = None) -> str:
    from datetime import UTC, datetime as _dt
    auto_renew = bool(d.get("auto_renew", True))
    is_paused = bool(d.get("is_paused", False))
    # Остаток ПЕР-ПОДПИСКИ для месячной (оплачено до истечения) — общий хелпер с ЛК.
    _sub_left = device_service.monthly_sub_left_label(d, _dt.now(UTC))
    sub_left_line = f"\nОсталось: ⏳ {_sub_left}" if _sub_left else ""
    quota_line = ""
    if quota and quota.get("total_gb", 0) > 0:  # total 0 = лимит не задан → не показываем
        quota_line = f"\nТрафик за месяц: {quota['used_gb']} из {quota['total_gb']} ГБ"
    # «Подключено N из M» — сколько устройств/приложений на подписке (HWID-слоты).
    conns_line = ""
    if conns:
        conns_line = f"\nПодключено: {conns['used']} из {conns['cap']}"
    return (
        f"{_device_status_icon(d['os'])} <b>{d['name'] or '—'}</b>\n"
        f"ID: <code>{d.get('device_short') or '—'}</code>\n"
        # ОС в карточке НЕ показываем: пикер ОС выключен (DEVICE_OS_PICKER_ENABLED),
        # у новых подписок там «any», а fp подбирается по UA запроса — строка клиенту
        # ничего не говорит. Само поле d['os'] живо (иконка статуса, легаси-подписки).
        f"Тариф: {d.get('plan_name') or '—'}"
        + (f" ({d['plan_price']:.2f}₽/день)" if d.get('plan_price') else "")
        + sub_left_line
        + quota_line
        + conns_line
        + f"\nСтатус: {_device_status_label(is_paused, auto_renew)}"
        + f"\nДобавлено: {d['created']}"
        + f"\nАвтопродление: {'✅ вкл' if auto_renew else '❌ выкл'}"
        + (" (удалится после истечения оплаченного периода)"
           if d.get("delete_on_expiry")
           else ("" if auto_renew or is_paused
                 else " (отключится в следующее списание)"))
    )


@dp.callback_query(F.data.startswith("dev:list"))
async def cb_dev_list(callback: types.CallbackQuery):
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    # dev:list  или  dev:list:<page>
    parts = callback.data.split(":")
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    text, kb = await _render_devices_list(user_id, page)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data == "noop")
async def cb_noop(callback: types.CallbackQuery):
    # Кнопка-индикатор страницы («N/total») — кликабельна, но действий нет:
    # просто гасим «часики» на кнопке.
    await callback.answer()


# Sprint 2.B hotfix: «🏠 Главное меню» — единый callback для всех топиков.
# Шлёт main reply-keyboard, чтобы юзер мог нажать любую кнопку и попасть
# обратно в основной flow. Сообщение короткое (1 emoji + 1 слово), Telegram
# желательно не должен из него делать новый топик.
@dp.callback_query(F.data == "nav:home")
async def cb_nav_home(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    # Sprint 14 fix: переадресуем на act_main_menu (с балансом, устройствами,
    # render-placeholder'ами, extract_inline_buttons). Раньше отправлялся
    # сырой await msg("main_menu") — placeholders оставались как
    # «{balance_total}» и [[...|cmd:...]] как plain text.
    # Через _EditProxy «🏠 Главное меню» правит текущую страницу на месте
    # (не плодит сообщение); если у меню reply-клавиатура — graceful fallback
    # на новое сообщение.
    target = _EditProxy(callback.message, callback.from_user, screen="main_menu")
    try:
        await act_main_menu(target, callback.bot)
    except Exception as e:
        log.exception("nav:home → act_main_menu failed: %s", e)
        await callback.answer("Ошибка", show_alert=True)
        return
    await callback.answer()


@dp.callback_query(F.data.startswith("menu:page:"))
async def cb_menu_page(callback: types.CallbackQuery, state: FSMContext):
    # Листание кнопок главного меню (edit-in-place).
    await state.clear()
    parts = callback.data.split(":")
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    target = _EditProxy(callback.message, callback.from_user, screen="main_menu")
    try:
        await act_main_menu(target, callback.bot, page=page)
    except Exception as e:
        log.exception("menu:page → act_main_menu failed: %s", e)
        await callback.answer("Ошибка", show_alert=True)
        return
    await callback.answer()


@dp.callback_query(F.data.startswith("dev:view:"))
async def cb_dev_view(callback: types.CallbackQuery):
    device_id = callback.data.split(":", 2)[2]
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        devices = await device_service.list_user_devices(conn, user_id)
        d = next((x for x in devices if x["id"] == device_id), None)
        if not d:
            await callback.answer("Устройство не найдено", show_alert=True)
            return
        # Квота (обход-тарифы) — origin-карта кэширована 5 мин; fail-soft.
        quota = None
        # is_bonus — бонус-устройство пробного обход-тарифа тоже имеет квоту
        # (у него is_bypass может быть не выставлен на самом устройстве).
        if d.get("is_bypass") or d.get("is_bonus") or d.get("billing_period") == "month":
            try:
                quota = await device_service.bypass_quota_usage(conn, user_id, device_id)
            except Exception as e:
                log.warning("bot device quota %s: %s", device_id, e)
        conns = await _device_connections(conn, device_id)   # «Подключено N из M», fail-soft
    await callback.message.edit_text(
        _device_view_text(d, quota, conns), parse_mode="HTML",
        reply_markup=_device_actions_kb(device_id, bool(d.get("auto_renew", True)),
                                        bool(d.get("is_paused", False)),
                                        d.get("billing_period") or "day"),
    )
    await callback.answer()


def _conn_title_sub(it: dict) -> tuple[str, str]:
    """Заголовок (модель/приложение) + подзаголовок («app версия · ОС версия»)
    карточки подключения. Та же логика, что в ЛК (_connTitle/_connSubtitle)."""
    title = it.get("device_model") or it.get("app_name") or "Устройство"
    parts = []
    if it.get("device_model"):
        app = " ".join(x for x in (it.get("app_name"), it.get("app_version")) if x)
        if app:
            parts.append(app)
    elif it.get("app_version"):
        parts.append("v" + str(it["app_version"]))
    os_ = " ".join(x for x in (it.get("device_os"), it.get("os_version")) if x)
    if os_:
        parts.append(os_)
    return title, " · ".join(parts)


@dp.callback_query(F.data.startswith("dev:conns:"))
async def cb_dev_conns(callback: types.CallbackQuery):
    """Список подключённых устройств/приложений подписки (view-only; управление —
    в ЛК на сайте)."""
    device_id = callback.data.split(":", 2)[2]
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        owns = await conn.fetchval(
            "SELECT 1 FROM devices WHERE id = $1 AND user_id = $2", device_id, user_id)
        if not owns:
            await callback.answer("Устройство не найдено", show_alert=True)
            return
        conns = await _device_connections(conn, device_id)
    e = _html.escape
    lines = ["📱 <b>Подключённые устройства</b>"]
    if conns:
        lines[0] += f"\nПодключено: {conns['used']} из {conns['cap']}"
        if not conns["items"]:
            lines.append("\nПока нет подключений — добавьте приложение через\n"
                         "«🔗 Получить ссылку и QR-код».")
        for it in conns["items"]:
            title, sub = _conn_title_sub(it)
            block = f"\n• <b>{e(title)}</b>"
            if sub:
                block += f"\n  {e(sub)}"
            block += f"\n  Активность: {e(hwid_connections.humanize_since(it.get('last_seen')))}"
            lines.append(block)
    else:
        lines.append("\nНе удалось загрузить список.")
    lines.append("\n\n<i>Удалить или заблокировать устройство можно в личном кабинете на сайте.</i>")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="« Назад", callback_data=f"dev:view:{device_id}")],
    ])
    try:
        await callback.message.edit_text("\n".join(lines), parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        await callback.message.answer("\n".join(lines), parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("dev:users:"))
async def cb_dev_users(callback: types.CallbackQuery, device_id: str | None = None):
    """Экран выбора числа пользователей месячного устройства (обход-тариф).
    `device_id` можно передать явно — так этот экран переиспользует «👥 Докупить
    место» из флоу добавления подписки (там свой callback_data)."""
    device_id = device_id or callback.data.split(":", 2)[2]
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT COALESCE(d.user_count, 1) AS user_count, d.plan_id,
                      COALESCE(p.billing_period, 'day') AS billing_period
                 FROM devices d LEFT JOIN plans p ON p.id = d.plan_id
                WHERE d.id = $1 AND d.user_id = $2""",
            device_id, user_id,
        )
        plan = await users_store.get_plan(conn, int(row["plan_id"])) if row and row["plan_id"] else None
    if not row or row["billing_period"] != "month":
        await callback.answer("Недоступно для этого тарифа.", show_alert=True)
        return
    cur = int(row["user_count"] or 1)
    tiers = _plan_tiers(plan)
    if not tiers:
        await callback.answer("У тарифа не настроена сетка цен.", show_alert=True)
        return
    rows = [
        [InlineKeyboardButton(
            text=_tier_button_label(plan, n, price, mark=(n == cur)),
            callback_data=f"dev:setusers:{device_id}:{n}",
        )]
        for n, price in tiers
    ]
    rows.append([InlineKeyboardButton(text="« Назад", callback_data=f"dev:view:{device_id}")])
    await callback.message.edit_text(
        f"Сейчас в подписке: <b>{bypass.devices_label(cur)}</b>\n"
        "Повышение — доплата разницы до конца месяца, понижение — без возврата.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("dev:setusers:"))
async def cb_dev_setusers(callback: types.CallbackQuery):
    _, _, device_id, n = callback.data.split(":", 3)
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        try:
            res = await device_service.change_user_count(
                conn, user_id, device_id, int(n),
            )
        except device_service.DeviceError as e:
            await callback.answer(str(e), show_alert=True)
            return
        devices = await device_service.list_user_devices(conn, user_id)
    ch = float(res.get("charged") or 0.0)
    note = (f"✅ Теперь {bypass.devices_label(res['user_count'])}"
            + (f", списано {ch:.2f}₽" if ch > 0 else ""))
    d = next((x for x in devices if x["id"] == device_id), None)
    if d:
        try:
            await callback.message.edit_text(
                _device_view_text(d), parse_mode="HTML",
                reply_markup=_device_actions_kb(
                    device_id, bool(d.get("auto_renew", True)),
                    bool(d.get("is_paused", False)),
                    d.get("billing_period") or "day",
                ),
            )
        except Exception:
            pass
    await callback.answer(note, show_alert=True)


@dp.callback_query(F.data.startswith("dev:buygb:"))
async def cb_dev_buygb(callback: types.CallbackQuery):
    """Экран докупки трафика: кнопки-пресеты (из BYPASS_GB_PACKS) + произвольно."""
    device_id = callback.data.split(":", 2)[2]
    price_gb = bypass_settings.overage_price_per_gb()
    rows = [
        [InlineKeyboardButton(
            text=f"{n} ГБ · {bypass.gb_purchase_price(n, price_gb):.0f}₽",
            callback_data=f"dev:gbpick:{device_id}:{n}")
         for n in row]
        for row in bypass.gb_pack_rows(bypass_settings.gb_packs())
    ]
    rows.append([InlineKeyboardButton(
        text="✏️ Другое количество", callback_data=f"dev:gbcustom:{device_id}")])
    rows.append([InlineKeyboardButton(
        text="← Отмена", callback_data=f"dev:view:{device_id}")])
    await callback.message.edit_text(
        f"Сколько ГБ докупить? ({price_gb:.0f}₽ за 1 ГБ)\n\n"
        "Пакет добавится к остатку и переносится на следующий месяц, пока не "
        "израсходуется (тарифная квота обновляется отдельно).\n\n"
        "ℹ️ Учитывается весь трафик: 100% входящий + 100% исходящий.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await callback.answer()


async def _do_buy_gb(callback: types.CallbackQuery, device_id: str, gb: int):
    """Общий путь докупки: списать + add_gb, обновить карточку. Ошибки (в т.ч.
    нехватка баланса) — алертом."""
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        try:
            res = await device_service.buy_gb(conn, user_id, device_id, gb)
        except device_service.DeviceError as e:  # вкл. InsufficientBalanceError
            await callback.answer(str(e), show_alert=True)
            return
        devices = await device_service.list_user_devices(conn, user_id)
    note = (f"✅ +{res['gb']} ГБ (списано {res['price']:.0f}₽). "
            f"Итоговая квота: {res['total_gb']} ГБ")
    d = next((x for x in devices if x["id"] == device_id), None)
    if d:
        try:
            await callback.message.edit_text(
                _device_view_text(d), parse_mode="HTML",
                reply_markup=_device_actions_kb(
                    device_id, bool(d.get("auto_renew", True)),
                    bool(d.get("is_paused", False)),
                    d.get("billing_period") or "day",
                ),
            )
        except Exception:
            pass
    await callback.answer(note, show_alert=True)


@dp.callback_query(F.data.startswith("dev:gbpick:"))
async def cb_dev_gbpick(callback: types.CallbackQuery):
    _, _, device_id, gb = callback.data.split(":", 3)
    await _do_buy_gb(callback, device_id, int(gb))


@dp.callback_query(F.data.startswith("dev:gbcustom:"))
async def cb_dev_gbcustom(callback: types.CallbackQuery, state: FSMContext):
    device_id = callback.data.split(":", 2)[2]
    await state.set_state(BuyGb.waiting_amount)
    await state.update_data(device_id=device_id)
    price_gb = bypass_settings.overage_price_per_gb()
    await callback.message.answer(
        f"Введите количество ГБ числом ({price_gb:.0f}₽ за 1 ГБ):")
    await callback.answer()


@dp.message(BuyGb.waiting_amount)
async def fsm_buygb(message: types.Message, state: FSMContext):
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("Нужно целое число ГБ больше 0. Попробуйте ещё раз.")
        return
    data = await state.get_data()
    device_id = data.get("device_id")
    await state.clear()
    user_id = await _resolve_user_id(message.from_user.id)
    if not user_id or not device_id:
        await message.answer("Аккаунт или подписка не найдены.")
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        try:
            res = await device_service.buy_gb(conn, user_id, device_id, int(raw))
        except device_service.DeviceError as e:
            await message.answer(str(e))
            return
    await message.answer(
        f"✅ +{res['gb']} ГБ (списано {res['price']:.0f}₽). "
        f"Итоговая квота: {res['total_gb']} ГБ")


@dp.callback_query(F.data.startswith("dev:autorenew:"))
async def cb_dev_autorenew(callback: types.CallbackQuery):
    device_id = callback.data.split(":", 2)[2]
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        devices = await device_service.list_user_devices(conn, user_id)
        d = next((x for x in devices if x["id"] == device_id), None)
        if not d:
            await callback.answer("Устройство не найдено", show_alert=True)
            return
        new_state = not bool(d.get("auto_renew", True))
        try:
            res = await device_service.set_auto_renew(
                conn, user_id, device_id, new_state,
            )
        except device_service.DeviceError as e:
            await callback.answer(str(e), show_alert=True)
            return
        # Перечитываем для актуального экрана.
        devices2 = await device_service.list_user_devices(conn, user_id)
    d2 = next((x for x in devices2 if x["id"] == device_id), d)
    if new_state:
        note = "✅ Автопродление включено"
        if res.get("reactivated"):
            ch = float(res.get("charged") or 0.0)
            note += (f" · подписка активна (списано {ch:.2f}₽ за остаток дня)"
                     if ch > 0 else " · подписка активна")
    else:
        note = "❌ Выключено — подписка отключится в следующее списание"
    try:
        await callback.message.edit_text(
            _device_view_text(d2), parse_mode="HTML",
            reply_markup=_device_actions_kb(device_id, new_state,
                                            bool(d2.get("is_paused", False)),
                                            d2.get("billing_period") or "day"),
        )
    except Exception:
        pass
    await callback.answer(note, show_alert=True)


@dp.callback_query(F.data.startswith("dev:resume:"))
async def cb_dev_resume(callback: types.CallbackQuery):
    device_id = callback.data.split(":", 2)[2]
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        try:
            # InsufficientBalanceError — подкласс DeviceError, ловим одним except
            # (в str(e) уже готовое «Нужен баланс минимум …»).
            res = await device_service.resume_device(conn, user_id, device_id)
        except device_service.DeviceError as e:
            await callback.answer(str(e), show_alert=True)
            return
        devices = await device_service.list_user_devices(conn, user_id)
    d = next((x for x in devices if x["id"] == device_id), None)
    ch = float(res.get("charged") or 0.0)
    _span = res.get("span") or "за остаток дня"
    note = ("▶️ Устройство возобновлено"
            + (f" (списано {ch:.2f}₽ {_span})" if ch > 0 else ""))
    if d:
        try:
            await callback.message.edit_text(
                _device_view_text(d), parse_mode="HTML",
                reply_markup=_device_actions_kb(
                    device_id, bool(d.get("auto_renew", True)),
                    bool(d.get("is_paused", False)),
                    d.get("billing_period") or "day",
                ),
            )
        except Exception:
            pass
    await callback.answer(note, show_alert=True)


@dp.callback_query(F.data.startswith("dev:qr:"))
async def cb_dev_qr(callback: types.CallbackQuery, device_id: str | None = None):
    # device_id можно передать явно — так этот же экран переиспользует
    # «📱 Подключить в существующую» из флоу добавления (callback там свой).
    device_id = device_id or callback.data.split(":", 2)[2]
    # APP_PICKER_ENABLED=False → старое поведение (одиночный QR открытой ссылки).
    if not config.APP_PICKER_ENABLED:
        sub_url = await device_service._sub_url(device_id)
        png = _make_qr_png(sub_url)
        await callback.message.answer_photo(
            BufferedInputFile(png, filename=f"qr_{device_id[:8]}.png"),
            caption=f"📲 QR-код подписки\n\n<code>{sub_url}</code>",
            parse_mode="HTML",
        )
        await callback.answer()
        return
    # Экран выбора приложения В БОТЕ (edit-in-place на карточке устройства).
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    os_value = await _device_os_for_user(device_id, user_id)
    if os_value is None:
        await callback.answer("Устройство не найдено.", show_alert=True)
        return
    text = await msg("device_pick_app")
    kb = _app_picker_kb(os_value, device_id)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("appsel:"))
async def cb_app_select(callback: types.CallbackQuery, state: FSMContext):
    """Выбор приложения → per-app экран (текст, edit-in-place — не плодим
    сообщения). QR — по кнопке «📷 Показать QR».

    device_id='new' — ОТЛОЖЕННОЕ добавление: устройства ещё нет, показываем
    подтверждение с тарифом/суммой, создаём только на «✅ Добавить»."""
    parts = callback.data.split(":", 2)
    if len(parts) < 3:
        await callback.answer()
        return
    app_id, device_id = parts[1], parts[2]
    if device_id == "new":
        await _confirm_deferred_add(callback, state, app_id)
        return
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    os_value = await _device_os_for_user(device_id, user_id)
    if os_value is None:
        await callback.answer("Устройство не найдено.", show_alert=True)
        return
    await callback.answer("Готовлю ссылку…")
    text, kb = await _render_app_screen(app_id, device_id, os_value)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb,
                                         disable_web_page_preview=True)
    except TelegramBadRequest:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb,
                                      disable_web_page_preview=True)


@dp.callback_query(F.data.startswith("appqr:"))
async def cb_app_qr(callback: types.CallbackQuery):
    """«📷 Показать QR» — единственное место, где шлём фото QR (отдельным
    сообщением и только по клику)."""
    parts = callback.data.split(":", 2)
    if len(parts) < 3:
        await callback.answer()
        return
    app_id, device_id = parts[1], parts[2]
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    os_value = await _device_os_for_user(device_id, user_id)
    if os_value is None:
        await callback.answer("Устройство не найдено.", show_alert=True)
        return
    await callback.answer()
    sub_url = await device_service._sub_url(device_id)
    link = await app_links.build_app_link_cached(device_id, app_id, sub_url, os_value)
    meta = app_registry.app_meta(app_id) or {}
    app_title = meta.get("title", app_id)
    png = _make_qr_png(link.qr_payload)
    await callback.message.answer_photo(
        BufferedInputFile(png, filename=f"qr_{app_id}_{device_id[:8]}.png"),
        caption=f"📷 QR — {app_title}\n\n<code>{link.qr_payload}</code>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[_HOME_BTN]]),
    )


@dp.callback_query(F.data.startswith("appback:"))
async def cb_app_back(callback: types.CallbackQuery):
    """«Назад» с экрана приложения → снова экран выбора приложения
    (edit-in-place: экран приложения теперь текст, не фото)."""
    device_id = callback.data.split(":", 1)[1]
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    os_value = await _device_os_for_user(device_id, user_id)
    if os_value is None:
        await callback.answer("Устройство не найдено.", show_alert=True)
        return
    text = await msg("device_pick_app")
    kb = _app_picker_kb(os_value, device_id)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("appdl:"))
async def cb_app_download(callback: types.CallbackQuery):
    """Меню скачивания приложения (вложенность). Одна группа (напр. только
    iOS/Mac) → сразу её варианты; несколько — кнопка на группу, у группы с >1
    вариантом (iOS/Mac → App Store|dmg, Android → Google Play|APK) открывается
    подменю (appdlg)."""
    parts = callback.data.split(":", 2)
    if len(parts) < 3:
        await callback.answer()
        return
    app_id, device_id = parts[1], parts[2]
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    os_value = await _device_os_for_user(device_id, user_id)
    if os_value is None:
        await callback.answer("Устройство не найдено.", show_alert=True)
        return
    groups = _app_store_groups_safe(app_id)
    if not groups:
        await callback.answer("Ссылки на скачивание не настроены.", show_alert=True)
        return
    meta = app_registry.app_meta(app_id) or {}
    app_title = _html.escape(meta.get("title", app_id))
    rows: list[list[InlineKeyboardButton]] = []
    if len(groups) == 1:
        # Единственная группа → сразу её варианты (без лишнего уровня).
        g = groups[0]
        for o in g["options"]:
            rows.append([InlineKeyboardButton(
                text=f"{g['emoji']} {o['label']}", url=o["url"])])
        prompt = "Выберите вариант:"
    else:
        for g in groups:
            if len(g["options"]) == 1:
                rows.append([InlineKeyboardButton(
                    text=f"{g['emoji']} {g['label']}", url=g["options"][0]["url"])])
            else:
                rows.append([InlineKeyboardButton(
                    text=f"{g['emoji']} {g['label']}",
                    callback_data=f"appdlg:{app_id}:{g['group']}:{device_id}")])
        prompt = "Выберите вашу систему:"
    rows.append([InlineKeyboardButton(
        text="« Назад", callback_data=f"appsel:{app_id}:{device_id}")])
    rows.append([_HOME_BTN])
    text = f"⬇️ <b>Скачать {app_title}</b>\n\n{prompt}"
    await _edit_or_answer(callback.message, text, InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@dp.callback_query(F.data.startswith("appdlg:"))
async def cb_app_download_group(callback: types.CallbackQuery):
    """Подменю варианта скачивания внутри группы (iOS/Mac → App Store|dmg,
    Android → Google Play|APK)."""
    parts = callback.data.split(":", 3)
    if len(parts) < 4:
        await callback.answer()
        return
    app_id, group_key, device_id = parts[1], parts[2], parts[3]
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    os_value = await _device_os_for_user(device_id, user_id)
    if os_value is None:
        await callback.answer("Устройство не найдено.", show_alert=True)
        return
    group = next((g for g in _app_store_groups_safe(app_id)
                  if g["group"] == group_key), None)
    if not group:
        await callback.answer("Ссылки на скачивание не настроены.", show_alert=True)
        return
    meta = app_registry.app_meta(app_id) or {}
    app_title = _html.escape(meta.get("title", app_id))
    rows = [
        [InlineKeyboardButton(text=f"{group['emoji']} {o['label']}", url=o["url"])]
        for o in group["options"]
    ]
    rows.append([InlineKeyboardButton(
        text="« Назад", callback_data=f"appdl:{app_id}:{device_id}")])
    rows.append([_HOME_BTN])
    text = f"⬇️ <b>{app_title} — {_html.escape(group['label'])}</b>\n\nВыберите вариант:"
    await _edit_or_answer(callback.message, text, InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@dp.callback_query(F.data.startswith("dev:upkey:"))
async def cb_dev_upkey_confirm(callback: types.CallbackQuery):
    """Подтверждение ПЕРЕД ротацией ключа (как в ЛК): старый ключ перестанет
    работать у всех. Реальная ротация — dev:upkeyok. Без фетча устройства —
    предупреждение общее, валидация в cb_dev_upkey."""
    device_id = callback.data.split(":", 2)[2]
    text = ("⚠️ <b>Обновить ключ?</b>\n\n"
            "Старый ключ перестанет работать у <b>ВСЕХ</b>, кто пользуется этой "
            "подпиской.\n\n"
            "Чтобы просто добавить человека — это <b>не нужно</b>: откройте "
            "«🔗 Получить ссылку и QR-код».")
    kb = _colorize_kb(InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Обновить ключ",
                              callback_data=f"dev:upkeyok:{device_id}")],
        [InlineKeyboardButton(text="← Отмена", callback_data=f"dev:view:{device_id}")],
    ]))
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("dev:upkeyok:"))
async def cb_dev_upkey(callback: types.CallbackQuery):
    device_id = callback.data.split(":", 2)[2]
    await callback.answer("Обновляю ключ…")
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    # Индикация — правим ТЕКУЩЕЕ сообщение (карточку устройства), не плодим новое.
    _home_kb = InlineKeyboardMarkup(inline_keyboard=[[_HOME_BTN]])
    try:
        await callback.message.edit_text(
            "⏳ <b>Обновляем ключ</b>\n<i>Подключаемся к серверам...</i>",
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            result = await device_service.update_device_key(conn, user_id, device_id)
    except device_service.DeviceError as e:
        # Ошибки — plain text (в тексте исключения могут быть < >), правим на месте.
        try:
            await callback.message.edit_text(f"❌ {e}", reply_markup=_home_kb)
        except TelegramBadRequest:
            await callback.message.answer(f"❌ {e}", reply_markup=_home_kb)
        return
    except Exception as e:
        log.exception("update_device_key failed")
        try:
            await callback.message.edit_text(f"❌ Не удалось обновить ключ: {e}",
                                             reply_markup=_home_kb)
        except TelegramBadRequest:
            await callback.message.answer(f"❌ Не удалось обновить ключ: {e}",
                                          reply_markup=_home_kb)
        return
    if not config.APP_PICKER_ENABLED:
        # Старое поведение — одиночный QR открытой ссылки. QR = фото, текстовое
        # сообщение им не заменить (Telegram) — единственный случай нового сообщения.
        sub_url = result["sub_url"]
        png = _make_qr_png(sub_url)
        caption = await msg("device_key_updated", sub_url=sub_url)
        caption, inline_kb = extract_inline_buttons(caption)
        await callback.message.answer_photo(
            BufferedInputFile(png, filename="qr_new_key.png"),
            caption=caption,
            parse_mode="HTML",
            reply_markup=inline_kb,
        )
        return
    # Ключ ротирован → device_id новый; правим то же сообщение в экран выбора
    # приложения (edit-in-place, без нового сообщения).
    new_device_id = result["new_device_id"]
    os_value = await _device_os_for_user(new_device_id, user_id) or "iOS"
    text = ("🔄 <b>Ключ обновлён.</b> Старая подписка больше не работает.\n\n"
            "Выберите приложение для подключения:")
    await _edit_or_answer(callback.message, text, _app_picker_kb(os_value, new_device_id))


@dp.callback_query(F.data.startswith("dev:del:"))
async def cb_dev_del_confirm(callback: types.CallbackQuery):
    device_id = callback.data.split(":", 2)[2]
    # Статус устройства нужен, чтобы текст не врал про «оплачено» для паузы и чтобы
    # решить, удаляем сразу (pending/пауза) или отложенно (активная оплаченная).
    is_paused, auto_renew = False, True
    billing_period, activated = "day", True
    user_id = await _resolve_user_id(callback.from_user.id)
    if user_id:
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            devices = await device_service.list_user_devices(conn, user_id)
        d = next((x for x in devices if x["id"] == device_id), None)
        if d:
            is_paused = bool(d.get("is_paused", False))
            auto_renew = bool(d.get("auto_renew", True))
            billing_period = d.get("billing_period") or "day"
            activated = d.get("activated_at") is not None
    text, offer_arenoff, deferred = device_service.delete_confirm_prompt(
        is_paused, auto_renew, billing_period, activated)
    del_label = "🗑 Удалить в конце периода" if deferred else "🗑 Удалить сейчас"
    rows = [[InlineKeyboardButton(text=del_label,
                                  callback_data=f"dev:delok:{device_id}")]]
    if offer_arenoff:
        rows.append([InlineKeyboardButton(
            text="🔁 Отключить автопродление",
            callback_data=f"dev:arenoff:{device_id}")])
    rows.append([InlineKeyboardButton(text="← Отмена",
                                      callback_data=f"dev:view:{device_id}")])
    await callback.message.edit_text(
        text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("dev:arenoff:"))
async def cb_dev_arenoff(callback: types.CallbackQuery):
    """«Отключить автопродление» с экрана подтверждения удаления (= «удалить при
    следующем списании»): устройство доживает оплаченный день и отключается в
    ближайший биллинг, данные сохраняются. Явно ставим auto_renew=False."""
    device_id = callback.data.split(":", 2)[2]
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        try:
            await device_service.set_auto_renew(conn, user_id, device_id, False)
        except device_service.DeviceError as e:
            await callback.answer(str(e), show_alert=True)
            return
        devices = await device_service.list_user_devices(conn, user_id)
    d = next((x for x in devices if x["id"] == device_id), None)
    note = ("❌ Автопродление выключено — подписка доживёт оплаченный день и "
            "отключится при следующем списании")
    if d:
        try:
            await callback.message.edit_text(
                _device_view_text(d), parse_mode="HTML",
                reply_markup=_device_actions_kb(
                    device_id, bool(d.get("auto_renew", True)),
                    bool(d.get("is_paused", False)),
                    d.get("billing_period") or "day",
                ),
            )
        except Exception:
            pass
    await callback.answer(note, show_alert=True)


@dp.callback_query(F.data.startswith("dev:delok:"))
async def cb_dev_del_apply(callback: types.CallbackQuery):
    device_id = callback.data.split(":", 2)[2]
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            res = await device_service.request_delete(conn, user_id, device_id)
    except device_service.DeviceError as e:
        await callback.answer(str(e), show_alert=True)
        return
    if res.get("deferred"):
        # Активная оплаченная подписка — не удалили сразу: доживёт оплаченный период и
        # удалится автоматически. Показываем карточку (она ещё активна) + поясняем.
        period_ru = "месяца" if res.get("billing_period") == "month" else "суток"
        note = ("✅ Удаление запланировано — подписка доживёт оплаченный период "
                f"(до конца {period_ru}) и будет удалена автоматически после его "
                "истечения. Чтобы отменить — включите автопродление.")
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            devices = await device_service.list_user_devices(conn, user_id)
        d = next((x for x in devices if x["id"] == device_id), None)
        if d:
            try:
                await callback.message.edit_text(
                    _device_view_text(d), parse_mode="HTML",
                    reply_markup=_device_actions_kb(
                        device_id, bool(d.get("auto_renew", True)),
                        bool(d.get("is_paused", False)),
                        d.get("billing_period") or "day"),
                )
            except Exception:
                pass
        await callback.answer(note, show_alert=True)
        return
    text, kb = await _render_devices_list(user_id)
    await callback.message.edit_text((await msg("device_deleted_ok")) + "\n\n" + text,
                                      parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("dev:plan:"))
async def cb_dev_plan_pick(callback: types.CallbackQuery):
    device_id = callback.data.split(":", 2)[2]
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        device = await users_store.get_device_with_plan(conn, device_id)
        plans = await users_store.get_plans_for_user(
            conn, user_id, active_only=True,
        )
    if not device or device["user_id"] != user_id:
        await callback.answer("Устройство не найдено.", show_alert=True)
        return
    # СТАРШИЕ дневные тарифы (дороже текущего) + МЕСЯЧНЫЕ (переход подневный→месячный,
    # та же ссылка, разовое списание за месяц). Понижение дневного / смена между
    # месячными — не даём (для младшего нужно новое устройство).
    cur_price = float(device.get("plan_price") or 0.0)
    cur_monthly = (device.get("billing_period") == "month")

    def _offer(p):
        if (p.get("billing_period") or "day") == "month":
            return not cur_monthly
        return float(p["price_per_day"]) > cur_price

    plans = [p for p in plans if _offer(p)]
    if not plans:
        await callback.answer(
            "Доступных тарифов для перехода нет — для младшего создайте новую подписку.",
            show_alert=True,
        )
        return
    rows = [
        [InlineKeyboardButton(
            text=f"{p['name']} · {_plan_price_str(p)}",
            callback_data=f"dev:planset:{device_id}:{p['id']}",
        )]
        for p in plans
    ]
    rows.append([InlineKeyboardButton(text="← Назад", callback_data=f"dev:view:{device_id}")])
    await callback.message.edit_text(
        "🏷 Выберите тариф. Дневной старше — доплата за остаток дня; "
        "месячный — разовое списание за месяц, ссылка та же.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("dev:planset:"))
async def cb_dev_plan_apply(callback: types.CallbackQuery):
    _, _, device_id, plan_id = callback.data.split(":", 3)
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            new_plan = await device_service.change_device_plan(
                conn, user_id, device_id, int(plan_id),
            )
    except device_service.DeviceError as e:
        await callback.answer(str(e), show_alert=True)
        return
    await callback.message.edit_text(
        f"✅ Тариф изменён на <b>{new_plan['name']}</b> "
        f"({_plan_price_str(new_plan)}). Ссылка подписки прежняя.",
        parse_mode="HTML",
        reply_markup=_device_actions_kb(device_id),
    )
    await callback.answer()


# ─── Переименование (FSM) ───
@dp.callback_query(F.data.startswith("dev:rename:"))
async def cb_dev_rename_start(callback: types.CallbackQuery, state: FSMContext):
    device_id = callback.data.split(":", 2)[2]
    await state.set_state(RenameDevice.waiting_name)
    await state.update_data(device_id=device_id)
    await callback.message.answer(await msg("device_rename_prompt"))
    await callback.answer()


@dp.message(RenameDevice.waiting_name)
async def fsm_rename(message: types.Message, state: FSMContext):
    raw = message.text or ""
    try:
        new_name = device_service.validate_device_name(raw)
    except device_service.DeviceError as e:
        # Стейт оставляем — юзер может попробовать ещё раз без повторного входа в FSM
        await message.answer(f"❌ {e}\n\nВведите имя ещё раз:")
        return
    data = await state.get_data()
    device_id = data.get("device_id")
    await state.clear()
    user_id = await _resolve_user_id(message.from_user.id)
    if not user_id:
        await message.answer("❌ Аккаунт не найден.")
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        await device_service.rename_device(conn, user_id, device_id, new_name)
    if not new_name:
        await message.answer("✅ Имя очищено (идентификация по короткому ID).")
    else:
        # new_name уже без < > после валидации; экранируем & для parse_mode=HTML.
        safe_name = new_name.replace("&", "&amp;")
        await message.answer(f"✅ Имя обновлено: <b>{safe_name}</b>", parse_mode="HTML")
    text, kb = await _render_devices_list(user_id)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


# ─── Добавление устройства (FSM) ───
def _add_entry_kb() -> InlineKeyboardMarkup:
    """Экран «Новое устройство» с двумя кнопками (с именем / без)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Добавить", callback_data="dev:addquick")],
        [InlineKeyboardButton(text="✏️ Задать имя", callback_data="dev:addname")],
        [InlineKeyboardButton(text="« Отмена", callback_data="nav:home")],
    ])


def _os_picker_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🍎 iOS / Mac", callback_data="dev_addos:iOS")],
        [InlineKeyboardButton(text="🤖 Android", callback_data="dev_addos:Android")],
        [InlineKeyboardButton(text="🪟 Windows", callback_data="dev_addos:Windows")],
        [InlineKeyboardButton(text="✖️ Отмена", callback_data="dev_addos:cancel")],
    ])


async def _edit_or_answer(message: types.Message, text: str, kb: InlineKeyboardMarkup) -> None:
    """edit-in-place (не плодим сообщения); fallback на новое, если нельзя."""
    try:
        await message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        await message.answer(text, parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data == "dev:add")
async def cb_dev_add(callback: types.CallbackQuery, state: FSMContext):
    # Экран «Новое устройство» с 2 кнопками (edit-in-place, не новое сообщение).
    await state.clear()
    await _edit_or_answer(callback.message, await msg("device_add_choose"), _add_entry_kb())
    await callback.answer()


@dp.callback_query(F.data == "dev:addquick")
async def cb_dev_add_quick(callback: types.CallbackQuery, state: FSMContext):
    """«➕ Добавить» — без имени, сразу к выбору ОС (edit-in-place). Если выбор ОС
    отключён (DEVICE_OS_PICKER_ENABLED=False) — минуем ОС, сразу к тарифу."""
    await state.clear()
    await state.update_data(name="")
    if not config.DEVICE_OS_PICKER_ENABLED:
        user_id = await _resolve_user_id(callback.from_user.id)
        if not user_id:
            await state.clear()
            await callback.answer("Аккаунт не найден.", show_alert=True)
            return
        await _goto_plan_picker(callback.message, user_id, state)
        await callback.answer()
        return
    await state.set_state(AddDevice.waiting_os)
    await _edit_or_answer(callback.message, await msg("device_choose_os"), _os_picker_kb())
    await callback.answer()


@dp.callback_query(F.data == "dev:addname")
async def cb_dev_add_name(callback: types.CallbackQuery, state: FSMContext):
    """«✏️ Задать имя» — промпт имени edit-in-place; запоминаем сообщение флоу,
    чтобы fsm_add_name отредактировал его после ввода (без новых сообщений)."""
    await state.set_state(AddDevice.waiting_name)
    await state.update_data(flow_chat_id=callback.message.chat.id,
                            flow_msg_id=callback.message.message_id)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="« Отмена", callback_data="nav:home")]])
    await _edit_or_answer(callback.message, await msg("device_add_name_prompt"), kb)
    await callback.answer()


@dp.message(AddDevice.waiting_name)
async def fsm_add_name(message: types.Message, state: FSMContext, bot: Bot):
    raw = message.text or ""
    try:
        name = device_service.validate_device_name(raw)
    except device_service.DeviceError as e:
        await message.answer(f"❌ {e}\n\nВведите имя ещё раз:")
        return
    await state.update_data(name=name)
    await state.set_state(AddDevice.waiting_os)
    data = await state.get_data()
    # Удаляем введённое юзером имя (в приватном чате боту можно) — не плодим.
    try:
        await message.delete()
    except Exception:
        pass
    # Правим flow-сообщение на месте (промпт имени → выбор ОС / сразу тариф).
    flow_chat_id = data.get("flow_chat_id")
    flow_msg_id = data.get("flow_msg_id")
    # Выбор ОС отключён → минуем его, сразу к тарифу (os='any').
    if not config.DEVICE_OS_PICKER_ENABLED:
        user_id = await _resolve_user_id(message.from_user.id)
        if not user_id:
            await state.clear()
            await message.answer("Аккаунт не найден.")
            return
        await state.update_data(os="any")
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            plans = await users_store.get_plans_for_user(conn, user_id, active_only=True)
        if not plans:
            await state.clear()
            await message.answer("❌ Тарифов нет — обратитесь в поддержку.")
            return
        await state.set_state(AddDevice.waiting_plan)
        kb = _plan_picker_kb(plans)
        if flow_chat_id and flow_msg_id:
            try:
                await bot.edit_message_text(
                    "Выберите тариф:", chat_id=flow_chat_id,
                    message_id=flow_msg_id, reply_markup=kb)
                return
            except Exception:
                pass
        await message.answer("Выберите тариф:", reply_markup=kb)
        return
    edited = False
    if flow_chat_id and flow_msg_id:
        try:
            await bot.edit_message_text(
                await msg("device_choose_os"),
                chat_id=flow_chat_id, message_id=flow_msg_id,
                reply_markup=_os_picker_kb(),
            )
            edited = True
        except Exception:
            pass
    if not edited:
        await message.answer(await msg("device_choose_os"), reply_markup=_os_picker_kb())


@dp.callback_query(AddDevice.waiting_os, F.data.startswith("dev_addos:"))
async def cb_add_os(callback: types.CallbackQuery, state: FSMContext):
    os_value = callback.data.split(":", 1)[1]
    if os_value == "cancel":
        await state.clear()
        await callback.message.edit_text("✖️ Отменено.")
        await callback.answer()
        return
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await state.clear()
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    await state.update_data(os=os_value)
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        plans = await users_store.get_plans_for_user(
            conn, user_id, active_only=True,
        )
    if not plans:
        await state.clear()
        await callback.message.edit_text("❌ Тарифов нет — обратитесь в поддержку.")
        await callback.answer()
        return
    await state.set_state(AddDevice.waiting_plan)
    await callback.message.edit_text(
        "Выберите тариф:", reply_markup=_plan_picker_kb(plans))
    await callback.answer()


def _plan_picker_kb(plans) -> InlineKeyboardMarkup:
    """Клавиатура выбора тарифа: тариф + ℹ️-описание, «« Назад (выбор ОС)», отмена."""
    rows = []
    for p in plans:
        row = [InlineKeyboardButton(
            text=_plan_button_label(p),
            callback_data=f"dev_addplan:{p['id']}",
        )]
        # Кнопка «читать описание» рядом с выбором — если у тарифа есть описание.
        # Короткое → всплывашка (не выходя из чата); длинное режется TG-alert'ом
        # (~200 симв.) → ведём на сайт /pricing?plan=<id> с полным описанием.
        _desc = (p.get("description") or "").strip()
        if _desc:
            row.append(_plan_info_button(p["id"], _desc))
        rows.append(row)
    # «Назад» ведёт на выбор ОС только если этот шаг включён; иначе (os-пикер выключен,
    # DEVICE_OS_PICKER_ENABLED=False) шага ОС нет → показываем просто «Отмена».
    if config.DEVICE_OS_PICKER_ENABLED:
        rows.append([InlineKeyboardButton(text="« Назад (выбор ОС)",
                                          callback_data="dev_addback:os")])
    rows.append([InlineKeyboardButton(text="✖️ Отмена", callback_data="dev_addplan:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _goto_plan_picker(message: types.Message, user_id: int, state: FSMContext) -> None:
    """Пропуск выбора ОС (DEVICE_OS_PICKER_ENABLED=False): os='any' → сразу выбор тарифа.
    Пикер приложений дальше покажет ВСЕ приложения (fp теперь по UA запроса, ОС-рудимент)."""
    await state.update_data(os="any")
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        plans = await users_store.get_plans_for_user(conn, user_id, active_only=True)
    if not plans:
        await state.clear()
        await _edit_or_answer(message, "❌ Тарифов нет — обратитесь в поддержку.",
                              InlineKeyboardMarkup(inline_keyboard=[[
                                  InlineKeyboardButton(text="« Домой", callback_data="nav:home")]]))
        return
    await state.set_state(AddDevice.waiting_plan)
    await _edit_or_answer(message, "Выберите тариф:", _plan_picker_kb(plans))


@dp.callback_query(AddDevice.waiting_plan, F.data == "dev_addback:os")
async def cb_add_back_os(callback: types.CallbackQuery, state: FSMContext):
    """«« Назад (выбор ОС)» с экрана тарифа → снова выбор ОС (edit-in-place)."""
    await state.set_state(AddDevice.waiting_os)
    await _edit_or_answer(callback.message, await msg("device_choose_os"), _os_picker_kb())
    await callback.answer()


@dp.callback_query(AddDevice.waiting_users, F.data == "dev_addback:plan")
async def cb_add_back_plan(callback: types.CallbackQuery, state: FSMContext):
    """«« Назад (выбор тарифа)» с экрана числа юзеров → снова выбор тарифа."""
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await state.clear()
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        plans = await users_store.get_plans_for_user(conn, user_id, active_only=True)
    if not plans:
        await state.clear()
        await callback.message.edit_text("❌ Тарифов нет — обратитесь в поддержку.")
        await callback.answer()
        return
    await state.set_state(AddDevice.waiting_plan)
    await _edit_or_answer(callback.message, "Выберите тариф:", _plan_picker_kb(plans))
    await callback.answer()


@dp.callback_query(AddDevice.waiting_plan, F.data.startswith("dev_plandesc:"))
async def cb_plan_desc(callback: types.CallbackQuery, state: FSMContext):
    """«Читать описание» тарифа — показываем описание всплывающим окном, не сбивая
    выбор (state и клавиатура тарифов остаются)."""
    plan_id = int(callback.data.split(":", 1)[1])
    viewer_id = await _resolve_user_id(callback.from_user.id)
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        plan = await users_store.selectable_plan(conn, plan_id, viewer_id)
    desc = ((plan or {}).get("description") or "").strip() or "Описание не задано."
    # show_alert popup ограничен ~200 симв. — обрезаем длинное.
    if len(desc) > 195:
        desc = desc[:195].rstrip() + "…"
    await callback.answer(desc, show_alert=True)


@dp.callback_query(AddDevice.waiting_plan, F.data.startswith("dev_addplan:"))
async def cb_add_plan(callback: types.CallbackQuery, state: FSMContext):
    val = callback.data.split(":", 1)[1]
    if val == "cancel":
        await state.clear()
        await callback.message.edit_text("✖️ Отменено.")
        await callback.answer()
        return
    plan_id = int(val)
    data = await state.get_data()
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await state.clear()
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    # Phase 5: месячный (обход) тариф с сеткой из >1 тира — спрашиваем число
    # пользователей отдельным шагом (цена зависит от N). Один тир / подневный —
    # сразу создаём (user_count=None → 1).
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        plan = await users_store.selectable_plan(conn, plan_id, user_id)
    if not plan:
        await callback.answer("Тариф недоступен.", show_alert=True)
        return
    tiers = _plan_tiers(plan)
    if plan and plan.get("billing_period") == "month" and len(tiers) > 1:
        await state.update_data(plan_id=plan_id)
        await state.set_state(AddDevice.waiting_users)
        rows = [
            [InlineKeyboardButton(
                text=_tier_button_label(plan, n, price),
                callback_data=f"dev_addusers:{n}",
            )]
            for n, price in tiers
        ]
        rows.append([InlineKeyboardButton(text="« Назад (выбор тарифа)",
                                          callback_data="dev_addback:plan")])
        rows.append([InlineKeyboardButton(text="✖️ Отмена", callback_data="dev_addusers:cancel")])
        await callback.message.edit_text(
            "Выберите количество устройств:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await callback.answer()
        return
    await _offer_app_pick(callback, state, data, plan_id, None)


@dp.callback_query(AddDevice.waiting_users, F.data.startswith("dev_addusers:"))
async def cb_add_users(callback: types.CallbackQuery, state: FSMContext):
    val = callback.data.split(":", 1)[1]
    if val == "cancel":
        await state.clear()
        await callback.message.edit_text("✖️ Отменено.")
        await callback.answer()
        return
    user_count = int(val)
    data = await state.get_data()
    plan_id = int(data.get("plan_id"))
    await _offer_app_pick(callback, state, data, plan_id, user_count)


async def _offer_app_pick(callback, state, data, plan_id, user_count):
    """Отложенное создание (окт-2026): вместо немедленного add_device показываем
    выбор приложения (device_id='new'), затем подтверждение с тарифом/суммой;
    устройство создаётся ТОЛЬКО на «✅ Добавить» (cb_add_ok). APP_PICKER_ENABLED=
    False → старый путь (создаём сразу)."""
    if not config.APP_PICKER_ENABLED:
        user_id = await _resolve_user_id(callback.from_user.id)
        await state.clear()
        if not user_id:
            await callback.answer("Аккаунт не найден.", show_alert=True)
            return
        await _create_device_and_finish(callback, data, user_id, plan_id, user_count)
        return
    await state.update_data(plan_id=plan_id, user_count=user_count)
    await state.set_state(AddDevice.waiting_confirm)
    # Бот v2: сперва предлагаем СУЩЕСТВУЮЩУЮ подписку (свободное место / докупка),
    # и только по кнопке «Всё равно новую» идём дальше (владелец, дек-2026).
    if await _maybe_suggest_existing(callback, plan_id, user_count):
        return
    await _show_app_picker(callback, data.get("os"))


async def _show_app_picker(callback, os_value) -> None:
    """Экран выбора приложения для ещё НЕ созданной подписки (device_id='new')."""
    text = await msg("device_pick_app")
    kb = _app_picker_kb(os_value, "new")
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


_SUG_NEW_BTN = InlineKeyboardButton(text="➕ Всё равно новую подписку",
                                    callback_data="dev_sug:new")
_SUG_CANCEL_BTN = InlineKeyboardButton(text="❌ Отмена", callback_data="dev_addcancel")


async def _maybe_suggest_existing(callback, plan_id: int, user_count) -> bool:
    """Предложить СУЩЕСТВУЮЩУЮ подписку того же тарифа вместо второй (бот v2,
    `BOT_ADD_SUGGEST_EXISTING`). Два случая:

      • есть свободное место (`hwid_connections.pick_slot_candidate`) → «подключить
        туда» (кнопка ведёт в ШТАТНЫЙ экран подписки `dev:qr:` — платить второй
        раз не нужно);
      • мест нет, тариф месячный с сеткой → докупить место
        (`bypass.next_tier_upsell` → доплата разницы тиров; кнопка ведёт в
        СУЩЕСТВУЮЩИЙ экран смены числа пользователей `dev:users:`), с ценой
        отдельной подписки рядом — решает клиент.

    Выбор всегда за юзером: «➕ Всё равно новую подписку» продолжает обычный
    флоу. Возврат True — экран показан (дальше не идём)."""
    if not getattr(config, "BOT_ADD_SUGGEST_EXISTING", True):
        return False
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id or not await _bot_v2(callback.from_user.id, user_id):
        return False
    want = max(1, int(user_count or 1))
    try:
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            devices = await device_service.list_user_devices(conn, user_id)
            same = [d for d in devices if d.get("plan_id") == plan_id]
            if not same:
                return False
            used_map = await hwid_connections.used_slots_map(
                conn, [d["id"] for d in same])
    except Exception as e:                                       # noqa: BLE001
        log.warning("suggest-existing: не смог собрать подписки: %r", e)
        return False
    subs = [{
        "device_id": d["id"],
        "device_short": (d.get("device_short") or d.get("short_id")
                         or str(d["id"])[:8]),
        "cap": hwid_connections.cap_for_device(d),
        "used": int(used_map.get(str(d["id"]), 0)),
        "paused": bool(d.get("is_paused")),
    } for d in same]
    plan_name = str(same[0].get("plan_name") or "—")
    cand = hwid_connections.pick_slot_candidate(subs, want)
    if cand:
        ctx = dict(cand, plan_name=_html.escape(plan_name),
                   free_phrase=hwid_connections.free_slots_phrase(cand["free"]))
        body = (await msg("add_suggest_slot")).format(**ctx)
        rows = [
            [InlineKeyboardButton(
                text=f"📱 Подключить в {cand['device_short']}",
                callback_data=f"dev_sug:slot:{cand['device_id']}")],
            [_SUG_NEW_BTN], [_SUG_CANCEL_BTN],
        ]
        await _show_suggestion(callback, body, rows)
        return True
    # Мест нет → докупка (только месячный тариф с сеткой цен).
    best = None
    for d, sub in zip(same, subs, strict=False):
        if sub["paused"] or d.get("billing_period") != "month":
            continue
        grid = bypass.effective_tier_prices(
            d.get("price_tiers"), bypass_settings.tier_prices())
        up = bypass.next_tier_upsell(sub["cap"], grid, want)
        if not up:
            continue
        new_price = bypass.bypass_price(want, grid)
        if new_price is None or up["surcharge"] <= 0:
            continue
        row = dict(sub, next_count=up["count"], surcharge=up["surcharge"],
                   new_price=float(new_price))
        if best is None or row["surcharge"] < best["surcharge"]:
            best = row
    if not best:
        return False
    ctx = dict(best, plan_name=_html.escape(plan_name))
    for k in ("surcharge", "new_price"):
        ctx[k] = f"{ctx[k]:.0f}" if float(ctx[k]).is_integer() else f"{ctx[k]:.2f}"
    body = (await msg("add_suggest_tier")).format(**ctx)
    rows = [
        [InlineKeyboardButton(
            text=f"👥 Докупить место в {best['device_short']}",
            callback_data=f"dev_sug:tier:{best['device_id']}")],
        [_SUG_NEW_BTN], [_SUG_CANCEL_BTN],
    ]
    await _show_suggestion(callback, body, rows)
    return True


async def _show_suggestion(callback, body: str, rows) -> None:
    kb = _colorize_kb(InlineKeyboardMarkup(inline_keyboard=rows))
    try:
        await callback.message.edit_text(body, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        await callback.message.answer(body, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@dp.callback_query(AddDevice.waiting_confirm, F.data.startswith("dev_sug:slot:"))
async def cb_add_suggest_slot(callback: types.CallbackQuery, state: FSMContext):
    """«📱 Подключить в существующую» — новую подписку НЕ создаём (денег не
    берём): сбрасываем флоу добавления и открываем ШТАТНЫЙ экран той подписки
    (выбор приложения → ссылка/QR), своего экрана не заводим."""
    await state.clear()
    await cb_dev_qr(callback, callback.data.split(":", 2)[2])


@dp.callback_query(AddDevice.waiting_confirm, F.data.startswith("dev_sug:tier:"))
async def cb_add_suggest_tier(callback: types.CallbackQuery, state: FSMContext):
    """«👥 Докупить место» — вместо второй подписки ведём в СУЩЕСТВУЮЩИЙ экран
    смены числа пользователей (`dev:users:` → доплата разницы тиров)."""
    await state.clear()
    await cb_dev_users(callback, callback.data.split(":", 2)[2])


@dp.callback_query(AddDevice.waiting_confirm, F.data == "dev_sug:new")
async def cb_add_suggest_new(callback: types.CallbackQuery, state: FSMContext):
    """«➕ Всё равно новую подписку» — предложение отклонено, обычный флоу
    (выбор приложения → подтверждение → создание)."""
    data = await state.get_data()
    if not data.get("plan_id"):
        await state.clear()
        await callback.answer("Сессия истекла — начните добавление заново.",
                              show_alert=True)
        return
    await _show_app_picker(callback, data.get("os"))


async def _confirm_deferred_add(callback, state, app_id):
    """Экран подтверждения перед созданием: тариф + сколько спишется (с сервера,
    device_service.add_quote) + выбранное приложение, кнопки «✅ Добавить» /
    «« Другое приложение» / «❌ Отмена». Создание — в cb_add_ok."""
    from datetime import datetime as _dt
    data = await state.get_data()
    if not data.get("os") or not data.get("plan_id"):
        await state.clear()
        await callback.answer("Сессия истекла — начните добавление заново.",
                              show_alert=True)
        return
    await state.update_data(app_id=app_id)
    plan_id = int(data["plan_id"])
    user_count = data.get("user_count")
    viewer_id = await _resolve_user_id(callback.from_user.id)
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        plan = await users_store.selectable_plan(conn, plan_id, viewer_id)
    if not plan:
        await callback.answer("Тариф недоступен.", show_alert=True)
        return
    grid = bypass.effective_tier_prices(
        plan.get("price_tiers"), bypass_settings.tier_prices())
    q = device_service.add_quote(
        plan, user_count, _dt.now(),
        prorate_enabled=config.PRORATE_ENABLED,
        prorate_step=config.PRORATE_ROUND_STEP, grid=grid)
    meta = app_registry.app_meta(app_id) or {}
    app_title = meta.get("title") or app_id
    lines = ["🆕 <b>Добавить новую подписку?</b>", "",
             f"Тариф: <b>{_html.escape(str(q['plan_name']))}</b>"]
    # Ленивая активация: списание отложено до первого подключения (первый /sub) —
    # тогда и считается остаток суток. Иначе — спишется сейчас (старое поведение).
    deferred = bool(config.DEFERRED_ACTIVATION_ENABLED)
    if q["period"] == "month":
        pr = f"{q['charge_now']}₽" if q["charge_now"] is not None else "—"
        extra = f" ({bypass.devices_label(q['user_count'])})" if q.get("user_count") else ""
        lines.append(f"Цена: <b>{pr}</b> за месяц{extra}")
        if deferred:
            lines.append("Подписка активируется при первом подключении "
                         "(добавлении ссылки в приложение) — тогда и спишется.")
        else:
            lines.append(f"Спишется сейчас: <b>{pr}</b>")
    else:
        dc = f"{q['daily_cost']}₽/день" if q["daily_cost"] is not None else "—"
        cn = f"{q['charge_now']}₽" if q["charge_now"] is not None else "0₽"
        lines.append(f"Списание: <b>{dc}</b>")
        if deferred:
            lines.append("Подписка активируется при первом подключении "
                         "(добавлении ссылки в приложение) — тогда спишется за "
                         "остаток текущих суток.")
        else:
            lines.append(f"Спишется сейчас (за остаток суток): <b>{cn}</b>")
    lines.append("")
    lines.append(f"Приложение: <b>{_html.escape(str(app_title))}</b>")
    kb = _colorize_kb(InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Добавить", callback_data="dev_addok")],
        [InlineKeyboardButton(text="« Другое приложение", callback_data="dev_addpickback")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="dev_addcancel")],
    ]))
    body = "\n".join(lines)
    try:
        await callback.message.edit_text(body, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        await callback.message.answer(body, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@dp.callback_query(AddDevice.waiting_confirm, F.data == "dev_addpickback")
async def cb_add_pickback(callback: types.CallbackQuery, state: FSMContext):
    """« Другое приложение — назад к выбору приложения (устройство ещё не создано)."""
    data = await state.get_data()
    os_value = data.get("os")
    if not os_value:
        await state.clear()
        await callback.answer("Сессия истекла.", show_alert=True)
        return
    text = await msg("device_pick_app")
    kb = _app_picker_kb(os_value, "new")
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@dp.callback_query(AddDevice.waiting_confirm, F.data == "dev_addcancel")
async def cb_add_cancel(callback: types.CallbackQuery, state: FSMContext):
    """❌ Отмена — устройство НЕ создаём, ничего не списываем; возврат к списку
    устройств (без отдельного сообщения «Отменено»)."""
    await state.clear()
    user_id = await _resolve_user_id(callback.from_user.id)
    if user_id:
        text, kb = await _render_devices_list(user_id)
        try:
            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        except TelegramBadRequest:
            await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer("Отменено")


@dp.callback_query(AddDevice.waiting_confirm, F.data == "dev_addok")
async def cb_add_ok(callback: types.CallbackQuery, state: FSMContext):
    """✅ Добавить — создаём устройство и показываем экран выбранного приложения."""
    data = await state.get_data()
    if not data.get("os") or not data.get("plan_id"):
        await state.clear()
        await callback.answer("Сессия истекла — начните заново.", show_alert=True)
        return
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await state.clear()
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    if await _user_is_frozen(user_id):  # спор по платежу → действия заблокированы
        await state.clear()
        await callback.answer("🧊 Аккаунт заморожен (спор по платежу).", show_alert=True)
        return
    os_value = data["os"]
    app_id = data.get("app_id")
    plan_id = int(data["plan_id"])
    user_count = data.get("user_count")
    name = data.get("name", "")
    # Чистим state РАНО (до долгого add_device) — гард от двойного тапа: второй
    # callback не пройдёт state-фильтр waiting_confirm.
    await state.clear()
    try:
        await callback.message.edit_text(await msg("device_creating"))
    except TelegramBadRequest:
        pass
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            result = await device_service.add_device(
                conn, user_id, name, os_value, plan_id, user_count=user_count,
            )
    except device_service.InsufficientBalanceError as e:
        site_url = (await _entry_token_url(user_id, reuse=True, anchor="#topup")
                    if await _site_only_topup(user_id) else None)
        kb = _insufficient_balance_kb(e.required, e.balance, site_url)
        await callback.message.answer(f"❌ {e}", reply_markup=kb, parse_mode="HTML")
        await callback.answer()
        return
    except device_service.DeviceError as e:
        await callback.message.answer(f"❌ {e}")
        await callback.answer()
        return
    except Exception as e:
        log.exception("add_device (confirm) failed")
        await callback.message.answer(f"❌ Не удалось создать подписку: {e}")
        await callback.answer()
        return
    device_id = result["device_id"]
    if config.APP_PICKER_ENABLED and app_id:
        text, kb = await _render_app_screen(app_id, device_id, os_value)
    else:
        text = await msg("device_pick_app")
        kb = _app_picker_kb(os_value, device_id)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb,
                                         disable_web_page_preview=True)
    except TelegramBadRequest:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb,
                                      disable_web_page_preview=True)
    await callback.answer()


async def _create_device_and_finish(callback, data, user_id, plan_id, user_count):
    """Общий финал добавления устройства из бота (подневный и месячный):
    add_device + обработка ошибок + экран приложения / QR."""
    if await _user_is_frozen(user_id):  # спор по платежу → действия заблокированы
        await callback.answer("🧊 Аккаунт заморожен (спор по платежу).", show_alert=True)
        return
    await callback.message.edit_text(await msg("device_creating"))
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            result = await device_service.add_device(
                conn, user_id, data["name"], data["os"], plan_id,
                user_count=user_count,
            )
    except device_service.InsufficientBalanceError as e:
        # Не хватило баланса → кнопки «Пополнить N₽» (точная сумма) / «Другая
        # сумма» / «Главное меню» — юзер сразу переходит к оплате. Неплатившему при
        # PAY_SITE_ONLY_ENABLED — одна кнопка на ЛК на сайте (оплата вне Telegram).
        site_url = (await _entry_token_url(user_id, reuse=True, anchor="#topup")
                    if await _site_only_topup(user_id) else None)
        kb = _insufficient_balance_kb(e.required, e.balance, site_url)
        await callback.message.answer(f"❌ {e}", reply_markup=kb, parse_mode="HTML")
        await callback.answer()
        return
    except device_service.DeviceError as e:
        await callback.message.answer(f"❌ {e}")
        await callback.answer()
        return
    except Exception as e:
        log.exception("add_device failed")
        await callback.message.answer(f"❌ Не удалось создать подписку: {e}")
        await callback.answer()
        return

    # APP_PICKER_ENABLED=False → старое поведение (мгновенный QR открытой ссылки).
    if not config.APP_PICKER_ENABLED:
        sub_url = result["sub_url"]
        png = _make_qr_png(sub_url)
        caption = await msg("device_added_caption", sub_url=sub_url)
        caption, inline_kb = extract_inline_buttons(caption)
        await callback.message.answer_photo(
            BufferedInputFile(png, filename="qr_subscription.png"),
            caption=caption,
            parse_mode="HTML",
            reply_markup=inline_kb,
        )
        text, kb = await _render_devices_list(user_id)
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
        await callback.answer()
        return

    # Экран выбора приложения В БОТЕ (edit «device_creating» → picker). Дальше на
    # экране приложения — «Добавить»/«Скачать» в боте + «QR-код» открывает сайт.
    device_id = result["device_id"]
    os_value = data["os"]
    picker_text = await msg("device_pick_app")
    picker_kb = _app_picker_kb(os_value, device_id)
    try:
        await callback.message.edit_text(picker_text, parse_mode="HTML",
                                         reply_markup=picker_kb)
    except TelegramBadRequest:
        await callback.message.answer(picker_text, parse_mode="HTML",
                                      reply_markup=picker_kb)
    await callback.answer()


# ─── Пробный доступ (3-й бонус-режим, BONUS_MODE=sub_trial) ───
@dp.callback_query(F.data == "trial:start")
async def cb_trial_start(callback: types.CallbackQuery, state: FSMContext):
    """Кнопка «Получить пробный доступ» → выбор ОС (минуем ввод имени и тариф)."""
    await state.clear()
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        st = await trial_store.user_trial_state(conn, user_id)
    if not st["visible"]:
        await callback.answer("Пробный доступ сейчас недоступен.", show_alert=True)
        return
    # Выбор ОС отключён → сразу выдаём триал (os='any') и показываем выбор приложения.
    if not config.DEVICE_OS_PICKER_ENABLED:
        await _grant_trial_and_pick(callback, user_id, "any")
        return
    days = int(config.MODE3_TRIAL_SUB_DAYS)
    txt = (f"🎁 <b>Пробный доступ на {days} дн.</b>\n\n"
           f"Выберите вашу систему — дальше сразу ссылка и выбор приложения:")
    try:
        await callback.message.edit_text(txt, parse_mode="HTML",
                                         reply_markup=_trial_os_kb())
    except TelegramBadRequest:
        await callback.message.answer(txt, parse_mode="HTML",
                                      reply_markup=_trial_os_kb())
    await callback.answer()


@dp.callback_query(F.data.startswith("trial:os:"))
async def cb_trial_os(callback: types.CallbackQuery, state: FSMContext):
    """Выбор ОС → выдаём бесплатную пробную подписку → экран выбора приложения."""
    os_value = callback.data.split(":", 2)[2]
    if os_value == "cancel":
        await callback.message.edit_text("✖️ Отменено.")
        await callback.answer()
        return
    user_id = await _resolve_user_id(callback.from_user.id)
    if not user_id:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    await _grant_trial_and_pick(callback, user_id, os_value)


async def _grant_trial_and_pick(callback: types.CallbackQuery, user_id: int,
                                os_value: str) -> None:
    """Выдать бесплатный триал (os_value) → экран выбора приложения (или мгновенный QR при
    APP_PICKER_ENABLED=False). Общий путь: cb_trial_os (с выбором ОС) и cb_trial_start без
    выбора ОС (os='any', DEVICE_OS_PICKER_ENABLED=False → пикер покажет все приложения)."""
    await callback.message.edit_text(await msg("device_creating"))
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            res = await trial_store.grant_trial(conn, user_id, os=os_value)
    except trial_store.TrialError as e:
        await callback.message.answer(f"❌ {e.msg}")
        await callback.answer()
        return
    except device_service.InsufficientBalanceError:
        # Триал бесплатен (free_days) → сюда не попадаем; на всякий случай — мягко.
        await callback.message.answer("❌ Не удалось выдать пробную подписку.")
        await callback.answer()
        return
    except device_service.DeviceError as e:
        await callback.message.answer(f"❌ {e}")
        await callback.answer()
        return
    except Exception as e:
        log.exception("grant_trial failed")
        await callback.message.answer(f"❌ Не удалось выдать пробный доступ: {e}")
        await callback.answer()
        return
    device_id = res["device_id"]
    if not config.APP_PICKER_ENABLED:
        sub_url = await device_service._sub_url(device_id)
        png = _make_qr_png(sub_url)
        caption = await msg("device_added_caption", sub_url=sub_url)
        caption, inline_kb = extract_inline_buttons(caption)
        await callback.message.answer_photo(
            BufferedInputFile(png, filename="qr_subscription.png"),
            caption=caption, parse_mode="HTML", reply_markup=inline_kb)
        await callback.answer()
        return
    picker_text = await msg("device_pick_app")
    picker_kb = _app_picker_kb(os_value, device_id)
    try:
        await callback.message.edit_text(picker_text, parse_mode="HTML",
                                         reply_markup=picker_kb)
    except TelegramBadRequest:
        await callback.message.answer(picker_text, parse_mode="HTML",
                                      reply_markup=picker_kb)
    await callback.answer()


# ─── Партнёрская вкладка (сейф + вывод USDT + перевод в ЛК) ───
async def _resolve_partner(tg_id: int):
    """(user_id, is_partner) по tg_id; (None, False) если аккаунта нет."""
    uid = await _resolve_user_id(tg_id)
    if not uid:
        return None, False
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        ip = await conn.fetchval(
            "SELECT COALESCE(is_partner, FALSE) FROM users WHERE user_id = $1", uid)
    return uid, bool(ip)


async def _partner_screen(user_id: int):
    """Текст + inline-клавиатура партнёрской вкладки (сводка + маскир. история)."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        s = await partner_store.partner_summary(conn, user_id)
        hist = await partner_store.partner_history(conn, user_id, limit=10)
    avail = f"{s['available_usdt']:.6f}".rstrip("0").rstrip(".") or "0"
    lines = [
        "🤝 <b>Партнёрская программа</b>\n",
        f"👥 Рефералов: <b>{s['referrals']}</b>",
        f"⏳ Заморожено: <b>{s['pending_rub']:.2f}₽</b> → USDT через {s['convert_delay_days']} дн.",
        f"💰 Доступно к выводу: <b>{avail} USDT</b>",
    ]
    if hist:
        lines.append("\n<b>История:</b>")
        for h in hist:
            tag = {"converted": "USDT", "voided": "отменено"}.get(h["state"], "заморожено")
            lines.append(f"• {h['who']} · {h['date']} — {h['amount_rub']:.2f}₽ <i>{tag}</i>")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎟 Мои промокоды", callback_data="partner:codes")],
        [InlineKeyboardButton(text="💸 Вывести USDT", callback_data="partner:withdraw")],
        [InlineKeyboardButton(text="🔄 В баланс ЛК", callback_data="partner:transfer")],
        [_HOME_BTN],
    ])
    return "\n".join(lines), kb


@dp.message(Command("partner"))
async def cmd_partner(message: types.Message, state: FSMContext):
    """Партнёрская вкладка в боте. Доступна только is_partner."""
    await state.clear()
    uid, is_p = await _resolve_partner(message.from_user.id)
    if not uid:
        await message.answer("Аккаунт не найден. Нажми /start.")
        return
    if not is_p:
        await message.answer(
            "🤝 Партнёрская программа — для блогеров-партнёров. "
            "Хочешь участвовать — напиши в поддержку.")
        return
    text, kb = await _partner_screen(uid)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data == "partner:home")
async def cb_partner_home(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    uid, is_p = await _resolve_partner(callback.from_user.id)
    if not uid or not is_p:
        await callback.answer("Недоступно.", show_alert=True)
        return
    text, kb = await _partner_screen(uid)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


async def _partner_codes_screen(user_id: int):
    """Экран «Мои промокоды»: список кодов + создать/удалить."""
    from stores import promo_store
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        codes = await promo_store.list_partner_codes(conn, user_id)
    max_codes = int(config.PARTNER_MAX_CODES)
    days = int(config.PARTNER_PROMO_SUB_DAYS)
    lines = [f"🎟 <b>Мои промокоды</b> ({len(codes)}/{max_codes})\n",
             f"Активация кода даёт другу <b>{days} дн.</b> подписки и делает его твоим "
             f"рефералом (10% с его пополнений).\n"]
    rows = []
    if codes:
        for c in codes:
            lines.append(f"• <code>{c['code']}</code> — {c['uses']} актив.")
            rows.append([InlineKeyboardButton(text=f"🗑 {c['code']}",
                                              callback_data=f"partner:delcode:{c['code']}")])
    else:
        lines.append("Кодов пока нет.")
    if len(codes) < max_codes:
        rows.append([InlineKeyboardButton(text="➕ Создать код",
                                          callback_data="partner:newcode")])
    rows.append([InlineKeyboardButton(text="« Назад", callback_data="partner:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data == "partner:codes")
async def cb_partner_codes(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    uid, is_p = await _resolve_partner(callback.from_user.id)
    if not uid or not is_p:
        await callback.answer("Недоступно.", show_alert=True)
        return
    text, kb = await _partner_codes_screen(uid)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data == "partner:newcode")
async def cb_partner_newcode(callback: types.CallbackQuery, state: FSMContext):
    uid, is_p = await _resolve_partner(callback.from_user.id)
    if not uid or not is_p:
        await callback.answer("Недоступно.", show_alert=True)
        return
    await state.set_state(PartnerFSM.new_code)
    await callback.message.edit_text(
        "🎟 Придумай свой промокод: латиница A-Z и цифры, 3–20 символов "
        "(напр. <code>IVAN10</code>).\n\nОтмена: /cancel", parse_mode="HTML")
    await callback.answer()


@dp.message(PartnerFSM.new_code)
async def partner_new_code(message: types.Message, state: FSMContext):
    code = (message.text or "").strip()
    if code.lower() in ("/cancel", "отмена"):
        await state.clear()
        await message.answer("Отменено.")
        return
    await state.clear()
    uid = await _resolve_user_id(message.from_user.id)
    from stores import promo_store
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            new = await promo_store.partner_create_own_code(
                conn, uid, code, int(config.PARTNER_MAX_CODES))
    except ValueError as e:
        await message.answer(f"❌ {e}")
        return
    except Exception as e:
        log.exception("partner create code (bot) failed")
        await message.answer(f"❌ Ошибка: {e}")
        return
    await message.answer(f"✅ Код <code>{new}</code> создан.", parse_mode="HTML")
    text, kb = await _partner_codes_screen(uid)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data.startswith("partner:delcode:"))
async def cb_partner_delcode(callback: types.CallbackQuery, state: FSMContext):
    code = callback.data.split(":", 2)[2]
    uid, is_p = await _resolve_partner(callback.from_user.id)
    if not uid or not is_p:
        await callback.answer("Недоступно.", show_alert=True)
        return
    from stores import promo_store
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        await promo_store.partner_delete_own_code(conn, uid, code)
    await callback.answer("Удалён.")
    text, kb = await _partner_codes_screen(uid)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data == "partner:withdraw")
async def cb_partner_withdraw(callback: types.CallbackQuery, state: FSMContext):
    uid, is_p = await _resolve_partner(callback.from_user.id)
    if not uid or not is_p:
        await callback.answer("Недоступно.", show_alert=True)
        return
    comms = partner_store._commissions()
    rows = [[InlineKeyboardButton(
        text=f"{n} · комиссия {partner_store.network_commission(n, comms)} USDT",
        callback_data=f"partner:wnet:{n}")] for n in partner_store.WITHDRAW_NETWORKS]
    rows.append([InlineKeyboardButton(text="« Назад", callback_data="partner:home")])
    await callback.message.edit_text(
        "💸 <b>Вывод USDT</b>\n\nВыбери сеть (комиссия спишется из твоей суммы):",
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@dp.callback_query(F.data.startswith("partner:wnet:"))
async def cb_partner_wnet(callback: types.CallbackQuery, state: FSMContext):
    net = callback.data.split(":", 2)[2]
    uid, is_p = await _resolve_partner(callback.from_user.id)
    if not uid or not is_p:
        await callback.answer("Недоступно.", show_alert=True)
        return
    await state.update_data(net=net)
    await state.set_state(PartnerFSM.w_amount)
    c = partner_store.network_commission(net, partner_store._commissions())
    await callback.message.edit_text(
        f"💸 Сеть <b>{net}</b> (комиссия {c} USDT).\n\n"
        f"Введи сумму к списанию с сейфа (USDT). К получению = сумма − комиссия.\n\n"
        f"Отмена: /cancel", parse_mode="HTML")
    await callback.answer()


@dp.message(PartnerFSM.w_amount)
async def partner_w_amount(message: types.Message, state: FSMContext):
    txt = (message.text or "").strip().replace(",", ".")
    if txt.lower() in ("/cancel", "отмена"):
        await state.clear()
        await message.answer("Отменено.")
        return
    try:
        amt = float(txt)
    except ValueError:
        await message.answer("Введи число, напр. 5 или 5.5")
        return
    await state.update_data(amount=amt)
    await state.set_state(PartnerFSM.w_address)
    await message.answer("Введи адрес кошелька:")


@dp.message(PartnerFSM.w_address)
async def partner_w_address(message: types.Message, state: FSMContext):
    addr = (message.text or "").strip()
    if addr.lower() in ("/cancel", "отмена"):
        await state.clear()
        await message.answer("Отменено.")
        return
    await state.update_data(address=addr)
    data = await state.get_data()
    if partner_store.network_needs_memo(data.get("net", "")):
        await state.set_state(PartnerFSM.w_memo)
        await message.answer("Введи memo/тег. Если выводишь на ЛИЧНЫЙ кошелёк без memo — "
                             "отправь «-» (на биржу memo обычно обязателен, иначе средства "
                             "потеряются).")
    else:
        await _partner_do_withdraw(message, state, memo="")


@dp.message(PartnerFSM.w_memo)
async def partner_w_memo(message: types.Message, state: FSMContext):
    memo = (message.text or "").strip()
    if memo.lower() in ("/cancel", "отмена"):
        await state.clear()
        await message.answer("Отменено.")
        return
    await _partner_do_withdraw(message, state, memo="" if memo == "-" else memo)


async def _partner_do_withdraw(message: types.Message, state: FSMContext, memo: str):
    data = await state.get_data()
    await state.clear()
    uid = await _resolve_user_id(message.from_user.id)
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            res = await partner_store.create_withdrawal(
                conn, uid, data["amount"], data["net"], data["address"], memo)
    except partner_store.PartnerError as e:
        await message.answer(f"❌ {e.msg}")
        return
    except Exception as e:
        log.exception("partner withdraw (bot) failed")
        await message.answer(f"❌ Ошибка: {e}")
        return
    await message.answer(
        f"✅ Заявка создана.\nК получению: <b>{res['net']} USDT</b> ({res['network']}).\n"
        f"Выплата вручную — до {res['eta_days']} суток.", parse_mode="HTML")


@dp.callback_query(F.data == "partner:transfer")
async def cb_partner_transfer(callback: types.CallbackQuery, state: FSMContext):
    uid, is_p = await _resolve_partner(callback.from_user.id)
    if not uid or not is_p:
        await callback.answer("Недоступно.", show_alert=True)
        return
    await state.set_state(PartnerFSM.t_amount)
    await callback.message.edit_text(
        "🔄 <b>Перевод в баланс ЛК</b> (без комиссии, по курсу).\n\n"
        "Введи сумму (USDT):\n\nОтмена: /cancel", parse_mode="HTML")
    await callback.answer()


@dp.message(PartnerFSM.t_amount)
async def partner_t_amount(message: types.Message, state: FSMContext):
    txt = (message.text or "").strip().replace(",", ".")
    if txt.lower() in ("/cancel", "отмена"):
        await state.clear()
        await message.answer("Отменено.")
        return
    try:
        amt = float(txt)
    except ValueError:
        await message.answer("Введи число, напр. 5")
        return
    await state.clear()
    uid = await _resolve_user_id(message.from_user.id)
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            res = await partner_store.transfer_to_balance(conn, uid, amt)
    except partner_store.PartnerError as e:
        await message.answer(f"❌ {e.msg}")
        return
    except Exception as e:
        log.exception("partner transfer (bot) failed")
        await message.answer(f"❌ Ошибка: {e}")
        return
    await message.answer(
        f"✅ Зачислено <b>{res['rub']:.2f}₽</b> на баланс "
        f"({res['usdt']} USDT × {res['rate']:.2f}).", parse_mode="HTML")


# ─── Прочие пункты меню ───
# Sprint 14: используют _answer_msg чтобы [[Текст|cmd:NAME]] в тексте
# превращались в inline-кнопки. Без _answer_msg juzer увидит «[[...]]»
# raw text — что юзер и наблюдал на скринах.
async def act_rules(message: types.Message, bot: Bot):
    await _answer_msg(message, "rules")


async def act_help(message: types.Message, bot: Bot):
    # Sprint 14: меню «помощь» теперь inline под сообщением (не reply-keyboard).
    # Если в тексте есть [[...]] — они приоритет; иначе строим inline из bot_buttons.
    text = await msg("help_intro")
    text, inline_kb = extract_inline_buttons(text)
    if inline_kb is None:
        inline_kb = await inline_menu_kb("help")
    await message.answer(text, parse_mode="HTML",
                         disable_web_page_preview=True, reply_markup=inline_kb)


async def act_main_menu(message: types.Message, bot: Bot, page: int = 0):
    # Переходный период sub_trial: старому юзеру, ещё не получившему бонус за подписку на
    # канал, авто-начисляем при заходе, если подписан (fire-and-forget — не блокируем меню).
    asyncio.create_task(_maybe_grant_legacy_channel_bonus(bot, message.from_user.id))
    # Sprint 14: показываем баланс + статистику. Формат «время осталось» —
    # тот же что в ЛК (utils.format_subscription_left): до 45 дней в днях,
    # дальше «≈ 1,5 месяца», «≈ 2 года» и т.д.
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        user_id = await ensure_user(conn, message.from_user.id,
                                    message.from_user.username or message.from_user.first_name)
        row = await conn.fetchrow(
            """SELECT (balance_main + balance_bonus)::float8 AS total,
                      COALESCE(bonus_given, FALSE) AS bonus_given
               FROM users WHERE user_id = $1""", user_id,
        )
        balance_total = float(row["total"]) if row else 0.0
        bonus_given = bool(row["bonus_given"]) if row else False
        sub_stopped = bool(await conn.fetchval(
            "SELECT COALESCE(subscription_stopped, FALSE) "
            "FROM users WHERE user_id = $1", user_id,
        ))
        # Дневная стоимость + остаток подписки (прогноз отключения ПОСЛЕДНЕЙ платной
        # подписки) + счётчики — одним запросом (users_store.subscription_overview).
        # funds = partial-billing пауза (is_paused И автопродление — нехватка средств,
        # тревога); ручная пауза (auto_renew=FALSE) в жёлтый НЕ переводит.
        ov = await users_store.subscription_overview(conn, user_id, balance_total)
    device_count = ov["device_count"]
    funds_paused = ov["funds_paused"]
    active_count = ov["active_count"]
    daily_cost = ov["eff_daily_cost"]
    days_left = ov["days_left"]
    _has_active = active_count > 0
    # daily_cost==0 но есть активное устройство → days_left=∞ → «без ограничений»
    # (не «—»). «—» только когда подписки нет вовсе.
    time_left = (utils.format_subscription_left(days_left, approx=ov["days_approx"])
                 if (daily_cost > 0 or _has_active) else "—")
    daily_cost_str = f"{daily_cost:.2f}" if daily_cost > 0 else "0"
    # Общий индикатор (device_service.menu_status_dot): 🟢 всё активно /
    # 🟡 часть на паузе от нехватки / 🔴 глобальный стоп или всё стоит.
    # Синтезируем список статусов из счётчиков — чистая функция = боевой путь.
    _statuses = (["paused_funds"] * funds_paused
                 + ["active"] * active_count)
    status_dot = device_service.menu_status_dot(sub_stopped, _statuses)

    text = await msg(
        "main_menu",
        tg_id=message.from_user.id,
        balance_total=f"{balance_total:.2f}",
        device_count=device_count,
        daily_cost=daily_cost_str,
        time_left=time_left,
    )
    # Индикатор статуса перед заголовком (детерминированно, независимо от того,
    # правил ли админ шаблon main_menu в админке).
    text = f"{status_dot} {text}"
    # Если юзер уже получил bonus — прячем bonus_subscribe-кнопку из inline.
    skip = {"bonus_subscribe"} if bonus_given else None
    text, inline_kb = extract_inline_buttons(text, skip_actions=skip)
    # ID пользователя строкой под заголовком, замазан спойлером (виден по тапу).
    text = _ensure_id_line(text, message.from_user.id)
    # Главное меню инлайновое: правится «как страница» (edit-in-place через
    # _EditProxy) и, в отличие от reply-клавиатуры, видно в web/desktop Telegram.
    # Reply-клавиатуру не убираем — её выставляют прошлые сообщения (welcome,
    # «меню 👇», фолбэки _answer_msg), на мобильных она остаётся снизу. Если
    # [[…]] в тексте нет — берём стандартное main-меню как inline. Пустое меню
    # → деградация на reply-клаву.
    if inline_kb is None:
        inline_kb = await inline_menu_kb("main", message.from_user.id)
    # Собираем ПОЛНЫЙ список кнопок ДО пагинации: [Получить бонус?] + базовое
    # меню. Раньше промо/бонус вставлялись ПОСЛЕ пагинации → повторялись на
    # КАЖДОЙ странице (баг). Теперь они — обычные строки списка и попадают в
    # пагинацию (видны только на 1-й странице). Промокод больше кодом не
    # вшиваем — админ добавляет [[…|cmd:promo]] в текст при желании.
    rows = list(inline_kb.inline_keyboard) if inline_kb else []
    # Бот v2: «📖 Инструкция» дописывается синтетически (в bot_buttons её нет —
    # иначе сеялка sihamigrate показала бы кнопку ВСЕМ юзерам). Здесь, а не в
    # inline_menu_kb: ряды могли прийти из разметки текста главного меню.
    if config.BOT_INSTRUCTION_BUTTON and await _bot_v2(message.from_user.id):
        rows = _instruction_kb_rows(rows)
    # sub_trial: «Получить бонус» ПЕРВОЙ строкой (новым, ещё не получавшим, при
    # настроенном welcome-тарифе). Исчезает после активации (trial_granted).
    trial_row = await _trial_button_row(message.from_user.id)
    if trial_row:
        rows.insert(0, trial_row)
    inline_kb = _paginate_menu_kb(InlineKeyboardMarkup(inline_keyboard=rows), page)
    await message.answer(text, parse_mode="HTML", reply_markup=inline_kb)


async def act_cabinet_broken(message: types.Message, bot: Bot):
    await message.answer(await msg("cabinet_broken"),
                         reply_markup=inline_cabinet_kb(config.FALLBACK_CABINET_URL))


async def act_vpn_broken(message: types.Message, bot: Bot):
    await _answer_msg(message, "vpn_broken")


def _instruction_kb_rows(rows: list[list[InlineKeyboardButton]]
                        ) -> list[list[InlineKeyboardButton]]:
    """Дописать «📖 Инструкция» в ряды ИНЛАЙН-меню (бот v2).

    Работает на УЖЕ СОБРАННЫХ рядах главного меню, откуда бы они ни пришли:
    из `bot_buttons` (`inline_menu_kb`) ИЛИ из разметки `[[…|cmd:…]]` в тексте
    `main_menu` (её правят в админке — и тогда меню из БД вообще не читается,
    поэтому вставлять кнопку раньше бессмысленно, дек-2026). Правило позиции
    одно — чистая `bot_content.with_instruction_rows`; кнопка уже есть в рядах
    → ничего не меняется.
    """
    def _action(b: InlineKeyboardButton) -> str:
        cd = b.callback_data or ""
        return cd[len("cmd:"):] if cd.startswith("cmd:") else ""

    proxy = [[{"action": _action(b), "text": b.text, "_btn": b} for b in row]
             for row in rows]
    out = bc.with_instruction_rows(proxy)
    return [[d.get("_btn") or InlineKeyboardButton(
                 text=d["text"], callback_data=f"cmd:{d['action']}")
             for d in row] for row in out]


def _howto_devices() -> list[dict]:
    """Кнопки первого экрана мастера: свой список из `howto.json` (владелец сам
    решает, одна у него кнопка «iOS / Mac» или две), иначе — ОС из `apps.json`."""
    return bc.howto_devices(bc.load_howto(), app_registry.os_keys())


def _howto_os_rows() -> list[list[InlineKeyboardButton]]:
    """Кнопки выбора устройства (шаг 0 мастера инструкции).

    Набор — `_howto_devices()` (список правится в Админка → Бот →
    «Инструкция»; пусто → платформы из `apps.json`). В callback едет ИНДЕКС
    (ключ кнопки может содержать пробелы/двоеточия).
    """
    btns = [InlineKeyboardButton(text=d["title"], callback_data=f"hw:a:{i}")
            for i, d in enumerate(_howto_devices())]
    rows: list[list[InlineKeyboardButton]] = []
    i = 0
    for n in payments.method_button_rows(len(btns)):
        rows.append(btns[i:i + n])
        i += n
    return rows


def _howto_os_by_idx(idx: str | int) -> dict:
    """Индекс из callback → кнопка устройства `{key, title, os}`.

    fail-soft: мусор в callback / правка списка между экранами → первая кнопка
    (экран мастера важнее точного попадания)."""
    devs = _howto_devices()
    if not devs:
        return {"key": "iOS", "title": "iOS", "os": "iOS"}
    try:
        return devs[int(idx)]
    except (TypeError, ValueError, IndexError):
        return devs[0]


def _howto_app_rows(os_idx: int, os_key: str) -> list[list[InlineKeyboardButton]]:
    """Кнопки приложений под выбранную ОС (порядок — из `apps.json`)."""
    btns = [InlineKeyboardButton(text=a["title"],
                                 callback_data=f"hw:s:1:{os_idx}:{a['app_id']}")
            for a in app_registry.os_layout(os_key)]
    rows: list[list[InlineKeyboardButton]] = []
    i = 0
    for n in payments.method_button_rows(len(btns)):
        rows.append(btns[i:i + n])
        i += n
    return rows


def _howto_nav_row(back: str, nxt: str | None) -> list[InlineKeyboardButton]:
    """Ряд «⬅️ Назад | Далее ➡️» (как у шагов мастера)."""
    row = [InlineKeyboardButton(text="⬅️ Назад", callback_data=back)]
    if nxt:
        row.append(InlineKeyboardButton(text="Далее ➡️", callback_data=nxt))
    return row


async def _howto_sub_rows(tg_id: int, app_id: str,
                          os_value: str | None = None,
                          with_add: bool = True
                          ) -> list[list[InlineKeyboardButton]]:
    """Кнопки подписок для шага 2: «📋 <занято>/<всего> <тариф>» + «➕ Добавить».

    Копируется ЗАШИФРОВАННАЯ под приложение ссылка — РОВНО та же, что на штатном
    экране подписки (`app_links.build_app_link_cached` по (device_id, app_id),
    общий кэш с ЛК): сырой URL /sub клиенту не показываем. Жмёшь — Telegram сам
    кладёт её в буфер (`copy_text`), бот ничего не шлёт и экран не
    перерисовывается. Вторая кнопка ряда — https-бридж `/app/<app>/<device>`
    (302 → deep-link, импорт в приложение одним нажатием); у приложения без
    deep-link (HAPP, когда crypt5-API недоступен) ряд остаётся из одной
    кнопки-копирования — это и есть «модалка» из двух действий без лишнего
    экрана (своих модалок у Telegram нет). `with_add=False` (блок `subs_copy`
    карточки мастера) оставляет ОДНУ кнопку «📋 … — Скопировать» — владелец
    может убрать «Добавить» с конкретного шага, не трогая остальные.

    Домен/путь ссылки — ЕДИНЫЙ `device_service._sub_url` (edge-домен тарифа /
    role_sub-фронт: round-robin + sticky), поэтому совпадает с картой подписки.
    """
    user_id = await _resolve_user_id(tg_id)
    if not user_id:
        return []
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        devices = await device_service.list_user_devices(conn, user_id)
        devices = devices[:_HOWTO_SUBS_MAX]
        used = await hwid_connections.used_slots_map(
            conn, [d["id"] for d in devices])
        subs = [(d, await device_service._sub_url(d["id"], conn))
                for d in devices]
    # Шифрование (и внешний crypto-API у HAPP) — ВНЕ соединения с БД: не держим
    # коннект пула на время сетевых вызовов.
    rows: list[list[InlineKeyboardButton]] = []
    for d, sub_url in subs:
        link = await app_links.build_app_link_cached(
            d["id"], app_id, sub_url, os_value)
        cap = hwid_connections.cap_for_device(d)
        has_add = with_add and bool(getattr(link, "deeplink", None))
        label = bc.sub_copy_label(used.get(d["id"], 0), cap,
                                  d.get("plan_name") or "",
                                  d.get("device_short") or "",
                                  with_add=has_add)
        row = [InlineKeyboardButton(
            text=label, copy_text=CopyTextButton(text=link.qr_payload))]
        if has_add:
            row.append(InlineKeyboardButton(
                text=bc.SUB_ADD_LABEL,
                url=f"{config.CABINET_BASE_URL}/app/{app_id}/{d['id']}"))
        rows.append(row)
    return rows


async def _howto_screen(callback: types.CallbackQuery, screen: str, text: str,
                        rows: list[list[InlineKeyboardButton]],
                        media: str = "") -> None:
    """Отдать экран мастера: та же механика, что у экранов меню — одно
    сообщение «медиа + подпись + кнопки». Картинка берётся с САМОЙ карточки
    (`media` из howto.json — у iPhone и Android она разная), а если на карточке
    её нет — из карты `BOT_SCREEN_MEDIA` по имени экрана."""
    target = _EditProxy(callback.message, callback.from_user, screen=screen,
                        media=media)
    await target.answer(text, parse_mode="HTML", disable_web_page_preview=True,
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def act_instruction(message: types.Message, bot: Bot):
    """«📖 Инструкция» — ШАГ 0 мастера: выбор устройства.

    Дальше: приложение → шаг 1 (установка) → шаг 2 (добавить подписку) →
    шаг 3 (подключение). Тексты правятся в Админка → Сообщения бота
    (`instruction`, `instruction_app`, `instruction_step1..3`), картинки — в
    `BOT_SCREEN_MEDIA` (имена экранов = имена ключей), кнопки приложений и
    магазинов — из `apps.json`.

    ⚠️ Раздельное версионирование: мастер — только для бота v2. Вне гейта
    действия `instruction` как будто и нет (кнопки у обычных юзеров тоже нет),
    поэтому показываем главное меню — поведение прежнее.
    """
    if not await _bot_v2(message.from_user.id):
        await act_main_menu(message, bot)
        return
    text = await msg("instruction")
    text, inline_kb = extract_inline_buttons(text)
    rows = list(inline_kb.inline_keyboard) if inline_kb else []
    rows.extend(_howto_os_rows())
    rows.append([_HOME_BTN])
    await message.answer(text, parse_mode="HTML", disable_web_page_preview=True,
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data.startswith("hw:"))
async def cb_howto(callback: types.CallbackQuery):
    """Навигация мастера инструкции: `hw:os` | `hw:a:<osIdx>` |
    `hw:s:<шаг>:<osIdx>:<app_id>`."""
    if not await _bot_v2(callback.from_user.id):
        await callback.answer()
        return
    parts = callback.data.split(":")
    kind = parts[1] if len(parts) > 1 else "os"
    if kind == "os":
        rows = _howto_os_rows()
        rows.append([_HOME_BTN])
        await _howto_screen(callback, "instruction", await msg("instruction"), rows)
        await callback.answer()
        return
    if kind == "a":
        os_idx = parts[2] if len(parts) > 2 else "0"
        dev = _howto_os_by_idx(os_idx)
        rows = _howto_app_rows(int(os_idx) if str(os_idx).isdigit() else 0, dev["os"])
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="hw:os")])
        rows.append([_HOME_BTN])
        await _howto_screen(callback, "instruction_app",
                            await msg("instruction_app"), rows)
        await callback.answer()
        return
    if kind != "s" or len(parts) < 5:
        await callback.answer()
        return
    os_idx = parts[3] if str(parts[3]).isdigit() else "0"
    dev = _howto_os_by_idx(os_idx)
    os_key = dev["os"]
    app_id = parts[4]
    meta = app_registry.app_meta(app_id)
    if not meta:
        await callback.answer("Приложение не найдено.", show_alert=True)
        return
    app_title = _html.escape(str(meta.get("title", app_id)))
    base = f"{os_idx}:{app_id}"
    # Карточки шага — из редактируемого набора под ЭТУ пару (ОС, приложение):
    # у INCY на iPhone свои шаги (App Store + смена региона), у Android свои.
    steps = bc.howto_steps(bc.load_howto(), os_key, app_id, dev["key"])
    try:
        i = max(1, min(len(steps), int(parts[2])))
    except (TypeError, ValueError):
        i = 1
    card = steps[i - 1]
    rows: list[list[InlineKeyboardButton]] = []
    no_subs = False
    for block in card["blocks"]:
        if block == "stores":
            # Набор ссылок задаёт САМА кнопка устройства (`stores` в howto.json:
            # у «🍎 iOS» только App Store, у «💻 macOS» — App Store и dmg); не
            # задан → платформенная группа, как раньше (Android → Google Play +
            # APK), остальные платформы тут лишние.
            picked = bc.howto_store_options(
                app_registry.store_options(app_id), dev.get("stores"))
            if picked is None:
                picked = (app_registry.store_group_for_os(app_id, os_key)
                          or {}).get("options", [])
            for o in picked:
                if _safe_btn_url(o.get("url", "")):
                    rows.append([InlineKeyboardButton(
                        text=f"⬇️ Скачать {meta.get('title', app_id)} ({o['label']})",
                        url=o["url"])])
        elif block in ("subs", "subs_copy"):
            subs = await _howto_sub_rows(callback.from_user.id, app_id, os_key,
                                         with_add=(block == "subs"))
            rows.extend(subs)
            if not subs:
                no_subs = True
                rows.append([InlineKeyboardButton(text="➕ Добавить подписку",
                                                  callback_data="dev:add")])
        elif block == "support" and _safe_btn_url(config.SUPPORT_URL):
            rows.append([InlineKeyboardButton(text="❓ Если остались вопросы",
                                              url=config.SUPPORT_URL)])
    for b in card["buttons"]:
        rows.append([InlineKeyboardButton(text=b["text"], url=b["url"])])
    prev_cb = f"hw:s:{i - 1}:{base}" if i > 1 else f"hw:a:{os_idx}"
    next_cb = f"hw:s:{i + 1}:{base}" if i < len(steps) else None
    rows.append(_howto_nav_row(prev_cb, next_cb))
    screen = bc.howto_screen_name(card)
    # Карточка с подписками, а подписок нет → свой текст с кнопкой «добавить»
    # (прежнее поведение шага 2), иначе текст карточки: ключ из «Сообщений
    # бота» либо набранный прямо в форме.
    if no_subs:
        text = await msg("instruction_no_sub", app=app_title)
    elif card["text_key"]:
        text = await msg(card["text_key"], app=app_title)
    else:
        text = (card["text"] or "").replace("{app}", app_title)
    rows.append([_HOME_BTN])
    await _howto_screen(callback, screen, text, rows, media=card["media"])
    await callback.answer()


async def act_about(message: types.Message, bot: Bot):
    await _answer_msg(message, "about")


async def act_not_found(message: types.Message, bot: Bot):
    await _answer_msg(message, "not_found")


async def act_support(message: types.Message, bot: Bot):
    await _answer_msg(message, "support")


async def act_privacy_policy(message: types.Message, bot: Bot):
    # send_long разбивает длинный текст на куски; reply_markup идёт только в
    # последний (так Telegram интерпретирует). Inline-кнопки из текста
    # экстрактим, потом передаём в reply_markup финального chunk'а.
    text = await msg("privacy_policy")
    text, inline_kb = extract_inline_buttons(text)
    if inline_kb is None:
        inline_kb = await menu_kb("main", message.from_user.id)
    await send_long(message, text, parse_mode="HTML",
                    disable_web_page_preview=True, reply_markup=inline_kb)


async def act_terms_of_service(message: types.Message, bot: Bot):
    text = await msg("terms_of_service")
    text, inline_kb = extract_inline_buttons(text)
    if inline_kb is None:
        inline_kb = await menu_kb("main", message.from_user.id)
    await send_long(message, text, parse_mode="HTML",
                    disable_web_page_preview=True, reply_markup=inline_kb)


async def act_support_contacts(message: types.Message, bot: Bot):
    await _answer_msg(message, "support_contacts")


async def act_plans(message: types.Message, bot: Bot):
    pool = await db.get_pool()
    user_id = await _resolve_user_id(message.from_user.id)
    if user_id is None:
        # Не зарегистрирован — показываем публичные активные тарифы (приватные
        # видны только юзерам с grant, поэтому здесь их не показываем).
        async with pool.acquire() as conn:
            plans = await users_store.get_plans(conn, active_only=True)
        plans = [p for p in plans if not p.get("is_private")]
    else:
        async with pool.acquire() as conn:
            plans = await users_store.get_plans_for_user(
                conn, user_id, active_only=True,
            )
    if not plans:
        text = "🏷 <b>Тарифы</b>\n\nПока нет доступных тарифов. Загляните позже."
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🏠 Главное меню", callback_data="cmd:main_menu"),
        ]])
    else:
        text = ("🏷 <b>Доступные тарифы</b>\n\nНажми на тариф — покажу описание. "
                "Тариф выбирается при добавлении подписки; "
                "сменить можно только на старший.")
        rows = []
        for p in plans:
            # Кнопка тарифа = название + цена; короткое описание → всплывашка,
            # длинное (режется TG-alert'ом) → сайт /pricing?plan=<id>.
            _desc = (p.get("description") or "").strip()
            head_len = len(p["name"]) + 24  # ~ длина шапки «Имя · цена\n\n»
            if _desc and (len(_desc) + head_len) > 190:
                rows.append([InlineKeyboardButton(
                    text=_plan_button_label(p),
                    url=f"{config.CABINET_BASE_URL}/pricing?plan={p['id']}",
                )])
            else:
                rows.append([InlineKeyboardButton(
                    text=_plan_button_label(p),
                    callback_data=f"plandesc:{p['id']}",
                )])
        rows.append([InlineKeyboardButton(
            text="🏠 Главное меню", callback_data="cmd:main_menu")])
        kb = InlineKeyboardMarkup(inline_keyboard=rows)
    await message.answer(text, parse_mode="HTML", disable_web_page_preview=True,
                         reply_markup=kb)


@dp.callback_query(F.data.startswith("plandesc:"))
async def cb_plandesc_popup(callback: types.CallbackQuery):
    """Описание тарифа из списка «Доступные тарифы» — всплывающим окном
    (вне FSM, в отличие от cb_plan_desc в мастере добавления устройства)."""
    try:
        plan_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer()
        return
    viewer_id = await _resolve_user_id(callback.from_user.id)
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        plan = await users_store.selectable_plan(conn, plan_id, viewer_id)
    if not plan:
        await callback.answer("Тариф не найден.", show_alert=True)
        return
    desc = (plan.get("description") or "").strip() or "Описание не задано."
    head = f"{plan['name']} · {_plan_price_str(plan)}\n\n"
    body = head + desc
    if len(body) > 195:  # show_alert popup ~200 симв.
        body = body[:194].rstrip() + "…"
    await callback.answer(body, show_alert=True)


def build_referral_url(user_short: str | None, user_id: int) -> str:
    """Собирает реферальную ссылку из user_short — единый контракт с веб-ЛК.

    Точное соответствие api/web.py: `REFERRAL_URL_TEMPLATE.format(
    user_short=user.get("user_short") or str(user_id))`. Если у юзера
    нет user_short (легаси-запись до REG-032) — fallback на строковый
    user_id, тот же fallback что и в кабинете. Не деривим scramble на
    ходу: это может дать другой short, чем сохранён в БД, и ссылка не
    совпадёт с кабинетной.
    """
    short = (user_short or "").strip() or str(user_id)
    return config.REFERRAL_URL_TEMPLATE.format(user_short=short)


async def act_invite_friend(message: types.Message, bot: Bot):
    """Единая точка входа рефералки для бота (reply-кнопка, /invite,
    inline cmd:invite_friend). Ссылку строим через build_referral_url —
    тот же формат что показывает веб-ЛК. Тексты — из bot_messages
    (ключи invite_friend_intro и invite_friend_share), редактируются
    через админку под текущий режим PROMO_MODE."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        user_id = await ensure_user(
            conn, message.from_user.id,
            message.from_user.username or message.from_user.first_name,
        )
        row = await conn.fetchrow(
            "SELECT user_short FROM users WHERE user_id = $1", user_id,
        )
    user_short = row["user_short"] if row else None
    ref_url = build_referral_url(user_short, user_id)
    # {ref_reward} — готовые строки вознаграждения под текущий BONUS_MODE
    # (bc.referral_reward_line, чистая → тест = боевой путь): текст рефералки
    # не надо переписывать при смене режима. Остальные плейсхолдеры оставлены
    # для ручной сборки текста админом.
    ctx = {
        "ref_url":               ref_url,
        "ref_reward":            bc.referral_reward_line(
            config.bonus_mode(),
            first_device_bonus=config.CPA_FIRST_DEVICE_BONUS_RUB,
            first_topup_bonus=config.REFERRAL_FIRST_TOPUP_BONUS_RUB,
            first_topup_threshold=config.REFERRAL_FIRST_TOPUP_THRESHOLD_RUB,
            ref_percent=config.REFERRAL_PERCENT,
        ),
        "first_topup_bonus":     int(config.REFERRAL_FIRST_TOPUP_BONUS_RUB),
        "first_topup_threshold": int(config.REFERRAL_FIRST_TOPUP_THRESHOLD_RUB),
        "ref_percent":           int(config.REFERRAL_PERCENT),
        "first_device_bonus":    int(config.CPA_FIRST_DEVICE_BONUS_RUB),
    }
    text = await msg("invite_friend_intro", **ctx)
    share_text = await msg("invite_friend_share", ref_url=ref_url)
    tg_share_url = (
        "https://t.me/share/url?"
        f"url={_urlquote(ref_url)}&text={_urlquote(share_text)}"
    )
    # Extract inline-кнопки из текста админа (если он вставил [[…|cmd:…]])
    # ДО построения клавиатуры — они станут отдельными inline-строками
    # выше «Поделиться в Telegram».
    text, extra_kb = extract_inline_buttons(text)
    kb_rows: list[list[InlineKeyboardButton]] = []
    if extra_kb:
        kb_rows.extend(extra_kb.inline_keyboard)
    kb_rows.append(
        [InlineKeyboardButton(text="📤 Поделиться в Telegram", url=tg_share_url)],
    )
    kb_rows.append([_HOME_BTN])
    kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
    await message.answer(text, parse_mode="HTML",
                         disable_web_page_preview=True, reply_markup=kb)


ACTION_HANDLERS = {
    "cabinet": act_cabinet,
    "bonus_subscribe": act_bonus_subscribe,
    "balance": act_balance,
    "devices": act_devices,
    "plans": act_plans,
    "rules": act_rules,
    "help": act_help,
    "main_menu": act_main_menu,
    "invite_friend": act_invite_friend,
    "cabinet_broken": act_cabinet_broken,
    "vpn_broken": act_vpn_broken,
    "about": act_about,
    "not_found": act_not_found,
    "support": act_support,
    "privacy_policy": act_privacy_policy,
    "terms_of_service": act_terms_of_service,
    "support_contacts": act_support_contacts,
    "instruction": act_instruction,
}


@dp.message(F.text)
async def on_text(message: types.Message, bot: Bot, state: FSMContext):
    """Универсальный обработчик: кнопки из БД. Должен быть последним.
    FSM-стейт-хендлеры обрабатываются раньше, но если юзер нажал кнопку
    меню посреди FSM — сбрасываем и обрабатываем как обычное действие."""
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        res = await bc.resolve_text(message.text, conn)
    if not res:
        # Бот не ожидал это сообщение (свободный текст вне меню/флоу) — не молчим,
        # а направляем в поддержку (раньше тихо игнорировали). Текст правится в
        # админке (bot_messages → unknown_message), ссылка — {support_url}.
        await _answer_msg(message, "unknown_message")
        return
    await state.clear()
    if res.get("kind") == "message" and res.get("msg_key"):
        text = await msg(res["msg_key"], full_name=message.from_user.full_name)
        # Sprint 3.B.fix12: extract inline-кнопки из текста (если админ
        # добавил [[Текст|url:...]] / [[Текст|cmd:...]] в сообщение).
        text, inline_kb = extract_inline_buttons(text)
        if inline_kb:
            # Если есть inline-кнопки — они приоритет. Reply-keyboard
            # из main menu остаётся видимой с прошлого сообщения.
            await message.answer(text, parse_mode="HTML",
                                 disable_web_page_preview=True,
                                 reply_markup=inline_kb)
        else:
            await message.answer(text, parse_mode="HTML",
                                 disable_web_page_preview=True,
                                 reply_markup=await menu_kb("main", message.from_user.id))
        return
    handler = ACTION_HANDLERS.get(res.get("action"))
    if handler:
        await handler(_EditProxy(message, message.from_user,
                                 screen=res.get("action") or "", edit=False), bot)


# Sprint 3.B.fix12: callback диспатчер для кнопок [[Текст|cmd:action]].
# Подменяет from_user в сообщении-носителе на того кто кликнул — иначе
# action-handlers (читающие message.from_user.id) увидят бота.
@dp.callback_query(F.data.startswith("cmd:"))
async def cb_inline_cmd(callback: types.CallbackQuery, bot: Bot, state: FSMContext):
    action = callback.data[len("cmd:"):]
    # Sprint 14: специальный action add_device — запускает FSM добавления
    # устройства (нужен state, поэтому не идёт через ACTION_HANDLERS).
    if action == "add_device":
        await state.clear()
        # Экран «Новое устройство» с 2 кнопками (edit-in-place, не плодим).
        target = _EditProxy(callback.message, callback.from_user)
        await target.answer(await msg("device_add_choose"), parse_mode="HTML",
                            reply_markup=_add_entry_kb())
        await callback.answer()
        return
    # Sprint 14: «быстрое» добавление — пропускаем шаг имени (пустое name),
    # сразу к выбору ОС. Юзер потом сможет переименовать через ⚙ Управление.
    if action == "add_device_quick":
        await state.clear()
        await state.update_data(name="")
        # Выбор ОС отключён (DEVICE_OS_PICKER_ENABLED=False) → минуем ОС, сразу к
        # тарифу (как в dev:addquick из раздела «Подписки»; раньше этот путь из
        # главного меню гейт пропускал и всё равно спрашивал ОС — баг).
        if not config.DEVICE_OS_PICKER_ENABLED:
            user_id = await _resolve_user_id(callback.from_user.id)
            if not user_id:
                await callback.answer("Аккаунт не найден.", show_alert=True)
                return
            await _goto_plan_picker(callback.message, user_id, state)
            await callback.answer()
            return
        await state.set_state(AddDevice.waiting_os)
        target = _EditProxy(callback.message, callback.from_user)
        await target.answer(await msg("device_choose_os"), reply_markup=_os_picker_kb())
        await callback.answer()
        return
    # Sprint 14: action topup — переадресует на cb_balance_topup (тот же flow что
    # и кнопка «💸 Пополнить» в меню баланса).
    if action == "topup":
        await state.clear()
        await cb_balance_topup(callback)
        return
    # Промокод: admin может вставить [[🎫 Ввести промокод|cmd:promo]] в любой
    # текст сообщения. Нужен FSM (как add_device) — не идёт через ACTION_HANDLERS.
    # Тот же flow, что кнопка promo:enter (cb_promo_enter).
    if action == "promo":
        await state.clear()
        await _open_promo_fsm(callback.message, state)
        await callback.answer()
        return
    handler = ACTION_HANDLERS.get(action)
    if not handler:
        await callback.answer("Действие не найдено", show_alert=True)
        return
    await state.clear()
    # Edit-in-place: «страничные» действия (Баланс/Устройства/Тарифы/Помощь/…)
    # заменяют текущее сообщение, а не плодят новое — через _EditProxy, без
    # правок в самих act_*. Действия из _NO_EDIT_ACTIONS (кабинет/бонус/
    # приглашение) шлют новое сообщение: там несколько сообщений/квитанция.
    if action in _NO_EDIT_ACTIONS:
        try:
            # aiogram v3 / pydantic v2: model_copy с переопределением from_user
            target = callback.message.model_copy(update={"from_user": callback.from_user})
        except Exception:
            # Fallback — вызовем напрямую, action может всё равно сработать
            target = callback.message
    else:
        target = _EditProxy(callback.message, callback.from_user, screen=action)
    try:
        await handler(target, bot)
    except Exception as e:
        log.exception("inline cmd action %s failed: %s", action, e)
        await callback.answer("Ошибка обработки", show_alert=True)
        return
    await callback.answer()


async def _base_commands() -> list[BotCommand]:
    """Базовый набор bot-команд для всех юзеров.
    REG-037: /menu — отдельная команда возврата в главное меню (с балансом
    и устройствами). /start теперь имеет описание «Запустить / Перезапустить»
    — это для первичной регистрации/welcome, не для рутины."""
    return [
        BotCommand(command="start", description="Запустить / Перезапустить"),
        BotCommand(command="menu", description="🏠 Главное меню"),
        BotCommand(command="cabinet", description="Личный кабинет"),
        BotCommand(command="balance", description="Баланс"),
        BotCommand(command="devices", description="Устройства"),
        BotCommand(command="plans", description="Тарифы"),
        BotCommand(command="invite", description="🤝 Пригласить друга"),
        BotCommand(command="help", description="Помощь"),
        BotCommand(command="support", description="Поддержка"),
    ]


async def update_user_commands(bot: Bot, chat_id: int, tg_id: int) -> None:
    """Per-chat chat-menu (синяя кнопка слева внизу). REG-018: один
    источник истины с menu_kb/inline_menu_kb через _get_menu_state —
    если bonus_given=TRUE, /bonus физически отсутствует в наборе команд."""
    commands = await _base_commands()
    state = await _get_menu_state(tg_id)
    if not state["bonus_given"]:
        commands.insert(1, BotCommand(command="bonus",
                                       description=f"🎁 Бонус {int(welcome_bonus_amount())}₽"))
    # Партнёрам — команда /partner в ⌘-меню (сейф + вывод USDT). Только is_partner.
    if state.get("is_partner"):
        commands.append(BotCommand(command="partner",
                                   description="🤝 Партнёрам (вывод USDT)"))
    try:
        await bot.set_my_commands(commands, scope=BotCommandScopeChat(chat_id=chat_id))
    except Exception as e:
        log.warning("set_my_commands(chat=%s) failed: %s", chat_id, e)


async def _setup_bot_menu(bot: Bot) -> None:
    """Sprint 3.B.fix9: глобальная регистрация команд (для новых юзеров).
    Sprint 3.B.fix11: per-chat scope обновляется через update_user_commands().

    Глобальная меню-кнопка (default scope) — `MenuButtonCommands`. Это важно НЕ
    только как дефолт для чатов без персональной кнопки: на Telegram Desktop
    кнопка быстрых команд «⌘» показывается именно когда ГЛОБАЛЬНЫЙ дефолт =
    Commands. Персональная web-app «🌐 Кабинет» (`_set_site_menu_button` на /start и
    в act_cabinet, URL `/tgapp`) ставится ПОВЕРХ дефолта и с ⌘ уживается — у
    зарегавшегося юзера слева «Сайт», справа ⌘, снаружи «Open» (Main App). Если
    сделать дефолтом саму web-app — ⌘ на десктопе пропадает (регресс c2c1958)."""
    try:
        await bot.set_my_commands(await _base_commands(),
                                  scope=BotCommandScopeDefault())
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
        log.info("Bot menu установлен (команды ⌘ = default scope)")
    except Exception as e:
        log.warning("Не удалось установить bot menu: %s", e)


# ──────────── Запуск ────────────
async def main():
    _start_metrics_server()              # Sprint 1.D.1: метрики до старта polling
    await db.get_pool()  # ранний разогрев пула — увидим ошибки подключения сразу
    # Прокси-нода берётся из пула (stores/proxy_pool): одна зашитая нода отвалится —
    # бот молча переставал получать апдейты. Сторож подменит сессию на живую ноду
    # без рестарта юнита. URL прокси не логируем целиком — в нём пароль.
    from bot import tg_session
    bot, _proxy = await tg_session.make_bot(config.BOT_TOKEN, label="бот")
    tg_session.start_proxy_watch(bot, _proxy, label="бот")
    await _setup_bot_menu(bot)
    # Sprint 14: background-subscriber на Redis канал bot_content.invalidate.
    # При admin save → publish → bot мгновенно сбрасывает свой кэш сообщений/
    # кнопок (без ожидания TTL 1ч и без рестарта). start_subscriber()
    # сохраняет ссылку на task в module — иначе GC может его собрать.
    bc.start_subscriber()
    # Hot-reload business_settings.json — бот сразу видит новые
    # BONUS_SUBSCRIBE / MIN_TOPUP_AMOUNT / SUPPORT_URL и т.п.
    from core import business_settings as _bs_hot
    _bs_hot.start_subscriber()
    log.info("Бот SihaVPN запущен")
    try:
        await dp.start_polling(bot)
    finally:
        await db.close_pool()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Бот остановлен")
