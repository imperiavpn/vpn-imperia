"""Тесты эпика «Партнёрка блогеров» — чистые функции (CI без БД).

Растёт по милстоунам: M2 revshare-роутинг, далее откат/конвертация/вывод/маскировка.
"""
from __future__ import annotations

import pytest

from datetime import UTC, datetime, timedelta

from decimal import Decimal

from bot import bot_content
from core import config, rapira
from stores import (
    billing,
    bonus_lifecycle,
    device_service,
    partner_store,
    promo_store,
    trial_store,
    users_store,
)


# ── M2: куда идёт реф-revshare (10%) ──────────────────────────────────────────
def test_revshare_destination_partner_to_vault():
    """Партнёр (блогер) → выводимый сейф (partner_earnings), НЕ тратимый баланс."""
    assert users_store.revshare_destination(True) == "vault"


def test_revshare_destination_normal_to_balance():
    """Обычный пригласивший → тратимый balance_bonus (как раньше revshare)."""
    assert users_store.revshare_destination(False) == "balance"


# ── M3: откат accrual при возврате реферала ───────────────────────────────────
def test_only_pending_is_clawbackable():
    """Откат снимает только pending; converted (USDT) и voided — иммунны."""
    assert users_store.is_earning_clawbackable("pending") is True
    assert users_store.is_earning_clawbackable("converted") is False
    assert users_store.is_earning_clawbackable("voided") is False


# ── M4: конвертация RUB↔USDT (курс Rapira) ────────────────────────────────────
def test_rub_to_usdt_basic_and_floor():
    assert rapira.rub_to_usdt(90.0, 90.0) == 1.0
    # округление ВНИЗ до 6 знаков (не переплачиваем)
    assert rapira.rub_to_usdt(100.0, 90.0) == 1.111111        # 1.1111111… → floor
    assert rapira.rub_to_usdt(0.0, 90.0) == 0.0
    assert rapira.rub_to_usdt(100.0, 0.0) == 0.0              # защита от /0


def test_usdt_to_rub_basic_and_floor():
    assert rapira.usdt_to_rub(1.0, 90.0) == 90.0
    assert rapira.usdt_to_rub(0.5, 95.5) == 47.75
    assert rapira.usdt_to_rub(0.0, 90.0) == 0.0
    assert rapira.usdt_to_rub(1.0, 0.0) == 0.0


def test_extract_rate_from_array_and_wrapped():
    arr = [{"symbol": "BTC/RUB", "close": "5000000"},
           {"symbol": "USDT/RUB", "close": "92.5"}]
    assert rapira._extract_rate(arr, "USDT/RUB") == 92.5
    # обёртка {data:[...]} + символ с другим разделителем
    assert rapira._extract_rate({"data": arr}, "USDT_RUB") == 92.5
    # цена вне разумного коридора отбрасывается (мусорный парс)
    assert rapira._extract_rate([{"symbol": "USDT/RUB", "close": "0"}], "USDT/RUB") is None
    assert rapira._extract_rate([{"symbol": "X/Y", "close": "90"}], "USDT/RUB") is None


# ── M5: grant-free-days — стек бесплатных дней (пробный + промокод) ────────────
def test_stack_free_days_from_now_when_no_expiry():
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    assert device_service.stack_free_days(None, now, 3) == now + timedelta(days=3)


def test_stack_free_days_stacks_on_active_period():
    # активный триал (expires через 1д) + промокод(+3д) = стек до +4д от now
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    future = now + timedelta(days=1)
    assert device_service.stack_free_days(future, now, 3) == future + timedelta(days=3)


def test_stack_free_days_from_now_when_expired():
    # истёкший срок → считаем от now (не от прошлого)
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    past = now - timedelta(days=5)
    assert device_service.stack_free_days(past, now, 1) == now + timedelta(days=1)


# ── M6: 3-й бонус-режим (пробный доступ) ──────────────────────────────────────
def test_resolve_bonus_mode_explicit():
    """BONUS_MODE задан явно → используется как есть (регистр/пробелы игнор)."""
    assert config.resolve_bonus_mode("sub_trial", False) == "sub_trial"
    assert config.resolve_bonus_mode(" SUB_TRIAL ", False) == "sub_trial"
    assert config.resolve_bonus_mode("cpa", False) == "cpa"
    assert config.resolve_bonus_mode("revshare", True) == "revshare"


def test_resolve_bonus_mode_backcompat_from_promo():
    """Пусто/мусор → back-compat из старого PROMO_MODE (True=cpa, False=revshare)."""
    assert config.resolve_bonus_mode("", True) == "cpa"
    assert config.resolve_bonus_mode("", False) == "revshare"
    assert config.resolve_bonus_mode("bogus", True) == "cpa"
    assert config.resolve_bonus_mode(None, False) == "revshare"


