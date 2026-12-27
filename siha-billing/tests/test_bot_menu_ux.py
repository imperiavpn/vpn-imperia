"""Тесты бот-UX: TG ID в главном меню, пагинация устройств, edit-in-place.

Часть тестов трогает `bot.bot` (тянет aiogram+qrcode — prod-зависимости из
requirements.txt; на CI установлены, локально без venv могут отсутствовать).
Такие тесты помечены `@_needs_bot` и пропускаются без aiogram/qrcode.
Проверки на `bot.bot_content` — чистый Python, идут всегда.
"""
from __future__ import annotations

import asyncio
import importlib.util

import pytest

_HAS_BOT_DEPS = (
    importlib.util.find_spec("qrcode") is not None
    and importlib.util.find_spec("aiogram") is not None
)
_needs_bot = pytest.mark.skipif(
    not _HAS_BOT_DEPS, reason="qrcode/aiogram not installed locally",
)

if _HAS_BOT_DEPS:  # импорт только когда зависимости на месте (иначе collection упадёт)
    from bot import bot as bot_mod


# ─────────────── bot_content (без тяжёлых зависимостей) ───────────────


def test_main_menu_default_has_no_hardcoded_id():
    """ID теперь управляется кодом (_ensure_id_line, спойлер), а не шаблоном —
    в дефолте main_menu не должно быть {tg_id}/ID-строки."""
    from bot import bot_content as bc

    d = bc.DEFAULT_MESSAGES["main_menu"]
    assert "{tg_id}" not in d["text"]
    assert "🆔" not in d["text"]


def test_promo_action_available_in_picker():
    """cmd:promo — в списке действий (ACTIONS) → админ может вставить кнопку
    промокода [[…|cmd:promo]] через редактор bot_messages."""
    from bot import bot_content as bc

    assert "promo" in bc.ACTIONS
    assert bc.ACTIONS["promo"]


@_needs_bot
def test_extract_inline_button_cmd_promo():
    """[[…|cmd:promo]] в тексте → inline-кнопка с callback_data=cmd:promo."""
    text, kb = bot_mod.extract_inline_buttons(
        "Текст\n[[🎫 Ввести промокод|cmd:promo]]",
    )
    assert kb is not None
    btn = kb.inline_keyboard[0][0]
    assert btn.callback_data == "cmd:promo"
    assert "промокод" in btn.text.lower()
    assert "[[" not in text  # тег вырезан из тела


# ─────────────── цвет инлайн-кнопки (Bot API 9.4 style) ───────────────


def test_resolve_button_style_aliases():
    """Русские/англ./emoji ярлыки → 3 значения API; неизвестное → None."""
    from bot import bot_content as bc

    assert bc.resolve_button_style("синий") == "primary"
    assert bc.resolve_button_style("Зелёный") == "success"
    assert bc.resolve_button_style("КРАСНЫЙ") == "danger"
    assert bc.resolve_button_style("blue") == "primary"
    assert bc.resolve_button_style("🔴") == "danger"
    # несуществующие цвета (юзер просил фиол/розовый/жёлтый — их в API нет)
    assert bc.resolve_button_style("фиолетовый") is None
    assert bc.resolve_button_style("жёлтый") is None
    assert bc.resolve_button_style("") is None
    assert bc.resolve_button_style(None) is None


@_needs_bot
def test_extract_inline_button_with_color():
    """[[Текст|cmd:NAME|красный]] → кнопка со style=danger."""
    _, kb = bot_mod.extract_inline_buttons("[[🔥 Продлить|cmd:topup|красный]]")
    btn = kb.inline_keyboard[0][0]
    assert btn.callback_data == "cmd:topup"
    assert getattr(btn, "style", None) == "danger"


@_needs_bot
def test_extract_inline_button_without_color_has_no_style():
    """Без 3-го сегмента — обычная кнопка (style пустой)."""
    _, kb = bot_mod.extract_inline_buttons("[[Меню|cmd:main_menu]]")
    btn = kb.inline_keyboard[0][0]
    assert getattr(btn, "style", None) is None


@_needs_bot
def test_extract_inline_url_button_with_color():
    """URL-кнопка тоже красится: [[Текст|url:...|синий]] → style=primary."""
    _, kb = bot_mod.extract_inline_buttons(
        "[[Сайт|url:https://example.com|синий]]",
    )
    btn = kb.inline_keyboard[0][0]
    assert btn.url == "https://example.com"
    assert getattr(btn, "style", None) == "primary"


