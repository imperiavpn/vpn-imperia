"""Тесты nudge-механики (workers/notify_nudges.py) и спам-фикса
`balance_stopped` (workers/notify_balance.py) — без обращения к БД/TG.

Покрываем главное: определение 14-дневного слота (ref_key), выбор ветки
has_balance vs no_balance по порогу min_price, генерация ref_key для
`balance_stopped` из subscription_stopped_at (спам-фикс), рендер текстов
шаблонов (плейсхолдеры не должны падать)."""
from __future__ import annotations

from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, patch

import pytest

from workers import notify_balance, notify_nudges
from stores import notifications

pytestmark = pytest.mark.usefixtures("default_bot_messages")


# ═════════ Спам-фикс balance_stopped: ref_key из stopped_at ═════════


def test_ref_key_for_days_gt_zero_uses_today():
    # 7/3/1 — обычные пороги, ref_key = today
    today = "2026-08-27"
    stopped_at = datetime(2026, 8, 20, tzinfo=UTC)
    assert notify_balance._ref_key_for(7, today, stopped_at) == today
    assert notify_balance._ref_key_for(3, today, stopped_at) == today
    assert notify_balance._ref_key_for(1, today, stopped_at) == today


def test_ref_key_for_stopped_uses_stopped_at_date():
    # days == 0: ref_key = дата стопа → один пуш на весь период стопа
    stopped_at = datetime(2026, 8, 20, 15, 30, tzinfo=UTC)
    assert notify_balance._ref_key_for(0, "2026-08-27", stopped_at) == \
        "stopped-2026-08-20"


def test_ref_key_for_stopped_fallback_when_no_timestamp():
    # legacy юзеры без subscription_stopped_at (NULL) → fallback на today
    # (при следующем списании флаг проставится, cadence нормализуется)
    assert notify_balance._ref_key_for(0, "2026-08-27", None) == "2026-08-27"


def test_ref_key_stability_across_days():
    # Ключевой инвариант спам-фикса: пока stopped_at не меняется, ref_key
    # тот же весь период → notification_log дедупит повторы
    stopped_at = datetime(2026, 8, 20, tzinfo=UTC)
    key1 = notify_balance._ref_key_for(0, "2026-08-27", stopped_at)
    key2 = notify_balance._ref_key_for(0, "2026-08-28", stopped_at)
    key3 = notify_balance._ref_key_for(0, "2026-09-05", stopped_at)
    assert key1 == key2 == key3      # три дня подряд — одинаковый ключ
    # После пополнения и повторной остановки — новая дата, новый ключ
    new_stopped = datetime(2026, 10, 1, tzinfo=UTC)
    key4 = notify_balance._ref_key_for(0, "2026-10-01", new_stopped)
    assert key4 != key1


# ═════════ Nudge cadence: 14-дневные слоты ═════════


@pytest.mark.parametrize("day,expected_fortnight", [
    (date(2026, 1, 1), 0),        # day_of_year=1
    (date(2026, 1, 14), 0),       # day_of_year=14 → всё ещё слот 0
    (date(2026, 1, 15), 1),       # day_of_year=15 → слот 1
    (date(2026, 1, 28), 1),
    (date(2026, 1, 29), 2),
    (date(2026, 12, 31), 26),     # day_of_year=365, (365-1)//14 = 26
])
def test_fortnight_ref_key_slots(day, expected_fortnight):
    key = notify_nudges._fortnight_ref_key(day)
    assert key.startswith(f"nudge-{day.year}-f")
    assert key == f"nudge-{day.year}-f{expected_fortnight:02d}"


def test_fortnight_boundary_transition():
    # слоты привязаны к началу года: 1-14 января = f00, 15-28 = f01, …
    # проверяем что все дни ВНУТРИ одного слота дают один ключ, а первый
    # день следующего — другой (14-дневная cadence гарантирована).
    slot_start = date(2026, 1, 1)                 # f00 начинается
    slot_end = date(2026, 1, 14)                  # f00 заканчивается
    next_slot_start = date(2026, 1, 15)           # f01 начинается
    assert notify_nudges._fortnight_ref_key(slot_start) == \
        notify_nudges._fortnight_ref_key(slot_end)
    assert notify_nudges._fortnight_ref_key(slot_start) != \
        notify_nudges._fortnight_ref_key(next_slot_start)


# ═════════ Дефолтные шаблоны: рендер без падения ═════════


def _fake_config(monkeypatch):
    # Нудж-тесты проверяют ЛЕГАСИ-раскладку кнопки пополнения (bal:topupset);
    # PAY_SITE_ONLY_ENABLED деф. True (site-only ветку проверяет test_notify_topup_kb).
    monkeypatch.setattr(notifications.config, "PAY_SITE_ONLY_ENABLED", False)
    monkeypatch.setattr(notifications.config, "CABINET_BASE_URL",
                        "https://sihavpn.site")
    monkeypatch.setattr(notifications.config, "REFERRAL_FIRST_TOPUP_BONUS_RUB",
                        50.0)
    monkeypatch.setattr(notifications.config, "REFERRAL_REVSHARE_PERCENT", 3.0)