def test_parse_since_formats():
    assert trial_store.parse_since("2026-09-15") == datetime(2026, 9, 15, tzinfo=UTC)
    assert trial_store.parse_since("2026-09-15 10:30") == datetime(2026, 9, 15, 10, 30, tzinfo=UTC)
    assert trial_store.parse_since("2026-09-15T10:30:00Z") == datetime(2026, 9, 15, 10, 30, tzinfo=UTC)
    assert trial_store.parse_since("") is None
    assert trial_store.parse_since(None) is None
    assert trial_store.parse_since("не дата") is None


def test_trial_button_hidden_outside_sub_trial():
    """Не sub_trial → кнопка не видна ни при каких created_at."""
    since = datetime(2026, 9, 1)
    ca = datetime(2026, 9, 10)
    assert trial_store.trial_button_visible("revshare", ca, since, False) is False
    assert trial_store.trial_button_visible("cpa", ca, since, False) is False


def test_trial_button_hidden_when_granted():
    """Уже получал триал → кнопка не видна (one-shot)."""
    since = datetime(2026, 9, 1)
    ca = datetime(2026, 9, 10)
    assert trial_store.trial_button_visible("sub_trial", ca, since, True) is False


def test_trial_button_since_gate():
    """Только зарегистрированные не раньше go-live (created_at >= since)."""
    since = datetime(2026, 9, 5)
    old = datetime(2026, 9, 1)   # пришёл ДО go-live → уже получил 100₽ → нет кнопки
    new = datetime(2026, 9, 10)  # пришёл ПОСЛЕ → видит кнопку
    assert trial_store.trial_button_visible("sub_trial", old, since, False) is False
    assert trial_store.trial_button_visible("sub_trial", new, since, False) is True
    assert trial_store.trial_button_visible("sub_trial", since, since, False) is True


def test_trial_button_off_when_since_unset():
    """Пусто since (go-live не задан) → кнопка выключена у всех (safety)."""
    ca = datetime(2026, 9, 10)
    assert trial_store.trial_button_visible("sub_trial", ca, None, False) is False


def test_trial_button_tz_aware_created_at():
    """created_at с tz (timestamptz) сравнивается корректно (приводим к naive-UTC)."""
    since = datetime(2026, 9, 5)
    aware = datetime(2026, 9, 10, tzinfo=UTC)
    assert trial_store.trial_button_visible("sub_trial", aware, since, False) is True


# ── M7: партнёрская вкладка — маскировка, комиссии, превью вывода ─────────────
def test_mask_middle_shows_first_and_last():
    # партнёр видит начало и конец имени
    assert partner_store.mask_name("Muhammad") == "M••••d"
    assert partner_store.mask_name("Ali") == "A•i"
    assert partner_store.mask_name("Ив") == "И•"       # 2 буквы — последнюю не открываем


def test_mask_name():
    # первая+последняя буква каждого слова, серединка «•»: «Иван»→«И••н», «Петров»→«П••••в»
    assert partner_store.mask_name("Иван Петров") == "И••н П••••в"
    assert partner_store.mask_name("") == "Пользователь"
    assert partner_store.mask_name("X") == "X"  # 1 символ не маскируем


def test_mask_email():
    assert partner_store.mask_email("username@gmail.com").endswith("e@gmail.com")
    assert partner_store.mask_email("username@gmail.com").startswith("u")
    assert "•" in partner_store.mask_email("username@gmail.com")
    assert partner_store.mask_email("ab@x.co") == "a•@x.co"
    assert partner_store.mask_email("") == ""
    # без '@' — трактуем как имя
    assert partner_store.mask_email("noat").startswith("n")


def test_mask_identity_prefers_email():
    assert partner_store.mask_identity("Иван", "user@x.com") == partner_store.mask_email("user@x.com")
    assert partner_store.mask_identity("Иван", None) == partner_store.mask_name("Иван")
    assert partner_store.mask_identity(None, None) == "Пользователь"


def test_network_commission_and_memo():
    comms = {"TON": 1.0, "BEP20": 1.0, "TRC20": 2.0, "ERC20": 2.0}
    assert partner_store.network_commission("ton", comms) == 1.0     # регистр игнор
    assert partner_store.network_commission("TRC20", comms) == 2.0
    assert partner_store.network_commission("SOL", comms) is None    # не поддержана
    assert partner_store.network_needs_memo("TON") is True
    assert partner_store.network_needs_memo("TRC20") is False


