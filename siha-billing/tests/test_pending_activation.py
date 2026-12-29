"""Неактивированная подписка: напоминания 1/3/7 дней и авто-удаление на 9-й.

Боевой повод (ноя-2026): 11 подписок (8 — «Приветственный бонус») созданы 25–46 дней
назад и ни разу не запрашивали конфиг. Денег мы не берём (биллинг пропускает pending),
но клиент не получил того, за чем пришёл, а запись висит включённой на всех нодах.
Решения — чистые (`stores/activation`), кнопки — чистая `notifications`. Тест = бой.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from stores import activation, hwid_connections, notifications


# ────────────── разбор дней из конфига ──────────────
@pytest.mark.parametrize("raw,want", [
    ("1,3,7", [1, 3, 7]),
    ("7,3,1", [1, 3, 7]),            # порядок нормализуем
    (" 1 , 3 ,, 7 ", [1, 3, 7]),
    ("3", [3]),
    ("1,1,3", [1, 3]),               # дубли схлопываем
    ("", [1, 3, 7]),                 # пусто → дефолт
    (None, [1, 3, 7]),
    ("мусор", [1, 3, 7]),
    ("0,-2,5", [5]),                 # неположительные отбрасываем
])
def test_parse_nudge_days(raw, want):
    assert activation.parse_nudge_days(raw) == want


# ────────────── возраст в полных сутках ──────────────
def test_pending_age_days():
    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    assert activation.pending_age_days(now - timedelta(hours=23), now) == 0
    assert activation.pending_age_days(now - timedelta(hours=25), now) == 1
    assert activation.pending_age_days(now - timedelta(days=9, hours=1), now) == 9
    assert activation.pending_age_days(now + timedelta(days=1), now) == 0   # будущее
    assert activation.pending_age_days(None, now) == 0


def test_pending_age_days_naive_and_aware_mix():
    """created_at из БД бывает без таймзоны — не падаем."""
    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    naive = datetime(2026, 11, 25, 12, 0)
    assert activation.pending_age_days(naive, now) == 3


# ────────────── что делаем сегодня ──────────────
DAYS = (1, 3, 7)


@pytest.mark.parametrize("age,want", [
    (0,  ""),                 # день создания — молчим
    (1,  "nudge:1"),
    (2,  "nudge:1"),          # окно держится до следующего этапа (дедуп по ref_key)
    (3,  "nudge:3"),
    (6,  "nudge:3"),
    (7,  "nudge:7"),
    (8,  "nudge:7"),
    (9,  "delete"),           # 9-й день — удаляем, а не напоминаем
    (40, "delete"),
])
def test_pending_action(age, want):
    assert activation.pending_action(age, nudge_days=DAYS, delete_days=9) == want


def test_delete_beats_nudge_even_if_stage_reached():
    """Главное свойство: на дне удаления не шлём «активируйте» — удаляем."""
    assert activation.pending_action(9, nudge_days=(1, 3, 7, 9), delete_days=9) == "delete"


def test_delete_can_be_disabled():
    assert activation.pending_action(40, nudge_days=DAYS, delete_days=0) == "nudge:7"
    assert activation.pending_action(40, nudge_days=DAYS, delete_days=None) == "nudge:7"


@pytest.mark.parametrize("bad", ["", None, "x", -5])
def test_pending_action_garbage_is_silent(bad):
    assert activation.pending_action(bad, nudge_days=DAYS, delete_days=9) == ""


def test_pending_ref_key_stable_per_stage_and_device():
    assert activation.pending_ref_key(3, "AD2A") == "pending-3-AD2A"
    assert activation.pending_ref_key(3, "AD2A") != activation.pending_ref_key(7, "AD2A")
    assert activation.pending_ref_key(1, "AD2A") != activation.pending_ref_key(1, "C8E8")


# ────────────── кнопки под напоминанием ──────────────
def test_keyboard_activate_opens_standard_app_picker():
    """«Активировать» ведёт в ШТАТНЫЙ экран выбора приложения (`dev:qr:`) —
    нового обработчика в боте не заводим."""
    kb = notifications.pending_activation_keyboard("abc123", "https://t.me/siha_support")
    first = kb["inline_keyboard"][0][0]
    assert first["callback_data"] == "dev:qr:abc123"
    assert "Активировать" in first["text"]


def test_keyboard_support_button_present_and_safe():
    kb = notifications.pending_activation_keyboard("abc123", "https://t.me/siha_support")
    assert kb["inline_keyboard"][1][0]["url"] == "https://t.me/siha_support"
    # Пустой/мусорный URL кнопку не создаёт: BUTTON_URL_INVALID уронил бы сообщение
    for bad in ("", "   ", "siha_support", "javascript:alert(1)"):
        kb2 = notifications.pending_activation_keyboard("abc123", bad)
        assert len(kb2["inline_keyboard"]) == 1


# ────────────── предохранитель к тумблеру удаления ──────────────
# Тумблер живёт в Админка → Файлы (просьба владельца), поэтому цена ошибочного
# включения ограничена потолком за прогон: раз в сутки максимум N, а не «все сразу».
@pytest.mark.parametrize("done,cap,want", [
    (0, 20, True),
    (19, 20, True),
    (20, 20, False),        # потолок исчерпан
    (100, 20, False),
    (0, 0, True),           # 0 → без лимита
    (999, 0, True),
    (0, -5, True),
    (0, None, True),
    ("x", 20, True),        # мусор не должен блокировать работу
])
def test_delete_allowed(done, cap, want):
    assert activation.delete_allowed(done, cap) is want


# ──────── ЧАСОВАЯ дорожка напоминаний (бот v2): 2 / 12 / 24 ч ────────
# Человек ставит приложение в тот же вечер, а не «через день» — первое
# напоминание должно прийти, пока он помнит, зачем оформлял подписку.
@pytest.mark.parametrize("raw,want", [
    (None, [2, 12, 24]),
    ("", [2, 12, 24]),
    ("2,12,24", [2, 12, 24]),
    ("24, 2 ,12", [2, 12, 24]),
    ("3,3,1", [1, 3]),
    ("0,-4,abc", [2, 12, 24]),      # мусор → дефолт
])
def test_parse_nudge_hours(raw, want):
    assert activation.parse_nudge_hours(raw) == want


def test_pending_age_hours():
    from datetime import datetime, timedelta
    now = datetime(2026, 12, 5, 12, 0)
    assert activation.pending_age_hours(now, now) == 0
    assert activation.pending_age_hours(now - timedelta(minutes=119), now) == 1
    assert activation.pending_age_hours(now - timedelta(hours=26), now) == 26
    assert activation.pending_age_hours(now + timedelta(hours=5), now) == 0   # будущее
    assert activation.pending_age_hours(None, now) == 0


@pytest.mark.parametrize("age,want", [
    (0, 0), (1, 0),           # рано
    (2, 2), (11, 2),
    (12, 12), (23, 12),
    (24, 24), (47, 24),       # после последнего окна — ещё в grace
    (48, 24),
    (49, 0),                  # grace истёк: дорожка закрыта, не дёргаем дедуп
])
def test_pending_hour_stage(age, want):
    assert activation.pending_hour_stage(age, (2, 12, 24)) == want


def test_pending_hour_stage_failsoft():
    assert activation.pending_hour_stage("x", (2, 12)) == 0
    assert activation.pending_hour_stage(-5, (2, 12)) == 0
    assert activation.pending_hour_stage(100, ()) == 0
    # grace=0 → ровно последнее окно и ни часом больше
    assert activation.pending_hour_stage(24, (2, 12, 24), grace_hours=0) == 24
    assert activation.pending_hour_stage(25, (2, 12, 24), grace_hours=0) == 0


def test_pending_ref_key_tracks_do_not_collide():
    """Дневная и часовая дорожки дедупятся отдельно, дневной формат — прежний."""
    assert activation.pending_ref_key(1, "ABC12") == "pending-1-ABC12"
    assert activation.pending_ref_key(2, "ABC12", "h") == "pending-2h-ABC12"
    assert activation.pending_ref_key(2, "ABC12") != activation.pending_ref_key(2, "ABC12", "h")


@pytest.mark.parametrize("hours,want", [
    (0, "0 часов"), (1, "1 час"), (2, "2 часа"), (5, "5 часов"),
    (12, "12 часов"), (23, "23 часа"),
    (24, "сутки"), (47, "сутки"), (48, "2 дня"), (120, "5 дней"),
])
def test_age_phrase(hours, want):
    assert activation.age_phrase(hours) == want


def test_keyboard_howto_button_only_for_v2():
    """Кнопка «Инструкция по подключению» ведёт в мастер бота v2 — вне гейта
    этого экрана нет, поэтому кнопку рисуем только при howto=True."""
    kb = notifications.pending_activation_keyboard("abc123", "https://t.me/s", howto=True)
    flat = [b for row in kb["inline_keyboard"] for b in row]
    assert any(b.get("callback_data") == "cmd:instruction" for b in flat)
    kb2 = notifications.pending_activation_keyboard("abc123", "https://t.me/s")
    flat2 = [b for row in kb2["inline_keyboard"] for b in row]
    assert not any(b.get("callback_data") == "cmd:instruction" for b in flat2)


def test_worker_splits_tracks_by_bot_v2():
    """Страж раздельного версионирования: часовая дорожка — только для v2,
    дневная и удаление — только в суточном слоте (прежние 11:25)."""
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent
           / "workers" / "notify_pending_activation.py").read_text()
    assert "utils.rollout_on(getattr(config, \"BOT_V2_USERS\", \"\")" in src
    assert "activation.pending_hour_stage(age_h, nudge_hours)" in src
    assert "if not action or not daily_slot:" in src


# ---------------------------------------------------------------- свободные слоты
# «В подписке на N человек есть свободные места» — второй проход того же
# почасового воркера (24/36/72 ч после активации, только бот v2).

@pytest.mark.parametrize("cap,used,want", [
    (1, 0, False),   # подписка на одного — мест не бывает
    (1, 1, False),
    (3, 0, False),   # вообще не подключались → это сценарий «не активирована»
    (3, 1, True),
    (3, 2, True),
    (3, 3, False),   # все места заняты
    (3, 5, False),   # мусор (used>cap) — не шлём
    (0, 0, False),
])
def test_notify_free_slots_decision(cap, used, want):
    assert hwid_connections.notify_free_slots(cap, used) is want


@pytest.mark.parametrize("free,want", [
    (1, "1 свободное место"), (2, "2 свободных места"),
    (4, "4 свободных места"), (5, "5 свободных мест"), (0, "0 свободных мест"),
])
def test_free_slots_phrase(free, want):
    assert hwid_connections.free_slots_phrase(free) == want


def test_slots_ref_key_does_not_collide_with_pending():
    """Дедуп свободных слотов не пересекается с напоминаниями об активации."""
    assert hwid_connections.slots_ref_key(24, "ABC12") == "slots-24h-ABC12"
    keys = {hwid_connections.slots_ref_key(h, "ABC12") for h in (24, 36, 72)}
    assert len(keys) == 3
    assert activation.pending_ref_key(24, "ABC12", "h") not in keys


def test_free_slots_windows_close_after_last():
    """Окна 24/36/72 ч + grace: после 72+24 дорожка закрывается, чтобы
    почасовой прогон не дёргал дедуп по давно активированным подпискам."""
    hours = activation.parse_nudge_hours("24,36,72", (24, 36, 72))
    assert hours == [24, 36, 72]
    assert activation.hour_stage(23, hours) == 0
    assert activation.hour_stage(24, hours) == 24
    assert activation.hour_stage(35, hours) == 24
    assert activation.hour_stage(36, hours) == 36
    assert activation.hour_stage(71, hours) == 36
    assert activation.hour_stage(72, hours) == 72
    assert activation.hour_stage(96, hours) == 72        # в пределах grace
    assert activation.hour_stage(97, hours) == 0         # дорожка закрыта


def test_free_slots_keyboard_has_howto_only_for_v2():
    kb = notifications.free_slots_keyboard("dev1", howto=True)
    flat = [b for row in kb["inline_keyboard"] for b in row]
    assert any(b.get("callback_data") == "dev:view:dev1" for b in flat)
    assert any(b.get("callback_data") == "cmd:instruction" for b in flat)
    flat2 = [b for row in notifications.free_slots_keyboard("dev1")["inline_keyboard"]
             for b in row]
    assert not any(b.get("callback_data") == "cmd:instruction" for b in flat2)


def test_free_slots_texts_render():
    """Шаблоны текста/темы заполняются теми ключами, что даёт воркер."""
    ctx = {"device_short": "ABC12", "cap": 3, "used": 1, "free": 2,
           "free_phrase": hwid_connections.free_slots_phrase(2),
           "cabinet_url": "https://example.org"}
    body = notifications._FREE_SLOTS_TG.format(**ctx)
    assert "2 свободных места" in body and "1 из 3" in body
    from stores.project_settings import expand, brand
    assert expand(notifications._FREE_SLOTS_SUBJ).format(**ctx).startswith(brand()+":")
    from bot import bot_content as bc
    assert bc.DEFAULT_MESSAGES["free_slots_tg"]["text"] == notifications._FREE_SLOTS_TG
    assert bc.DEFAULT_MESSAGES["free_slots_subj"]["text"] == notifications._FREE_SLOTS_SUBJ


def test_free_slots_pass_is_v2_only_and_windowed():
    """Страж: второй проход гейтится v2 + своим тумблером, SQL — с окном по
    времени и ОДНИМ запросом занятых слотов (а не пер-устройство)."""
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent
           / "workers" / "notify_pending_activation.py").read_text()
    assert "NOTIFY_FREE_SLOTS_ENABLED" in src
    assert "FREE_SLOTS_NUDGE_HOURS" in src
    assert "utils.rollout_on(v2_raw" in src
    assert "make_interval(hours => $1::int)" in src
    assert "hwid_connections.used_slots_map(" in src
    assert "COALESCE(d.user_count, 1) > 1" in src
