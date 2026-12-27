"""Тесты реферальной кнопки бота (build_referral_url + регистрации).

Часть тестов трогает `bot.bot`, который тянет aiogram+qrcode — это
prod-зависимости из requirements.txt, на CI они установлены. Локально
без venv-файла они могут отсутствовать, тогда часть тестов пропускается
через importlib.util.find_spec. Остальные проверки — на `bot.bot_content`
(чистый Python, зависит только от core.db).
"""
from __future__ import annotations

import importlib.util

import pytest

_HAS_BOT_DEPS = (
    importlib.util.find_spec("qrcode") is not None
    and importlib.util.find_spec("aiogram") is not None
)
_needs_bot = pytest.mark.skipif(
    not _HAS_BOT_DEPS, reason="qrcode/aiogram not installed locally",
)


# ─────────────── Регистрации в bot_content (нет тяжёлых зависимостей) ───────────────


def test_invite_friend_is_exposed_to_admin_editor():
    """В админке в модалке редактирования сообщений должен появиться
    invite_friend в списке доступных cmd — иначе админ не сможет вставлять
    [[Пригласить друга|cmd:invite_friend]] в кастомные тексты."""
    from bot import bot_content

    assert "invite_friend" in bot_content.ACTIONS
    assert bot_content.ACTIONS["invite_friend"] == "Пригласить друга"


def test_invite_friend_in_default_reply_keyboard():
    """DEFAULT_BUTTONS определяет reply-меню на случай пустой БД. Кнопка
    «🤝 Пригласить друга» должна лежать в menu='main'."""
    from bot import bot_content

    main_actions = [action for (menu, action, _t, _r, _p)
                    in bot_content.DEFAULT_BUTTONS if menu == "main"]
    assert "invite_friend" in main_actions


def test_main_menu_rows_have_no_lone_stretched_button():
    """Симметрия main-меню: в ряду 2–3 кнопки, НИКОГДА одна.

    Запрещена именно ОДИНОКАЯ кнопка в ряду: Telegram растягивает её на всю
    ширину, и меню выглядит сломанным (из-за этого правила invite_friend в
    своё время получил пару). Ряд из трёх допустим — именно так к
    «Баланс»/«Подписки» приживается «📖 Инструкция», которую бот v2
    дописывает синтетически (`bot_content.with_instruction_rows`), не уводя
    её на вторую страницу пагинации, где владелец её не видел."""
    from bot import bot_content

    rows: dict[int, list[str]] = {}
    for menu, action, _t, row, _p in bot_content.DEFAULT_BUTTONS:
        if menu != "main":
            continue
        rows.setdefault(row, []).append(action)
    for row_idx, actions in rows.items():
        assert 2 <= len(actions) <= 3, (
            f"row {row_idx} в main-меню имеет {len(actions)} кнопок, "
            f"ожидалось 2–3: {actions}"
        )


def test_inject_required_actions_adds_invite_when_missing():
    """БД возвращает main-меню без invite_friend (легаси-установка до
    миграции) → _inject_required_actions обязано добавить synth-строку.
    По задаче: рефералка должна быть В ЛЮБОМ СЛУЧАЕ."""
    from bot import bot_content

    btns = [
        {"action": "cabinet", "text": "👤 Личный кабинет", "row": 0,
         "position": 0, "kind": "action", "msg_key": None},
    ]
    result = bot_content._inject_required_actions("main", btns)
    actions = {b["action"] for b in result}
    assert "invite_friend" in actions
    invite = next(b for b in result if b["action"] == "invite_friend")
    assert invite["text"] == "🤝 Пригласить друга"


def test_inject_required_actions_is_idempotent():
    """Если invite_friend уже есть в списке (из БД) — не дублируем."""
    from bot import bot_content

    btns = [
        {"action": "invite_friend", "text": "custom-text-from-admin",
         "row": 3, "position": 0, "kind": "action", "msg_key": None},
    ]
    result = bot_content._inject_required_actions("main", btns)
    invite_count = sum(1 for b in result if b["action"] == "invite_friend")
    assert invite_count == 1
    # Уважаем кастомизацию админа — оставляем его текст.
    invite = next(b for b in result if b["action"] == "invite_friend")
    assert invite["text"] == "custom-text-from-admin"


def test_invite_intro_message_key_is_default_editable():
    """Мотивирующий текст «Пригласите друга…» должен лежать в
    DEFAULT_MESSAGES под ключом invite_friend_intro — иначе админка
    (`list_messages`) не покажет его в списке редактируемых сообщений
    и админ не сможет переписать текст под текущий PROMO_MODE."""
    from bot import bot_content

    assert "invite_friend_intro" in bot_content.DEFAULT_MESSAGES
    entry = bot_content.DEFAULT_MESSAGES["invite_friend_intro"]
    # placeholders поле — что покажется админу под textarea как
    # доступные переменные. Все три режима PROMO_MODE должны быть
    # представлены (иначе админ не будет знать что можно подставить).
    for var in ("{ref_url}", "{first_topup_bonus}", "{first_topup_threshold}",
                "{ref_percent}", "{first_device_bonus}"):
        assert var in entry["placeholders"], (
            f"плейсхолдер {var} должен быть перечислен в placeholders "
            f"для отображения в админке"
        )
    # ref_url — обязательный (без него текст рефералки бесполезен).
    assert "{ref_url}" in entry["text"]