def test_withdraw_preview_no_minimum_net_gate():
    # 1.5 доступно, комиссия TON=1 → net=0.5 > 0 → ок (минимума нет)
    p = partner_store.withdraw_preview(1.5, 1.0, 1.5)
    assert p["ok"] is True and abs(p["net"] - 0.5) < 1e-9


def test_withdraw_preview_net_zero_blocked():
    # gross == commission → net=0 → нельзя (на руки ничего)
    p = partner_store.withdraw_preview(1.0, 1.0, 5.0)
    assert p["ok"] is False and p["net"] == 0.0


def test_withdraw_preview_over_available_blocked():
    p = partner_store.withdraw_preview(10.0, 1.0, 3.0)
    assert p["ok"] is False and "недостаточно" in p["reason"].lower()


def test_withdraw_preview_zero_amount():
    p = partner_store.withdraw_preview(0, 1.0, 5.0)
    assert p["ok"] is False


# ── M9: самообслуживание партнёрских промокодов (лимит) ───────────────────────
def test_can_create_code_under_limit():
    assert promo_store.can_create_code(0, 5) is True
    assert promo_store.can_create_code(4, 5) is True


def test_can_create_code_at_or_over_limit():
    assert promo_store.can_create_code(5, 5) is False
    assert promo_store.can_create_code(6, 5) is False


# ── Follow-up: бонусные тарифы + фиксы A/B + подарочные коды (kind=gift) ───────
def test_revshare_amount_rounding():
    assert users_store.revshare_amount(100.0, 10) == 10.0
    assert users_store.revshare_amount(33.33, 10) == 3.33   # 3.333 → округл. до копеек
    assert users_store.revshare_amount(0, 10) == 0.0


def test_partner_accrual_not_gated_by_mode():
    """Bug B: партнёрский сейф начисляется при ЛЮБОМ бонус-режиме (раньше cpa глотал)."""
    assert users_store.partner_accrual_gated_by_mode() is False


def test_bonus_conversion_target():
    """F6: конвертируем истёкшее бонус-устройство в приёмник (иначе None)."""
    from datetime import UTC, datetime, timedelta
    now = datetime(2026, 10, 16, 0, 0, tzinfo=UTC)
    past = now - timedelta(days=1)
    future = now + timedelta(days=1)
    assert billing.bonus_conversion_target(True, past, now, 5) == 5      # истёк + приёмник
    assert billing.bonus_conversion_target(True, future, now, 5) is None  # ещё активен
    assert billing.bonus_conversion_target(False, past, now, 5) is None   # не бонусное
    assert billing.bonus_conversion_target(True, past, now, None) is None  # нет приёмника
    assert billing.bonus_conversion_target(True, None, now, 5) is None     # нет срока


def test_bonus_convert_reset_expiry():
    """Конверсия: подневный приёмник → expires_at=None (подневной биллинг); месячный → now
    (sihabypass спишет за месяц / пауза)."""
    from datetime import datetime
    now = datetime(2026, 10, 16)
    assert billing.bonus_convert_reset_expiry("day", now) is None
    assert billing.bonus_convert_reset_expiry(None, now) is None
    assert billing.bonus_convert_reset_expiry("month", now) == now


# ── Follow-up 2: почасовой жизненный цикл бонус-устройства (sihabonus) ─────────
def test_parse_reminder_hours():
    assert bonus_lifecycle.parse_reminder_hours("12,4,1") == [12, 4, 1]
    assert bonus_lifecycle.parse_reminder_hours("1, 4 ,12") == [12, 4, 1]   # сорт desc
    assert bonus_lifecycle.parse_reminder_hours("") == [12, 4, 1]           # дефолт
    assert bonus_lifecycle.parse_reminder_hours("мусор") == [12, 4, 1]
    assert bonus_lifecycle.parse_reminder_hours("6") == [6]


def test_bonus_reminder_bucket():
    t = [12, 4, 1]
    assert bonus_lifecycle.bonus_reminder_bucket(13, t) is None    # ещё рано
    assert bonus_lifecycle.bonus_reminder_bucket(12, t) == "12h"
    assert bonus_lifecycle.bonus_reminder_bucket(11.5, t) == "12h"
    assert bonus_lifecycle.bonus_reminder_bucket(4, t) == "4h"
    assert bonus_lifecycle.bonus_reminder_bucket(3.5, t) == "4h"
    assert bonus_lifecycle.bonus_reminder_bucket(1, t) == "1h"
    assert bonus_lifecycle.bonus_reminder_bucket(0.5, t) == "1h"
    assert bonus_lifecycle.bonus_reminder_bucket(0, t) is None     # истёк
    assert bonus_lifecycle.bonus_reminder_bucket(-2, t) is None