@pytest.mark.asyncio
async def test_notify_nudge_has_balance_renders(monkeypatch):
    _fake_config(monkeypatch)
    # мокаем notify_user — интересен только рендер плейсхолдеров, не отправка
    fake = AsyncMock(return_value={"status": "ok", "channel": "tg", "error": ""})
    with patch.object(notifications, "notify_user", fake):
        # bot_content недоступен в тестах — fallback на константу
        res = await notifications.notify_nudge_has_balance(
            user_id=1, balance=100.0, min_price=5.0, ref_key="nudge-2026-f17",
        )
    assert res["status"] == "ok"
    call_kwargs = fake.await_args.kwargs
    tg = call_kwargs["tg_text"]
    assert "100" in tg                      # balance
    assert "20 дней" in tg                  # 100 // 5 = 20
    assert "5₽/день" in tg
    assert "sihavpn.site" not in tg          # ссылка убрана из тела уведомления
    assert call_kwargs["ref_key"] == "nudge-2026-f17"
    assert call_kwargs["category"] == "promo"


@pytest.mark.asyncio
async def test_notify_nudge_no_balance_dynamic_referral(monkeypatch):
    _fake_config(monkeypatch)
    fake = AsyncMock(return_value={"status": "ok", "channel": "tg", "error": ""})
    with patch.object(notifications, "notify_user", fake):
        await notifications.notify_nudge_no_balance(
            user_id=2, ref_key="nudge-2026-f17",
        )
    tg = fake.await_args.kwargs["tg_text"]
    # Динамические значения из config: 50₽ бонус + 3% revshare
    assert "50₽" in tg
    assert "3%" in tg
    assert "sihavpn.site" not in tg          # ссылка убрана из тела уведомления


@pytest.mark.asyncio
async def test_notify_nudge_stopped_renders(monkeypatch):
    _fake_config(monkeypatch)
    fake = AsyncMock(return_value={"status": "ok", "channel": "tg", "error": ""})
    with patch.object(notifications, "notify_user", fake):
        await notifications.notify_nudge_stopped(
            user_id=3, n_devices=5, daily_cost=15.5, ref_key="nudge-2026-f17",
        )
    tg = fake.await_args.kwargs["tg_text"]
    assert "5 подписок" in tg
    assert "15.5₽/день" in tg
    assert "автоматически" in tg          # ключевой message: не перекачивать конфиг


# ═════════ notify_balance: balance-пуш только юзерам с устройствами ═════════


@pytest.mark.parametrize("n_devices,expected", [
    (0, False),      # нет устройств → останавливать нечего, стоп-пуш НЕ шлём
    (1, True),
    (4, True),
])
def test_eligible_for_balance_notify(n_devices, expected):
    assert notify_balance._eligible_for_balance_notify(n_devices) is expected


# ═════════ Device-less nudge: inline-кнопки (пополнить / добавить) ═════════


@pytest.mark.asyncio
async def test_nudge_has_balance_has_add_device_button(monkeypatch):
    # есть баланс, нет устройств → «Добавь устройство» + кнопка dev:add
    _fake_config(monkeypatch)
    fake = AsyncMock(return_value={"status": "ok", "channel": "tg", "error": ""})
    with patch.object(notifications, "notify_user", fake):
        await notifications.notify_nudge_has_balance(
            user_id=1, balance=100.0, min_price=5.0, ref_key="k",
        )
    kb = fake.await_args.kwargs["tg_reply_markup"]
    buttons = [b for row in kb["inline_keyboard"] for b in row]
    assert any(b.get("callback_data") == "dev:add" for b in buttons)


@pytest.mark.asyncio
async def test_nudge_no_balance_min_price_and_topup_button(monkeypatch):
    # нет баланса, нет устройств → «нужно от X₽» + кнопка «Пополнить» + реф-питч
    _fake_config(monkeypatch)
    fake = AsyncMock(return_value={"status": "ok", "channel": "tg", "error": ""})
    with patch.object(notifications, "notify_user", fake):
        await notifications.notify_nudge_no_balance(
            user_id=2, ref_key="k", min_price=16.65,
        )
    kwargs = fake.await_args.kwargs
    assert "16.65" in kwargs["tg_text"]                  # минимальный баланс
    assert "друг" in kwargs["tg_text"].lower()           # реф-путь остался
    kb = kwargs["tg_reply_markup"]
    buttons = [b for row in kb["inline_keyboard"] for b in row]
    assert any(str(b.get("callback_data", "")).startswith("bal:topupset")
               for b in buttons)