# ─────────────── цвета КОДОВЫХ кнопок (_cb_style / _colorize_kb) ───────────────


@_needs_bot
def test_cb_style_exact_and_prefix():
    """Цвет по callback_data: точное совпадение + префикс (id в хвосте)."""
    assert bot_mod._cb_style("nav:home") == "primary"
    assert bot_mod._cb_style("cmd:balance") == "success"
    assert bot_mod._cb_style("cmd:devices") == "success"
    assert bot_mod._cb_style("cmd:support") == "primary"
    assert bot_mod._cb_style("bal:topup") == "success"
    assert bot_mod._cb_style("dev:resume:06C8") == "success"
    assert bot_mod._cb_style("dev:buygb:06C8") == "success"
    assert bot_mod._cb_style("dev:qr:7426") == "success"       # ссылка и QR — зелёный
    assert bot_mod._cb_style("dev:upkey:7426") == "danger"     # Обновить ключ — красный (как Удалить)
    assert bot_mod._cb_style("dev:users:06C8") == "primary"
    assert bot_mod._cb_style("dev:del:7426") == "danger"
    # Подтверждение добавления устройства (отложенный флоу)
    assert bot_mod._cb_style("dev_addok") == "success"         # ✅ Добавить
    assert bot_mod._cb_style("dev_addcancel") == "danger"      # ❌ Отмена
    assert bot_mod._cb_style("dev_addpickback") == "primary"   # « Другое приложение
    # не в мапе → без цвета
    assert bot_mod._cb_style("dev:rename:1") is None
    assert bot_mod._cb_style("bal:history:all") is None
    assert bot_mod._cb_style(None) is None