def test_bonus_lifecycle_charge():
    assert bonus_lifecycle.bonus_lifecycle_charge(200, 300, True) == ("renew", Decimal("200"))
    assert bonus_lifecycle.bonus_lifecycle_charge(200, 100, True)[0] == "pause"   # мало денег
    assert bonus_lifecycle.bonus_lifecycle_charge(200, 300, False)[0] == "pause"  # снят автопродл
    assert bonus_lifecycle.bonus_lifecycle_charge(None, 300, True)[0] == "pause"  # нет цены


def test_reminder_underfunded():
    assert bonus_lifecycle.reminder_underfunded(200, 100, True) is True    # мало + автопродл
    assert bonus_lifecycle.reminder_underfunded(200, 300, True) is False   # денег хватает
    assert bonus_lifecycle.reminder_underfunded(200, 100, False) is False  # снят автопродл
    assert bonus_lifecycle.reminder_underfunded(None, 100, True) is False  # нет цены


def test_can_extend_bonus():
    """F5 (Bug A): продлить предлагаем только при наличии бонус-устройства."""
    assert device_service.can_extend_bonus([{"is_bonus": True}]) is True
    assert device_service.can_extend_bonus([{"is_bonus": False}, {"is_bonus": True}]) is True
    assert device_service.can_extend_bonus([{"is_bonus": False}]) is False
    assert device_service.can_extend_bonus([]) is False
    assert device_service.can_extend_bonus(None) is False


def test_gift_extend_expiry():
    """F9: продление подарочного устройства — max(текущий, until), не укорачиваем."""
    from datetime import datetime
    until = datetime(2026, 10, 16)
    earlier = datetime(2026, 10, 10)
    later = datetime(2026, 10, 20)
    assert device_service.gift_extend_expiry(earlier, until) == until  # раньше → до until
    assert device_service.gift_extend_expiry(later, until) == later    # дальше → оставляем
    assert device_service.gift_extend_expiry(None, until) == until     # нет срока → until


def test_gift_device_expiry_is_until_regardless_of_activation():
    """Feature E: устройство заканчивается в until независимо от даты активации
    (новое устройство моделируется gift_extend_expiry(None, until))."""
    from datetime import datetime
    until = datetime(2026, 10, 16)
    assert device_service.gift_extend_expiry(None, until) == until


def test_legacy_channel_bonus_eligible():
    """Переходный sub_trial: денежный бонус за подписку — только СТАРЫМ (до go-live),
    ещё не получившим. Новые (created_at>=since) не в счёт."""
    from datetime import datetime
    since = datetime(2026, 9, 16)
    old = datetime(2026, 9, 1)
    new = datetime(2026, 9, 20)
    assert trial_store.legacy_channel_bonus_eligible(old, since, False) is True
    assert trial_store.legacy_channel_bonus_eligible(new, since, False) is False   # новый
    assert trial_store.legacy_channel_bonus_eligible(old, since, True) is False    # уже получил
    assert trial_store.legacy_channel_bonus_eligible(old, None, False) is False    # go-live не задан
    assert trial_store.legacy_channel_bonus_eligible(None, since, False) is False


# ── Мод-режим бонус-оффера в приветствии (welcome) ────────────────────────────
def test_format_bonus_offer_line_cpa():
    """cpa (welcome_bonus_amount>0) → оффер с суммой, без хардкода числа."""
    out = bot_content.format_bonus_offer_line(100)
    assert "100" in out and "бонусных рублей" in out
    assert bot_content.format_bonus_offer_line(50).startswith("\n\n")


def test_format_bonus_offer_line_hidden_when_zero():
    """sub_trial/revshare (amount<=0) → пусто (оффер 100₽ не висит в приветствии)."""
    assert bot_content.format_bonus_offer_line(0) == ""
    assert bot_content.format_bonus_offer_line(-5) == ""
    assert bot_content.format_bonus_offer_line(None) == ""
    assert bot_content.format_bonus_offer_line("x") == ""


# ── referral_reward_line: вознаграждение рефералки следует за BONUS_MODE ───────
def _reward(mode):
    return bot_content.referral_reward_line(
        mode, first_device_bonus=50, first_topup_bonus=70,
        first_topup_threshold=200, ref_percent=10,
    )


def test_referral_reward_line_cpa():
    """cpa → только CPA за первое устройство друга (без topup/revshare)."""
    out = _reward("cpa")
    assert "50₽" in out and "первую подписку" in out
    # revshare-условия в cpa не показываем
    assert "%" not in out and "пополнит" not in out