@pytest.mark.asyncio
async def test_balance_stopped_no_site_link_but_topup_button(monkeypatch):
    # Скрин юзера: «Подписка остановлена» больше НЕ содержит вставку sihavpn.site
    # в теле — действие идёт через inline-кнопку «Пополнить».
    _fake_config(monkeypatch)
    fake = AsyncMock(return_value={"status": "ok", "channel": "tg", "error": ""})
    with patch.object(notifications, "notify_personal", fake):
        await notifications.notify_balance_low(
            user_id=1, days_left=0, balance=0.0, daily_cost=3.33,
            ref_date="2026-09-02",
        )
    kwargs = fake.await_args.kwargs
    assert "sihavpn.site" not in kwargs["tg_text"]
    kb = kwargs["tg_reply_markup"]
    buttons = [b for row in kb["inline_keyboard"] for b in row]
    assert any(str(b.get("callback_data", "")).startswith("bal:topupset")
               for b in buttons)


# ── Почта: только важное (правило владельца, дек-2026) ───────────────────

def test_promo_email_allowed_only_transactional_by_default():
    """Нуджи/напоминания письмом НЕ уходят, пока владелец сам не включит флаг.

    На почту идёт только важное — чек о пополнении и коды входа
    (`transactional`). Всё остальное помечено `promo` и живёт в Telegram.
    """
    from stores.notifications import promo_email_allowed
    # Важное — письмом всегда, независимо от флага.
    assert promo_email_allowed("transactional", False) is True
    assert promo_email_allowed("transactional", True) is True
    # Промо — только когда флаг включён руками.
    assert promo_email_allowed("promo", False) is False
    assert promo_email_allowed("promo", True) is True
    # Неизвестная категория = promo (молчим, а не шлём на всякий случай).
    assert promo_email_allowed("", False) is False
    assert promo_email_allowed("whatever", False) is False


def test_promo_email_default_is_off():
    """Дефолт конфига — выключено: без правки business_settings писем-нуджей нет."""
    import re
    from pathlib import Path
    src = Path(__file__).resolve().parent.parent.joinpath("core", "config.py").read_text()
    line = next(ln for ln in src.splitlines() if '"ENABLE_PROMO_EMAILS":' in ln)
    assert re.search(r'_env_bool\("ENABLE_PROMO_EMAILS",\s*False\)', line), line


def test_delivery_plan_matches_owner_rule():
    """Правило владельца: ЛК всегда, TG если привязан, почта — только важное
    (или всё, когда включена рассылка)."""
    from stores.notifications import delivery_plan

    def plan(**kw):
        base = dict(has_tg=False, tg_blocked=False, has_email=False,
                    category="promo", promo_emails=False,
                    has_tg_text=True, has_email_body=True)
        base.update(kw)
        return delivery_plan(**base)

    # Есть ТГ, нет почты → ТГ + ЛК.
    assert plan(has_tg=True) == {"inapp", "tg"}
    # Нет ТГ, есть почта: промо — только ЛК; важное — ЛК + почта.
    assert plan(has_email=True) == {"inapp"}
    assert plan(has_email=True, category="transactional") == {"inapp", "email"}
    # Есть и ТГ, и почта: важное дублируется на почту ПРИ ЖИВОМ боте.
    assert plan(has_tg=True, has_email=True,
                category="transactional") == {"inapp", "tg", "email"}
    assert plan(has_tg=True, has_email=True) == {"inapp", "tg"}
    # Включена рассылка → промо дублируется и на почту.
    assert plan(has_tg=True, has_email=True,
                promo_emails=True) == {"inapp", "tg", "email"}
    # Бот заблокирован → ТГ отпадает, ЛК остаётся (промо письмом НЕ уходит).
    assert plan(has_tg=True, tg_blocked=True, has_email=True) == {"inapp"}
    # Нет каналов вовсе — колокольчик всё равно положим.
    assert plan() == {"inapp"}
    # Нечего слать в канал — он не выбирается.
    assert plan(has_tg=True, has_tg_text=False) == {"inapp"}
    assert plan(has_email=True, category="transactional",
                has_email_body=False) == {"inapp"}


def test_inapp_content_strips_html_and_splits_title():
    """Карточка ЛК: заголовок = тема письма либо первая строка пуша, без HTML."""
    from stores.notifications import inapp_content
    t, b = inapp_content("<b>Платёж получен</b>\n\nСумма: <b>200₽</b>")
    assert t == "Платёж получен"
    assert b == "Сумма: 200₽"
    # Email-поля важнее собранных из пуша.
    t, b = inapp_content("<b>что-то</b>", "SihaVPN: пополнение", "Зачислено 200₽")
    assert (t, b) == ("SihaVPN: пополнение", "Зачислено 200₽")
    # Одна строка — она же и тело (пустая карточка бесполезна).
    assert inapp_content("<b>Только заголовок</b>") == ("Только заголовок",
                                                        "Только заголовок")
    assert inapp_content("") == ("", "")
    assert inapp_content("&lt;тег&gt; и ссылка <a href='x'>тут</a>")[0] == "<тег> и ссылка тут"


def test_notify_user_keeps_inapp_out_of_notify_personal():
    """Страж: колокольчик заводит ОДИН владелец — иначе карточка задвоится."""
    from pathlib import Path
    src = Path(__file__).resolve().parent.parent.joinpath(
        "stores", "notifications.py").read_text()
    i = src.index("async def notify_personal(")
    body = src[i:i + 4000]
    assert "inapp=False," in body