def test_ref_self_not_allowed_message_key_default():
    """Юзер перешёл по своей же ссылке — UX-текст «не лучшая идея»
    редактируется через админку (ключ ref_self_not_allowed)."""
    from bot import bot_content

    assert "ref_self_not_allowed" in bot_content.DEFAULT_MESSAGES
    entry = bot_content.DEFAULT_MESSAGES["ref_self_not_allowed"]
    # Заглушка должна что-то содержать (не пустая) — иначе SELECT
    # из bot_messages вернёт "" и юзер увидит пустое сообщение.
    assert entry["text"].strip()


def test_ref_existing_user_only_new_message_key_default():
    """Существующий юзер по чужой валидной реф-ссылке — объяснение
    «программа только для новых» тоже редактируется через админку."""
    from bot import bot_content

    assert "ref_existing_user_only_new" in bot_content.DEFAULT_MESSAGES
    entry = bot_content.DEFAULT_MESSAGES["ref_existing_user_only_new"]
    assert entry["text"].strip()


def test_invite_share_message_key_is_default_editable():
    """Текст пересылки другу в t.me/share/url — отдельный ключ
    invite_friend_share. Тон другой (маркетинг для незнакомца), поэтому
    редактируется отдельно от invite_friend_intro."""
    from bot import bot_content

    assert "invite_friend_share" in bot_content.DEFAULT_MESSAGES
    entry = bot_content.DEFAULT_MESSAGES["invite_friend_share"]
    assert "{ref_url}" in entry["text"]


def test_inject_required_actions_skips_non_main_menus():
    """Не-main меню (help, about) не должны получать invite_friend —
    он бесполезен в этих контекстах."""
    from bot import bot_content

    btns = [
        {"action": "cabinet", "text": "👤", "row": 0, "position": 0,
         "kind": "action", "msg_key": None},
    ]
    for menu in ("help", "not_found", "about"):
        result = bot_content._inject_required_actions(menu, list(btns))
        actions = {b["action"] for b in result}
        assert "invite_friend" not in actions, (
            f"invite_friend не должна инжектиться в menu={menu}"
        )


# ─────────────── build_referral_url + ACTION_HANDLERS + BotCommand ───────────────


@_needs_bot
def test_build_referral_url_uses_user_short():
    """Есть user_short → в ссылку кладём именно его (не user_id)."""
    from bot import bot as bot_mod
    from core import config

    url = bot_mod.build_referral_url("A1B2C3D", user_id=42)
    assert url == config.REFERRAL_URL_TEMPLATE.format(user_short="A1B2C3D")
    assert "A1B2C3D" in url
    # Никакого утечки user_id
    assert "42" not in url


@_needs_bot
def test_build_referral_url_fallback_to_user_id_when_short_missing():
    """user_short=None → fallback на str(user_id). Тот же контракт что в
    api/web.py: `user.get("user_short") or str(user_id)`."""
    from bot import bot as bot_mod
    from core import config

    url = bot_mod.build_referral_url(None, user_id=42)
    assert url == config.REFERRAL_URL_TEMPLATE.format(user_short="42")


@_needs_bot
def test_build_referral_url_fallback_when_short_is_blank_string():
    """Пустая строка/пробелы тоже «нет user_short» — иначе URL получит
    хвост `?ref=` и рефералка сломается на резолве. Такое видели у части
    легаси-юзеров после compact_user_ids."""
    from bot import bot as bot_mod
    from core import config

    url = bot_mod.build_referral_url("   ", user_id=99)
    assert url == config.REFERRAL_URL_TEMPLATE.format(user_short="99")


@_needs_bot
def test_build_referral_url_matches_web_cabinet_contract():
    """Web-ЛК (api/web.py) собирает ссылку через
    `config.REFERRAL_URL_TEMPLATE.format(user_short=...)` — бот должен
    выдавать байт-в-байт то же самое."""
    from bot import bot as bot_mod
    from core import config

    expected = config.REFERRAL_URL_TEMPLATE.format(user_short="TESTVAL")
    assert bot_mod.build_referral_url("TESTVAL", user_id=1) == expected


@_needs_bot
def test_invite_friend_is_in_action_registry():
    """cmd:invite_friend в inline-кнопках должен резолвиться в act_invite_friend."""
    from bot import bot as bot_mod

    assert "invite_friend" in bot_mod.ACTION_HANDLERS
    assert bot_mod.ACTION_HANDLERS["invite_friend"] is bot_mod.act_invite_friend


@_needs_bot
def test_invite_command_in_system_menu():
    """Команда /invite должна быть в базовом наборе BotCommand — тогда
    Telegram покажет её в системном выпадающем меню команд."""
    import asyncio

    from bot import bot as bot_mod

    commands = asyncio.run(bot_mod._base_commands())
    invite = [c for c in commands if c.command == "invite"]
    assert len(invite) == 1, (
        f"ожидали ровно один BotCommand(command='invite'), нашли "
        f"{len(invite)}: {[c.command for c in commands]}"
    )
    assert "Пригласить" in invite[0].description


# ─── Реф-атрибуция окт-2026: cap кроме партнёров + сообщение для существующих ──
def test_referral_cap_applies_regular_vs_partner():
    """Дневной cap атрибуции действует для обычных юзеров и НЕ действует для
    партнёров (блогеров) — иначе их рефералы молча терялись по cap."""
    from stores.users_store import referral_cap_applies
    assert referral_cap_applies(False) is True
    assert referral_cap_applies(True) is False


def test_ref_attributed_existing_message_key_default():
    """Существующий юзер по чужой валидной реф-ссылке теперь атрибутируется —
    подтверждающее сообщение тоже редактируется через админку."""
    from bot import bot_content
    assert "ref_attributed_existing" in bot_content.DEFAULT_MESSAGES
    assert bot_content.DEFAULT_MESSAGES["ref_attributed_existing"]["text"].strip()