def test_referral_reward_line_revshare():
    """revshare → CPA за первое пополнение + % с каждого пополнения."""
    out = _reward("revshare")
    assert "70₽" in out and "200₽" in out
    assert "10%" in out and "навсегда" in out
    # CPA-за-устройство здесь не при чём
    assert "первое устройство" not in out


def test_referral_reward_line_sub_trial_like_revshare():
    """sub_trial наследует revshare-модель вознаграждения приглашающего."""
    assert _reward("sub_trial") == _reward("revshare")


def test_referral_reward_line_unknown_mode_defaults_revshare():
    """Неизвестный/пустой режим → revshare (как resolve_bonus_mode)."""
    assert _reward("") == _reward("revshare")
    assert _reward("garbage") == _reward("revshare")
    assert _reward(None) == _reward("revshare")


def test_referral_reward_line_no_hardcoded_numbers():
    """Суммы берутся из аргументов (config), а не вшиты — другой набор чисел
    даёт другой текст."""
    other = bot_content.referral_reward_line(
        "revshare", first_device_bonus=99, first_topup_bonus=99,
        first_topup_threshold=999, ref_percent=25,
    )
    assert "99₽" in other and "999₽" in other and "25%" in other
    cpa = bot_content.referral_reward_line(
        "cpa", first_device_bonus=123, first_topup_bonus=0,
        first_topup_threshold=0, ref_percent=0,
    )
    assert "123₽" in cpa


# ── _message_view: честная карточка редактора bot_messages ────────────────────
_KNOWN_KEY = next(iter(bot_content.DEFAULT_MESSAGES))


def test_message_view_default_when_no_db_row():
    """Нет строки в БД → is_default, текст/подсказки из кода, не customized."""
    v = bot_content._message_view(_KNOWN_KEY, None)
    d = bot_content.DEFAULT_MESSAGES[_KNOWN_KEY]
    assert v["is_default"] and not v["customized"] and not v["orphan"]
    assert v["text"] == d["text"]
    assert v["placeholders"] == d["placeholders"]  # свежие из кода


def test_message_view_placeholders_always_from_code():
    """Даже если в БД устаревшие placeholders/title — отдаём свежие из кода
    (лечит дрейф снимка: напр. появление нового {ref_reward})."""
    stale = {"key": _KNOWN_KEY, "title": "СТАРЫЙ", "text": bot_content.DEFAULT_MESSAGES[_KNOWN_KEY]["text"], "placeholders": "{старое}"}
    v = bot_content._message_view(_KNOWN_KEY, stale)
    assert v["placeholders"] == bot_content.DEFAULT_MESSAGES[_KNOWN_KEY]["placeholders"]
    assert v["title"] == bot_content.DEFAULT_MESSAGES[_KNOWN_KEY]["title"]
    assert v["is_default"]  # текст совпал с дефолтом → не изменено


def test_message_view_customized_flag():
    """Текст в БД отличается от дефолта → customized, default_text доступен."""
    v = bot_content._message_view(_KNOWN_KEY, {"key": _KNOWN_KEY, "text": "мой правленый текст", "title": "x", "placeholders": ""})
    assert v["customized"] and not v["is_default"] and not v["orphan"]
    assert v["text"] == "мой правленый текст"
    assert v["default_text"] == bot_content.DEFAULT_MESSAGES[_KNOWN_KEY]["text"]


def test_message_view_orphan_key_not_in_code():
    """Ключ есть в БД, но не в коде → orphan (бот его не шлёт)."""
    v = bot_content._message_view("_ghost_key_", {"key": "_ghost_key_", "text": "t", "title": "T", "placeholders": ""})
    assert v["orphan"] and v["customized"] and not v["is_default"]
    assert v["default_text"] == ""


def test_invite_intro_exposes_ref_reward_placeholder():
    """Регресс: подсказка invite_friend_intro содержит {ref_reward} (мод-режим)."""
    v = bot_content._message_view("invite_friend_intro", None)
    assert "{ref_reward}" in v["placeholders"]
    assert "{ref_reward}" in v["text"]