@_needs_bot
def test_colorize_kb_sets_and_preserves():
    """_colorize_kb красит по cb, не трогает уже покрашенные и без cb."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗑", callback_data="dev:del:1")],
        [InlineKeyboardButton(text="url", url="https://x.io")],           # без cb
        [bot_mod._inline_btn(text="ручной", callback_data="dev:del:2", style="success")],  # уже покрашена
    ])
    bot_mod._colorize_kb(kb)
    assert kb.inline_keyboard[0][0].style == "danger"            # покрашена по cb
    assert getattr(kb.inline_keyboard[1][0], "style", None) is None  # url не трогаем
    assert kb.inline_keyboard[2][0].style == "success"          # ручной цвет сохранён


@_needs_bot
def test_home_btn_is_blue():
    """🏠 Главное меню (shared _HOME_BTN) — синий везде."""
    assert getattr(bot_mod._HOME_BTN, "style", None) == "primary"


# ─────────────── render() подстановка {tg_id} ───────────────


@_needs_bot
def test_render_substitutes_tg_id():
    assert bot_mod.render("ID: {tg_id}", tg_id=777888) == "ID: 777888"


@_needs_bot
def test_render_ignores_absent_tg_id_kwarg():
    """Если в тексте нет {tg_id} — лишний kwarg безвреден (не падает)."""
    assert bot_mod.render("без плейсхолдера", tg_id=1) == "без плейсхолдера"


# ─────────────── _pagination_row ───────────────


@_needs_bot
@pytest.mark.parametrize("page,total,expected_texts", [
    (0, 1, []),                        # одна страница — навигации нет
    (0, 3, ["1/3", "▶"]),              # первая
    (1, 3, ["◀", "2/3", "▶"]),         # средняя
    (2, 3, ["◀", "3/3"]),              # последняя
])
def test_pagination_row_texts(page, total, expected_texts):
    row = bot_mod._pagination_row("dev:list", page, total)
    assert [b.text for b in row] == expected_texts


@_needs_bot
def test_pagination_row_callbacks():
    row = bot_mod._pagination_row("dev:list", 1, 3)
    cb = {b.text: b.callback_data for b in row}
    assert cb["◀"] == "dev:list:0"
    assert cb["▶"] == "dev:list:2"
    assert cb["2/3"] == "noop"


# ─────────────── _paginate_menu_kb (кнопки главного меню) ───────────────


def _btn_rows_kb(n):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"b{i}", callback_data=f"cmd:x{i}")]
        for i in range(n)])


@_needs_bot
def test_paginate_menu_no_change_when_fits():
    kb = _btn_rows_kb(5)
    out = bot_mod._paginate_menu_kb(kb, 0)
    assert out is kb and len(out.inline_keyboard) == 5


@_needs_bot
def test_paginate_menu_first_page():
    out = bot_mod._paginate_menu_kb(_btn_rows_kb(7), 0)
    rows = out.inline_keyboard
    assert len(rows) == 6  # 5 кнопок + строка пагинации
    assert [r[0].text for r in rows[:5]] == ["b0", "b1", "b2", "b3", "b4"]
    pag = rows[5]
    assert [b.text for b in pag] == ["1/2", "▶"]
    assert pag[-1].callback_data == "menu:page:1"


@_needs_bot
def test_paginate_menu_last_page_remainder():
    out = bot_mod._paginate_menu_kb(_btn_rows_kb(7), 1)
    rows = out.inline_keyboard
    btns = [r[0].text for r in rows if r[0].callback_data.startswith("cmd:")]
    assert btns == ["b5", "b6"]  # остаток 7 - 5
    pag = next(r for r in rows if any(b.callback_data == "noop" for b in r))
    assert [b.text for b in pag] == ["◀", "2/2"]
    assert pag[0].callback_data == "menu:page:0"


@_needs_bot
def test_paginate_menu_clamps_out_of_range():
    out = bot_mod._paginate_menu_kb(_btn_rows_kb(7), 99)
    pag = next(r for r in out.inline_keyboard if any(b.callback_data == "noop" for b in r))
    assert [b.text for b in pag] == ["◀", "2/2"]


# ─────────────── _EditProxy ───────────────


class _FakeMessage:
    """Минимальный стенд под aiogram Message для _EditProxy."""

    def __init__(self, text="старый текст"):
        self.text = text
        self.chat = object()
        self.edited: list = []
        self.answered: list = []
        self._edit_raises = None

    async def edit_text(self, text, reply_markup=None, **kw):
        if self._edit_raises is not None:
            raise self._edit_raises
        self.edited.append((text, reply_markup))
        return "edited"

    async def answer(self, text, reply_markup=None, **kw):
        self.answered.append((text, reply_markup))
        return "answered"

    async def answer_photo(self, *a, **kw):
        self.answered.append(("photo", a, kw))
        return "photo"


def _inline_kb():
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="x", callback_data="y")]])


def _reply_kb():
    from aiogram.types import KeyboardButton, ReplyKeyboardMarkup
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="x")]])


@_needs_bot
def test_edit_proxy_edits_inline_message():
    """Инлайн-разметка на текстовом сообщении → правка на месте, без нового."""
    msg = _FakeMessage()
    proxy = bot_mod._EditProxy(msg, from_user="U")
    asyncio.run(proxy.answer("новый", reply_markup=_inline_kb()))
    assert len(msg.edited) == 1 and msg.edited[0][0] == "новый"
    assert msg.answered == []


@_needs_bot
def test_edit_proxy_reply_keyboard_sends_new():
    """ReplyKeyboardMarkup edit_text не умеет → шлём новое сообщение."""
    msg = _FakeMessage()
    proxy = bot_mod._EditProxy(msg, from_user="U")
    asyncio.run(proxy.answer("меню", reply_markup=_reply_kb()))
    assert msg.edited == []
    assert len(msg.answered) == 1


@_needs_bot
def test_edit_proxy_second_answer_is_new_message():
    """Первый .answer правит на месте, второй — уже новое сообщение."""
    msg = _FakeMessage()
    proxy = bot_mod._EditProxy(msg, from_user="U")
    asyncio.run(proxy.answer("страница", reply_markup=_inline_kb()))
    asyncio.run(proxy.answer("ещё сообщение", reply_markup=_inline_kb()))
    assert len(msg.edited) == 1
    assert len(msg.answered) == 1


@_needs_bot
def test_edit_proxy_media_message_not_edited():
    """Медиа-сообщение (text=None) не редактируется — шлём новое."""
    msg = _FakeMessage(text=None)
    proxy = bot_mod._EditProxy(msg, from_user="U")
    asyncio.run(proxy.answer("текст", reply_markup=_inline_kb()))
    assert msg.edited == []
    assert len(msg.answered) == 1


@_needs_bot
def test_edit_proxy_not_modified_is_swallowed():
    """«message is not modified» → не шлём новое (нет дубля меню)."""
    from aiogram.exceptions import TelegramBadRequest

    exc = None
    try:
        exc = TelegramBadRequest(
            method=None, message="Bad Request: message is not modified")
    except TypeError:
        pass
    if exc is None or "not modified" not in str(exc).lower():
        pytest.skip("не удалось сконструировать TelegramBadRequest на этом aiogram")

    msg = _FakeMessage()
    msg._edit_raises = exc
    proxy = bot_mod._EditProxy(msg, from_user="U")
    asyncio.run(proxy.answer("тот же", reply_markup=_inline_kb()))
    assert msg.answered == []  # ничего нового не отправили


@_needs_bot
def test_edit_proxy_delegates_and_overrides_from_user():
    """from_user переопределён; прочие атрибуты (chat, answer_photo) делегируются."""
    msg = _FakeMessage()
    proxy = bot_mod._EditProxy(msg, from_user="CLICKER")
    assert proxy.from_user == "CLICKER"
    assert proxy.chat is msg.chat
    asyncio.run(proxy.answer_photo(b"\x00"))
    assert msg.answered and msg.answered[0][0] == "photo"


# ─────────────── _render_devices_list: пагинация по 5 ───────────────


class _FakeConn:
    async def fetchval(self, q, *a):
        # _render_devices_list читает subscription_stopped — по умолчанию FALSE.
        return False


class _FakeAcquire:
    async def __aenter__(self):
        return _FakeConn()

    async def __aexit__(self, *a):
        return False


class _FakePool:
    def acquire(self):
        return _FakeAcquire()


def _fake_devices(n):
    return [{"id": f"dev{i}", "os": "iOS", "device_short": f"S{i}",
             "name": f"Phone {i}", "plan_name": "Plan"} for i in range(n)]


def _patch_devices(monkeypatch, devices):
    async def _fake_pool():
        return _FakePool()

    async def _fake_list(conn, user_id):
        return devices

    monkeypatch.setattr(bot_mod.db, "get_pool", _fake_pool)
    monkeypatch.setattr(bot_mod.device_service, "list_user_devices", _fake_list)


def _kb_texts(kb):
    return [[b.text for b in row] for row in kb.inline_keyboard]


@_needs_bot
def test_devices_pagination_first_page(monkeypatch):
    _patch_devices(monkeypatch, _fake_devices(12))
    title, kb = asyncio.run(bot_mod._render_devices_list(1, page=0))
    rows = kb.inline_keyboard
    # 5 устройств + строка пагинации + «добавить» + «домой»
    assert len(rows) == 5 + 1 + 1 + 1
    assert all(r[0].callback_data.startswith("dev:view:") for r in rows[:5])
    pag = [b.text for b in rows[5]]
    assert pag == ["1/3", "▶"]
    assert "из 12" in title and "стр. 1/3" in title


@_needs_bot
def test_devices_pagination_last_page_remainder(monkeypatch):
    _patch_devices(monkeypatch, _fake_devices(12))
    title, kb = asyncio.run(bot_mod._render_devices_list(1, page=2))
    rows = kb.inline_keyboard
    # На последней странице 12 % 5 = 2 устройства
    assert sum(1 for r in rows if r[0].callback_data.startswith("dev:view:")) == 2
    # строка пагинации содержит ◀ и индикатор без ▶
    pag_row = next(r for r in rows if any(b.callback_data == "noop" for b in r))
    assert [b.text for b in pag_row] == ["◀", "3/3"]
    assert "стр. 3/3" in title


@_needs_bot
def test_devices_single_page_no_pagination(monkeypatch):
    _patch_devices(monkeypatch, _fake_devices(3))
    title, kb = asyncio.run(bot_mod._render_devices_list(1, page=0))
    # нет строки-индикатора страниц
    assert not any(
        any(b.callback_data == "noop" for b in row) for row in kb.inline_keyboard)
    assert "стр." not in title and "из 3" in title


@_needs_bot
def test_devices_page_clamped_out_of_range(monkeypatch):
    """page за пределами → зажимается к последней (не падает, не пусто)."""
    _patch_devices(monkeypatch, _fake_devices(7))
    title, kb = asyncio.run(bot_mod._render_devices_list(1, page=99))
    assert "стр. 2/2" in title  # 7 устройств → 2 страницы, зажали к 2-й


# ─────────────── _ensure_id_line ───────────────


@_needs_bot
def test_ensure_id_line_injects_spoiler():
    text = "🏠 <b>Главное меню</b>\n\n💰 Баланс: <b>0₽</b>"
    out = bot_mod._ensure_id_line(text, 12345)
    # ID замазан спойлером (виден по тапу)
    assert "🆔 ID: <tg-spoiler>12345</tg-spoiler>" in out
    assert out.startswith("🏠 <b>Главное меню</b>")
    # ID под заголовком и над балансом
    assert out.index("12345") < out.index("Баланс")


@_needs_bot
def test_ensure_id_line_no_double_when_present():
    text = "🏠 <b>Главное меню</b>\n\n🆔 ID: <tg-spoiler>777</tg-spoiler>\n💰 Баланс"
    out = bot_mod._ensure_id_line(text, 777)
    assert out == text
    assert out.count("<tg-spoiler>777</tg-spoiler>") == 1


@_needs_bot
def test_ensure_id_line_not_confused_by_balance_digits():
    """ID 5 не должен «найтись» в сумме баланса 5.00 — строку всё равно вставим."""
    text = "🏠 <b>Меню</b>\n\n💰 Баланс: <b>5.00₽</b>"
    out = bot_mod._ensure_id_line(text, 5)
    assert "🆔 ID: <tg-spoiler>5</tg-spoiler>" in out


# ─────────────── _render_history: пагинация истории ───────────────


class _FakeHistConn:
    def __init__(self, total, rows):
        self._total = total
        self._rows = rows
        self.last_limit = None
        self.last_offset = None

    async def fetchval(self, q, *a):
        return self._total

    async def fetch(self, q, *a):
        _uid, limit, offset = a
        self.last_limit, self.last_offset = limit, offset
        return self._rows[offset:offset + limit]


class _FakeHistAcquire:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *a):
        return False


class _FakeHistPool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return _FakeHistAcquire(self._conn)


def _fake_txns(n):
    # id обязателен: _render_history группирует transaction_items по int(r["id"])
    # (Блок D — разворот «Списание за день» по устройствам). Без ключа — KeyError.
    return [{"id": i, "type": "income" if i % 2 else "expense", "title": f"op{i}",
             "amount": i + 1, "ts": f"01.01 {i % 24:02d}:00"} for i in range(n)]


def _patch_history(monkeypatch, total, rows):
    conn = _FakeHistConn(total, rows)

    async def _pool():
        return _FakeHistPool(conn)

    monkeypatch.setattr(bot_mod.db, "get_pool", _pool)
    return conn


@_needs_bot
def test_history_first_page(monkeypatch):
    conn = _patch_history(monkeypatch, 25, _fake_txns(25))
    text, kb = asyncio.run(bot_mod._render_history(1, page=0))
    assert conn.last_limit == 10 and conn.last_offset == 0
    op_lines = [ln for ln in text.split("\n") if " · op" in ln]
    assert len(op_lines) == 10
    pag = next(r for r in kb.inline_keyboard if any(b.callback_data == "noop" for b in r))
    assert [b.text for b in pag] == ["1/3", "▶"]
    assert "(25)" in text and "стр. 1/3" in text
    assert kb.inline_keyboard[-1][0].callback_data == "cmd:balance"


@_needs_bot
def test_history_last_page_offset_and_nav(monkeypatch):
    conn = _patch_history(monkeypatch, 25, _fake_txns(25))
    text, kb = asyncio.run(bot_mod._render_history(1, page=2))
    assert conn.last_offset == 20  # 3-я страница по 10
    pag = next(r for r in kb.inline_keyboard if any(b.callback_data == "noop" for b in r))
    assert [b.text for b in pag] == ["◀", "3/3"]
    op_lines = [ln for ln in text.split("\n") if " · op" in ln]
    assert len(op_lines) == 5  # 25 - 20


@_needs_bot
def test_history_single_page_no_pagination(monkeypatch):
    _patch_history(monkeypatch, 5, _fake_txns(5))
    text, kb = asyncio.run(bot_mod._render_history(1, page=0))
    assert not any(
        any(b.callback_data == "noop" for b in row) for row in kb.inline_keyboard)
    assert "стр." not in text
    assert kb.inline_keyboard[-1][0].callback_data == "cmd:balance"


@_needs_bot
def test_history_empty(monkeypatch):
    _patch_history(monkeypatch, 0, [])
    text, kb = asyncio.run(bot_mod._render_history(1, page=0))
    # Пустая история filter-aware: показывает тип фильтра, а не generic-текст
    # (для filter=all title_head = «📖 Вся история»).
    assert text == "<b>📖 Вся история</b>: пока пусто."
    # даже на пустой истории есть кнопки назад
    assert kb.inline_keyboard[-1][0].callback_data == "cmd:balance"


# ─── _insufficient_balance_kb: site_url (PAY_SITE_ONLY) vs легаси пресеты ───
@_needs_bot
def test_insufficient_kb_legacy_presets():
    # site_url=None → прежняя раскладка: [Пополнить N₽ → bal:topupset:N] /
    # [Другая сумма → bal:topupset:custom] / [Главное меню].
    kb = bot_mod._insufficient_balance_kb(300.0, 100.0)
    assert kb.inline_keyboard[0][0].callback_data.startswith("bal:topupset:")
    assert any(b.callback_data == "bal:topupset:custom"
               for row in kb.inline_keyboard for b in row)


@_needs_bot
def test_insufficient_kb_site_only_single_link():
    # site_url задан (PAY_SITE_ONLY_ENABLED) → одна URL-кнопка на ЛК на сайте +
    # «Главное меню», БЕЗ bal:topupset (внутри-бот платёж не создаётся).
    url = "https://siha.one/auth/from_bot/TOKEN#topup"
    kb = bot_mod._insufficient_balance_kb(300.0, 100.0, url)
    assert kb.inline_keyboard[0][0].url == url
    assert kb.inline_keyboard[-1][0].callback_data == "cmd:main_menu"
    assert all("topupset" not in (getattr(b, "callback_data", "") or "")
               for row in kb.inline_keyboard for b in row)


@_needs_bot
def test_device_card_has_no_os_line():
    """Карточка подписки в боте НЕ показывает ОС: пикер ОС выключен, у новых
    подписок там «any», а fp подбирается по UA запроса (дек-2026). Иконка
    статуса по-прежнему берётся из d['os'] — поле живо."""
    text = bot_mod._device_view_text({
        "os": "any", "name": "Моя подписка", "device_short": "2B65",
        "plan_name": "ПРЕМИУМ", "plan_price": None, "created": "01.12.2026",
        "auto_renew": True, "is_paused": False,
    })
    assert "ОС" not in text, text
    assert "any" not in text, text
    assert "ПРЕМИУМ" in text and "2B65" in text


# ───────── нижняя клавиатура в боте v2 (кнопки навигации) ─────────
# Боевой дек-2026: у юзера v2 нижних кнопок не было вовсе — экраны v2
# инлайновые (часто медиа), а у одного сообщения разметка либо inline-,
# либо reply-, поэтому носителя у клавиатуры не оставалось.
class _KbBot:
    """Мини-бот: считает отправленное и удалённое."""

    def __init__(self, delete_ok: bool = True):
        self.sent: list[tuple[int, str]] = []
        self.deleted: list[int] = []
        self._delete_ok = delete_ok
        self._mid = 100

    async def send_message(self, chat_id, text, **kw):
        self._mid += 1
        self.sent.append((chat_id, text))
        return type("M", (), {"message_id": self._mid})()

    async def delete_message(self, chat_id, message_id):
        if not self._delete_ok:
            raise RuntimeError("message can't be deleted")
        self.deleted.append(message_id)


def _kb_run(monkeypatch, mode: str, *, delete_ok: bool = True) -> _KbBot:
    async def fake_menu_kb(menu, tg_id=None):
        return {"menu": menu}
    monkeypatch.setattr(bot_mod, "menu_kb", fake_menu_kb)
    monkeypatch.setattr(bot_mod.config, "BOT_MENU_KEYBOARD_V2", mode, raising=False)
    b = _KbBot(delete_ok=delete_ok)
    asyncio.run(bot_mod._ensure_menu_keyboard(b, 55, 777))
    return b


@_needs_bot
def test_ensure_menu_keyboard_default_keeps_hint(monkeypatch):
    """Дефолт (пусто → message): сообщение с клавиатурой ОСТАЁТСЯ — при
    удалении кнопка не успевает появиться (владелец, дек-2026)."""
    b = _kb_run(monkeypatch, "")
    assert len(b.sent) == 1 and b.sent[0][0] == 55
    assert b.deleted == []


@_needs_bot
def test_ensure_menu_keyboard_silent_mode_deletes_hint(monkeypatch):
    """silent — явный выбор: подсказку убираем сразу после отправки."""
    b = _kb_run(monkeypatch, "silent")
    assert len(b.sent) == 1 and b.deleted == [101]


@_needs_bot
def test_ensure_menu_keyboard_off_sends_nothing(monkeypatch):
    """off: kill-switch — ни сообщения, ни клавиатуры."""
    b = _kb_run(monkeypatch, "off")
    assert b.sent == [] and b.deleted == []


@_needs_bot
def test_ensure_menu_keyboard_delete_failure_is_soft(monkeypatch):
    """Удалить не вышло → подсказка просто остаётся, экран не падает."""
    b = _kb_run(monkeypatch, "silent", delete_ok=False)
    assert len(b.sent) == 1 and b.deleted == []