# ── history_item: обогащённая строка истории для вкладок ЛК ────────────────────
def test_history_item_converted():
    """Converted-начисление: маскировка + даты начисления/конвертации + курс/USDT."""
    from datetime import datetime as _dt
    it = partner_store.history_item({
        "id": 42,
        "amount_rub": 200,
        "amount_usdt": Decimal("2.22"),
        "rate_rub_usdt": Decimal("90.09"),
        "state": "converted",
        "accrued_at": _dt(2026, 9, 16, 21, 18, tzinfo=UTC),
        "converted_at": _dt(2026, 9, 20, 4, 30, tzinfo=UTC),
        "ref_name": "Muhammad",
        "ref_email": None,
    })
    assert it["id"] == 42
    assert it["who"] == "M••••d"
    assert it["amount_rub"] == 200.0
    assert round(it["amount_usdt"], 2) == 2.22
    assert round(it["rate"], 2) == 90.09
    assert it["state"] == "converted"
    assert it["date"] == "2026-09-16T21:18:00+00:00"
    assert it["accrued_at"] == "2026-09-16T21:18:00+00:00"
    assert it["converted_at"] == "2026-09-20T04:30:00+00:00"


def test_history_item_pending_defaults():
    """Pending: converted_at пустой, usdt/курс = 0, пустое имя → «Пользователь»."""
    from datetime import datetime as _dt
    it = partner_store.history_item({
        "id": None,
        "amount_rub": Decimal("10.00"),
        "amount_usdt": None,
        "rate_rub_usdt": None,
        "state": "pending",
        "accrued_at": _dt(2026, 9, 16, 21, 18, tzinfo=UTC),
        "converted_at": None,
        "ref_name": "",
        "ref_email": "",
    })
    assert it["id"] == 0
    assert it["who"] == "Пользователь"
    assert it["amount_usdt"] == 0.0
    assert it["rate"] == 0.0
    assert it["converted_at"] is None
    assert it["state"] == "pending"
    assert it["earned_rub"] == 10.0        # без долга earned == amount


def test_history_item_earned_rub_gross_with_debt():
    """Боевой баг: начисление показывало net-после-долга (+50), а надо реальный
    заработок с реферала (+150). earned_rub = net (amount_rub) + ушедшее в долг
    (debt_offset). Именно это транзакция «Начислений»; в конвертацию уходит net."""
    it = partner_store.history_item({
        "id": 5, "amount_rub": 50.0, "debt_offset_rub": 100.0,
        "state": "pending", "ref_name": "X",
    })
    assert it["amount_rub"] == 50.0        # net — уходит в конвертацию
    assert it["debt_offset"] == 100.0      # ушло на погашение прошлого возврата
    assert it["earned_rub"] == 150.0       # реально заработано (показ в «Начислениях»)


# ── group_conversions: converted-начисления → операции автоконвертации ─────────
def test_group_conversions_groups_by_run():
    """Пачка одного прогона (один converted_at+курс) = одна операция с N трз;
    другой прогон — отдельная операция. Суммы агрегируются."""
    items = [
        {"id": 3, "who": "A", "amount_rub": 200.0, "amount_usdt": 2.22, "rate": 90.09,
         "state": "converted", "accrued_at": "16.09.2026 21:18",
         "converted_at": "20.09.2026 04:30", "date": "16.09.2026"},
        {"id": 2, "who": "B", "amount_rub": 10.0, "amount_usdt": 0.11, "rate": 90.09,
         "state": "converted", "accrued_at": "16.09.2026 20:00",
         "converted_at": "20.09.2026 04:30", "date": "16.09.2026"},
        {"id": 1, "who": "C", "amount_rub": 92.0, "amount_usdt": 1.02, "rate": 89.66,
         "state": "converted", "accrued_at": "12.09.2026 10:44",
         "converted_at": "15.09.2026 18:05", "date": "12.09.2026"},
    ]
    ops = partner_store.group_conversions(items)
    assert len(ops) == 2
    first = ops[0]                       # прогон 20.09 04:30, 2 транзакции
    assert first["count"] == 2
    assert first["converted_at"] == "20.09.2026 04:30"
    assert round(first["total_rub"], 2) == 210.0
    assert round(first["total_usdt"], 2) == 2.33
    assert [t["id"] for t in first["txns"]] == [3, 2]
    assert ops[1]["count"] == 1 and ops[1]["txns"][0]["id"] == 1


def test_group_conversions_ignores_non_converted():
    """pending/voided в операции конвертации не попадают."""
    items = [
        {"id": 5, "who": "A", "amount_rub": 50.0, "amount_usdt": 0.0, "rate": 0.0,
         "state": "pending", "accrued_at": "", "converted_at": "", "date": ""},
    ]
    assert partner_store.group_conversions(items) == []


# ── withdrawal_item: строка вкладки «Выводы» ──────────────────────────────────
def test_withdrawal_item_external():
    """amount_usdt хранит НЕТТО (на руки); gross = net + commission. Вычитать
    комиссию из amount_usdt ещё раз НЕЛЬЗЯ (боевой баг двойного вычитания: 1.4315
    показывалось как 0.9316). Здесь: на руки 5, комиссия 1 → с сейфа 6."""
    from datetime import datetime as _dt
    it = partner_store.withdrawal_item({
        "id": 7, "amount_usdt": Decimal("5"), "commission_usdt": Decimal("1"),
        "network": "ton", "address": "EQabc", "memo": "42", "state": "paid",
        "created_at": _dt(2026, 9, 18, 12, 0, tzinfo=UTC), "paid_at": _dt(2026, 9, 19, 9, 0, tzinfo=UTC),
        "admin_note": "ок",
    })
    assert it["kind"] == "external" and it["network"] == "TON"
    assert it["net_usdt"] == 5.0            # amount_usdt = на руки (НЕ вычитаем комиссию)
    assert it["commission_usdt"] == 1.0
    assert it["gross_usdt"] == 6.0          # списано с сейфа = net + commission
    assert it["address"] == "EQabc" and it["memo"] == "42"
    assert it["created_at"] == "2026-09-18T12:00:00+00:00" and it["paid_at"] == "2026-09-19T09:00:00+00:00"


def test_withdrawal_item_no_double_commission_regression():
    """Регресс боевого бага: вывод 1.931613 с сейфа, комиссия 0.5 → на руки 1.431613.
    create_withdrawal хранит amount_usdt=1.431613 (netto). Дисплей НЕ должен вычитать
    0.5 ещё раз (иначе 0.931613, что и видел юзер)."""
    it = partner_store.withdrawal_item({
        "id": 96, "amount_usdt": Decimal("1.431613"), "commission_usdt": Decimal("0.5"),
        "network": "TON", "address": "UQ...", "state": "requested",
    })
    assert it["net_usdt"] == pytest.approx(1.431613)      # на руки — как в админке
    assert it["gross_usdt"] == pytest.approx(1.931613)    # списано с сейфа


def test_withdrawal_item_internal_hides_address():
    from datetime import datetime as _dt
    it = partner_store.withdrawal_item({
        "id": 8, "amount_usdt": Decimal("3"), "commission_usdt": 0,
        "network": "internal", "address": "ЛК", "memo": None, "state": "paid",
        "created_at": _dt(2026, 9, 18, 12, 0, tzinfo=UTC), "paid_at": _dt(2026, 9, 18, 12, 0, tzinfo=UTC),
        "admin_note": "перевод в ЛК: +260.00₽",
    })
    assert it["kind"] == "internal" and it["network"] == "Перевод в ЛК"
    assert it["address"] == ""           # internal-адрес не показываем
    assert it["net_usdt"] == 3.0


# ── received_from_state_sums: «получено с рефералов» чистыми (с учётом возвратов) ──
def test_received_from_state_sums_screen_case():
    """Боевой кейс (скрин): converted 270 (150+100+10+10) − возврат 100; серое
    voided +200 («начисление возвращено рефералом») НЕ считаем → 170 (а не 370)."""
    rows = [
        {"state": "converted", "gross": 270.0, "raw": 270.0},
        {"state": "refund", "gross": -100.0, "raw": -100.0},
        {"state": "voided", "gross": 200.0, "raw": 200.0},
    ]
    assert partner_store.received_from_state_sums(rows) == 170.0


def test_received_from_state_sums_excludes_legacy_voided_and_caps():
    # легаси-серое voided (без парной −строки) → не считаем → 0
    assert partner_store.received_from_state_sums(
        [{"state": "voided", "gross": 200.0, "raw": 200.0}]) == 0.0
    # возвратов больше прихода → физически не в минус, cap 0
    assert partner_store.received_from_state_sums(
        [{"state": "pending", "gross": 50.0, "raw": 50.0},
         {"state": "refund", "gross": -100.0, "raw": -100.0}]) == 0.0


def test_received_from_state_sums_new_refund_pair_nets_zero():
    """Новое серое refunded (+) гасится своим парным refund (−) → нетто 0 (НЕ двоим:
    иначе будущий возврат pending-начисления вычелся бы дважды)."""
    rows = [
        {"state": "converted", "gross": 100.0, "raw": 100.0},   # валидный приход
        {"state": "refunded", "gross": 50.0, "raw": 50.0},      # серое (новое)
        {"state": "refund", "gross": -50.0, "raw": -50.0},      # его парный возврат
    ]
    assert partner_store.received_from_state_sums(rows) == 100.0


def test_received_from_state_sums_gross_includes_debt_offset():
    # приходные берём gross (net + debt_offset) — реальный заработок с реферала
    assert partner_store.received_from_state_sums(
        [{"state": "converted", "gross": 150.0, "raw": 50.0}]) == 150.0


# ── apply_partner_debt: гашение скрытого долга партнёра из нового начисления ───
def test_apply_partner_debt_partial():
    # долг 10, новое начисление 20 → партнёру 10, долг погашен
    p = users_store.apply_partner_debt(20.0, 10.0)
    assert p["net"] == 10.0 and p["consumed"] == 10.0 and p["remaining_debt"] == 0.0


def test_apply_partner_debt_eats_all():
    # долг 30, начисление 20 → партнёру 0, долг остался 10
    p = users_store.apply_partner_debt(20.0, 30.0)
    assert p["net"] == 0.0 and p["consumed"] == 20.0 and p["remaining_debt"] == 10.0


def test_apply_partner_debt_no_debt():
    p = users_store.apply_partner_debt(15.0, 0.0)
    assert p["net"] == 15.0 and p["consumed"] == 0.0 and p["remaining_debt"] == 0.0


# ── search_prefix: поиск по префиксу в админ-панели ───────────────────────────
def test_search_prefix_basic():
    assert users_store.search_prefix("siha") == "siha%"
    assert users_store.search_prefix("  Ali ") == "Ali%"
    assert users_store.search_prefix("") == ""
    assert users_store.search_prefix("   ") == ""


def test_analytics_exclude_sql_alias_and_bare():
    # A.2: фрагмент фильтра «вне статистики» для запросов с JOIN users
    assert (users_store.analytics_exclude_sql("u")
            == "COALESCE(u.excluded_from_analytics, FALSE) = FALSE")
    assert (users_store.analytics_exclude_sql("")
            == "COALESCE(excluded_from_analytics, FALSE) = FALSE")


def test_analytics_exclude_subquery():
    # A.2: для запросов БЕЗ JOIN users (payments/transactions/snapshots) — НЕ-коррелир.
    # NOT IN (коррелированный NOT EXISTS с голым user_id самосвязывался → резал всё).
    assert users_store.analytics_exclude_subquery("p.user_id") == (
        "p.user_id NOT IN (SELECT user_id FROM users WHERE excluded_from_analytics = TRUE)")
    assert users_store.analytics_exclude_subquery().startswith(
        "user_id NOT IN (SELECT user_id FROM users WHERE excluded_from_analytics = TRUE)")


def test_split_charge_main_first():
    # A.1: расход — сначала основной, потом бонусный (тест=бой: charge_balance зовёт эту же)
    assert users_store.split_charge(100, 200, 50) == (100.0, 0.0)   # хватает основного
    assert users_store.split_charge(100, 30, 200) == (30.0, 70.0)   # остаток с бонуса
    assert users_store.split_charge(100, 30, 20) == (30.0, 20.0)    # не хватает обоих (недобор)
    assert users_store.split_charge(50, 0, 100) == (0.0, 50.0)      # нет основного → всё бонус


def test_monthly_switch_blocked_gate():
    # Смена тарифа НА месячный: разрешаем только с подневного (daily→month).
    from stores import prorate
    assert prorate.monthly_switch_blocked("day", "month") is None      # daily→month — ок
    assert prorate.monthly_switch_blocked("month", "month")            # month→month — запрет (текст)
    assert prorate.monthly_switch_blocked("day", "day") is None        # цель не месячная — не гейтим
    assert prorate.monthly_switch_blocked("month", "day") is None      # цель не месячная — не гейтим


def test_search_prefix_escapes_like_specials():
    # спецсимволы LIKE экранируются, чтобы не стать шаблоном
    assert users_store.search_prefix("50%") == "50\\%%"
    assert users_store.search_prefix("a_b") == "a\\_b%"
    assert users_store.search_prefix("c\\d") == "c\\\\d%"


def test_group_conversions_gross_vs_net_with_debt():
    """Если часть начисления ушла на долг (debt_offset), конвертация показывает
    gross (пришло) и net (сконвертировано): пришло 20, конвертировано 10."""
    items = [
        {"id": 9, "who": "A", "amount_rub": 10.0, "amount_usdt": 0.11, "rate": 90.0,
         "state": "converted", "debt_offset": 10.0, "accrued_at": "20.09.2026 10:00",
         "converted_at": "23.09.2026 04:30", "date": "20.09.2026"},
    ]
    ops = partner_store.group_conversions(items)
    assert len(ops) == 1
    assert ops[0]["total_gross_rub"] == 20.0   # 10 net + 10 в долг
    assert ops[0]["total_rub"] == 10.0         # сконвертировано только net
    assert ops[0]["txns"][0]["gross_rub"] == 20.0
    assert ops[0]["txns"][0]["amount_rub"] == 10.0
