"""Чистые функции управления HWID-подключениями (без БД). Тест=бой — та же
логика в `_hwid_gate` (enforce блока) и в эндпоинтах ЛК."""
from __future__ import annotations

from datetime import datetime, timedelta, UTC

import pytest

from stores import hwid_connections as hc


# ─────────── block_active ───────────
def test_block_permanent_always_active():
    now = datetime.now(UTC)
    assert hc.block_active(True, None, now) is True
    assert hc.block_active(True, now - timedelta(days=5), now) is True


def test_block_cooldown_future_active_past_inactive():
    now = datetime(2026, 10, 7, 12, 0, tzinfo=UTC)
    assert hc.block_active(False, now + timedelta(minutes=30), now) is True
    assert hc.block_active(False, now - timedelta(minutes=1), now) is False


def test_block_none_inactive():
    now = datetime.now(UTC)
    assert hc.block_active(False, None, now) is False


def test_block_mixed_tz_naive_aware():
    # blocked_until naive, now aware (и наоборот) — не должно падать.
    now_aware = datetime(2026, 10, 7, 12, 0, tzinfo=UTC)
    bu_naive = datetime(2026, 10, 7, 12, 30)
    assert hc.block_active(False, bu_naive, now_aware) is True
    now_naive = datetime(2026, 10, 7, 12, 0)
    bu_aware = datetime(2026, 10, 7, 11, 30, tzinfo=UTC)
    assert hc.block_active(False, bu_aware, now_naive) is False


def test_cooldown_until():
    now = datetime(2026, 10, 7, 12, 0, tzinfo=UTC)
    assert hc.cooldown_until(now, 1) == now + timedelta(hours=1)
    assert hc.cooldown_until(now, 0.5) == now + timedelta(minutes=30)


# ─────────── parse_app_version (regex «X.Y[.Z]», фолбэк когда нет x-app-version) ───────────
@pytest.mark.parametrize("ua,expected", [
    ("HAPP/1.2.3 (iPhone; iOS 17)", "1.2.3"),
    ("v2RayTun/2.0 Android", "2.0"),
    # Реальные UA форков: хвост-мусор (ID без точек) НЕ путается с версией.
    ("Happ/4.6.0/Android/179032239884419855", "4.6.0"),
    ("INCY/3.7.0/android", "3.7.0"),
    ("v2raytun/5.25.82", "5.25.82"),
    ("HAPP", None),            # нет версии
    ("179032239884419855", None),  # голый id без точки — не версия
    ("", None),
    (None, None),
    ("HAPP/", None),
])
def test_parse_app_version(ua, expected):
    assert hc.parse_app_version(ua) == expected


# ─────────── ru_plural / humanize_since ───────────
@pytest.mark.parametrize("n,expected", [
    (1, "минуту"), (2, "минуты"), (4, "минуты"), (5, "минут"),
    (11, "минут"), (14, "минут"), (21, "минуту"), (22, "минуты"), (25, "минут"),
])
def test_ru_plural(n, expected):
    assert hc.ru_plural(n, ("минуту", "минуты", "минут")) == expected


def test_humanize_since():
    now = datetime(2026, 10, 7, 12, 0, tzinfo=UTC)
    assert hc.humanize_since(None, now) == "—"
    assert hc.humanize_since(now - timedelta(seconds=10), now) == "меньше минуты назад"
    assert hc.humanize_since(now - timedelta(minutes=1), now) == "1 минуту назад"
    assert hc.humanize_since(now - timedelta(minutes=5), now) == "5 минут назад"
    assert hc.humanize_since(now - timedelta(minutes=90), now) == "1 час назад"
    assert hc.humanize_since(now - timedelta(hours=2), now) == "2 часа назад"
    assert hc.humanize_since(now - timedelta(hours=5), now) == "5 часов назад"
    assert hc.humanize_since(now - timedelta(hours=25), now) == "1 день назад"
    assert hc.humanize_since(now - timedelta(days=3), now) == "3 дня назад"
    # старше 30 дней → абсолютная дата
    assert hc.humanize_since(datetime(2026, 1, 1, tzinfo=UTC), now) == "01.01.2026"
    # будущее (часы рассинхрона) не уходит в минус
    assert hc.humanize_since(now + timedelta(minutes=5), now) == "меньше минуты назад"


def test_humanize_since_tz_mismatch():
    # naive dt vs aware now — не падаем.
    now_aware = datetime(2026, 10, 7, 12, 0, tzinfo=UTC)
    naive_dt = datetime(2026, 10, 7, 11, 58)
    assert hc.humanize_since(naive_dt, now_aware) == "2 минуты назад"


# ─────────── cap_for (теперь по user_count для ЛЮБОГО периода) ───────────
def test_cap_for():
    # cap = user_count независимо от периода (дневные мульти-устройство — скоро).
    assert hc.cap_for("day", 5) == 5      # подневный мульти → N (было 1)
    assert hc.cap_for("day", 1) == 1      # обычный подневный — одиночный TOFU
    assert hc.cap_for("month", 3) == 3
    assert hc.cap_for("month", None) == 1
    assert hc.cap_for("month", 0) == 1    # клампим к ≥1
    assert hc.cap_for(None, 4) == 4
    assert hc.cap_for("day", "bad") == 1  # нечисло → 1


# ─── Минимум слотов по тарифу (дек-2026: «за 200 ₽ — 2 устройства», ПРОМО/бонус на двоих) ───
def test_cap_for_plan_slots_is_floor_not_cap():
    """`plans.device_slots` — МИНИМУМ, а не потолок: купленные места больше него
    не урезаются (месячный тир 4 при минимуме 2 остаётся 4)."""
    assert hc.cap_for("month", 1, plan_slots=2) == 2   # тир 1, но тариф даёт 2
    assert hc.cap_for("month", 4, plan_slots=2) == 4   # купил больше — не урезаем
    assert hc.cap_for("day", 1, plan_slots=2) == 2     # подневная на двоих
    assert hc.cap_for("day", 1, plan_slots=None) == 1  # нет минимума → как было


def test_cap_for_daily_default_only_for_daily():
    """hot `DAILY_DEVICE_SLOTS` поднимает минимум ВСЕМ подневным тарифам, но НЕ
    месячным (там число мест — платный тир сетки) и не при неизвестном периоде."""
    assert hc.cap_for("day", 1, daily_default=2) == 2
    assert hc.cap_for("month", 1, daily_default=2) == 1   # месячный не трогаем
    assert hc.cap_for(None, 1, daily_default=2) == 1      # период неизвестен → без минимума
    assert hc.cap_for("day", 3, daily_default=2) == 3     # купленные места важнее


def test_cap_for_plan_slots_wins_over_daily_default():
    """Частное поверх общего: минимум тарифа важнее общего дефолта подневных."""
    assert hc.cap_for("day", 1, plan_slots=3, daily_default=2) == 3
    assert hc.cap_for("day", 1, plan_slots=1, daily_default=2) == 1  # явная «1» = одно устройство


def test_cap_for_bad_values_keep_old_behaviour():
    assert hc.cap_for("day", 1, plan_slots="bad", daily_default="bad") == 1
    assert hc.cap_for("day", 1, plan_slots=0, daily_default=0) == 1
    assert hc.cap_for("day", 1, plan_slots=-5) == 1


def test_cap_for_device_reads_row_fields(monkeypatch):
    """`cap_for_device` — единая боевая точка: берёт period/user_count/device_slots
    из строки БД и hot-дефолт из config (иначе правило разъехалось бы по 4 местам)."""
    from core import config
    monkeypatch.setattr(config, "DAILY_DEVICE_SLOTS", 2, raising=False)
    assert hc.cap_for_device({"billing_period": "day", "user_count": 1}) == 2
    assert hc.cap_for_device({"billing_period": "month", "user_count": 1}) == 1
    assert hc.cap_for_device({"billing_period": "month", "user_count": 1,
                              "device_slots": 2}) == 2
    assert hc.cap_for_device({}) == 1


# ─────────── no_hwid_block (анти-«взломанный клиент / curl») ───────────
def test_no_hwid_block_blocks_when_no_hwid():
    # Блок включён, hwid нет, байпаса нет → блокируем.
    assert hc.no_hwid_block(block_enabled=True, has_hwid=False, bypass=False) is True


def test_no_hwid_block_allows_with_hwid():
    assert hc.no_hwid_block(block_enabled=True, has_hwid=True, bypass=False) is False


def test_no_hwid_block_bypass_overrides():
    # Секрет/ debug-байпас → пропускаем даже без hwid.
    assert hc.no_hwid_block(block_enabled=True, has_hwid=False, bypass=True) is False


def test_no_hwid_block_off_never_blocks():
    # Флаг выключен → никогда не блокируем (прежнее поведение).
    assert hc.no_hwid_block(block_enabled=False, has_hwid=False, bypass=False) is False


# ─────────── connection_summary ───────────
def test_connection_summary():
    assert hc.connection_summary(3, 2) == {"cap": 3, "used": 2, "free": 1}
    assert hc.connection_summary(1, 0) == {"cap": 1, "used": 0, "free": 1}
    assert hc.connection_summary(3, 3) == {"cap": 3, "used": 3, "free": 0}
    # used не уходит за cap / ниже 0
    assert hc.connection_summary(2, 5) == {"cap": 2, "used": 2, "free": 0}
    assert hc.connection_summary(2, -1) == {"cap": 2, "used": 0, "free": 2}


# ─────────── device_desc (описание устройства для уведомлений) ───────────
def test_device_desc_full():
    fp = {"app_name": "HAPP", "device_model": "iPhone 12",
          "device_os": "iOS", "os_version": "17.1", "app_version": "1.2.3"}
    assert hc.device_desc(fp) == "HAPP · iPhone 12 · iOS 17.1 · v1.2.3"


def test_device_desc_partial_skips_empty():
    # Пустые/отсутствующие поля пропускаются, порядок сохраняется.
    assert hc.device_desc({"app_name": "v2RayTun", "os_version": "14"}) \
        == "v2RayTun · 14"
    assert hc.device_desc({"device_model": "Pixel 8", "app_version": "2.0"}) \
        == "Pixel 8 · v2.0"
    # device_os без версии и наоборот — одиночные.
    assert hc.device_desc({"device_os": "Android"}) == "Android"


def test_device_desc_empty_or_none():
    assert hc.device_desc(None) == "неизвестное устройство"
    assert hc.device_desc({}) == "неизвестное устройство"
    assert hc.device_desc({"app_name": "  ", "device_model": ""}) \
        == "неизвестное устройство"


# ─────────── notify_on_slot: уведомление «добавлено устройство» ───────────
def test_notify_on_slot_second_device_always():
    # 2-е и далее устройство (count>=2) — всегда шлём, независимо от активации.
    assert hc.notify_on_slot(count=2, already_active=False) is True
    assert hc.notify_on_slot(count=2, already_active=True) is True
    assert hc.notify_on_slot(count=3, already_active=False) is True


def test_notify_on_slot_first_device_fresh_activation_suppressed():
    # Первое устройство на СВЕЖЕЙ подписке (ещё не активна) — не шлём,
    # его закрывает «подписка активирована».
    assert hc.notify_on_slot(count=1, already_active=False) is False


def test_notify_on_slot_first_device_after_reset():
    # Первое устройство на УЖЕ активной подписке (повторное добавление после
    # «Обновить ключ»/сброса слотов) — шлём (баг окт-2026: раньше молчало).
    assert hc.notify_on_slot(count=1, already_active=True) is True


# ─────────── освобождение слота: ОБА хранилища, без ветвления по периоду ───────────
class _FakeConn:
    """Минимальный asyncpg-подобный conn: пишет SQL-вызовы в журнал."""

    def __init__(self, deleted: int = 1, updated: int = 0, meta: dict | None = None):
        self.sql: list[str] = []
        self._deleted, self._updated = deleted, updated
        self._meta = meta

    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(self):
                conn.sql.append("BEGIN")

            async def __aexit__(self, *a):
                conn.sql.append("COMMIT")
                return False

        return _Tx()

    async def execute(self, sql, *args):
        self.sql.append(sql)
        head = sql.strip().split()[0].upper()
        if head == "DELETE":
            return f"DELETE {self._deleted}"
        if head == "UPDATE":
            return f"UPDATE {self._updated}"
        return "INSERT 0 1"

    async def fetchrow(self, sql, *args):
        self.sql.append(sql)
        return self._meta


def _touched(conn: _FakeConn) -> tuple[bool, bool]:
    """(трогали device_hwids, трогали devices) среди ОСВОБОЖДАЮЩИХ слот запросов."""
    joined = [q for q in conn.sql if q.strip().upper().startswith(("DELETE", "UPDATE"))]
    return (any("device_hwids" in q for q in joined),
            any("UPDATE devices" in q for q in joined))


@pytest.mark.asyncio
async def test_remove_slot_clears_both_stores():
    """Боевой баг дек-2026: слот ПОДНЕВНОЙ подписки с cap>1 лежит в device_hwids,
    а удаление ветвилось по billing_period и чистило только devices.hwid →
    «подключение удалено», а устройство оставалось в списке."""
    conn = _FakeConn()
    assert await hc._remove_slot(conn, "dev-1", "HW") is True
    assert _touched(conn) == (True, True)


@pytest.mark.asyncio
async def test_remove_slot_true_when_only_legacy_row_cleared():
    conn = _FakeConn(deleted=0, updated=1)
    assert await hc._remove_slot(conn, "dev-1", "HW") is True


@pytest.mark.asyncio
async def test_remove_slot_false_when_nothing_matched():
    conn = _FakeConn(deleted=0, updated=0)
    assert await hc._remove_slot(conn, "dev-1", "HW") is False


@pytest.mark.asyncio
async def test_delete_and_block_free_slot_in_both_stores():
    for fn in (lambda c: hc.delete_connection(c, "dev-1", "HW", cooldown_hours=1),
               lambda c: hc.block_connection(c, "dev-1", "HW")):
        conn = _FakeConn()
        await fn(conn)
        assert _touched(conn) == (True, True)
        assert any("device_hwid_blocks" in q for q in conn.sql), "блок не записан"


# ─────────── ключ дедупа уведомления о новом слоте ───────────
def test_slot_ref_key_changes_on_rebind():
    """Удалил устройство из ЛК и подключил заново → ключ другой → уведомление
    придёт снова (боевой баг дек-2026: дедуп держал молчание навсегда)."""
    t1 = datetime(2026, 12, 10, 14, 8, tzinfo=UTC)
    t2 = datetime(2026, 12, 10, 14, 23, tzinfo=UTC)
    k1 = hc.slot_ref_key("2477ea65a18f", "HWID-REDMI", t1)
    k2 = hc.slot_ref_key("2477ea65a18f", "HWID-REDMI", t2)
    assert k1 != k2


def test_slot_ref_key_stable_for_same_binding():
    """Тот же слот (та же привязка) → тот же ключ: повтор не задвоится."""
    t = datetime(2026, 12, 10, 14, 8, tzinfo=UTC)
    assert (hc.slot_ref_key("dev", "HW", t) == hc.slot_ref_key("dev", "HW", t))


def test_slot_ref_key_distinguishes_devices_and_hwids():
    t = datetime(2026, 12, 10, 14, 8, tzinfo=UTC)
    assert hc.slot_ref_key("dev-A", "HW", t) != hc.slot_ref_key("dev-B", "HW", t)
    assert hc.slot_ref_key("dev", "HW-1", t) != hc.slot_ref_key("dev", "HW-2", t)


def test_slot_ref_key_fits_notification_log_column():
    """notification_log.ref_key — VARCHAR(64): длинный hwid не должен ронять
    запись в журнал дедупа (иначе уведомление ушло бы повторно)."""
    long_hwid = "H" * 400
    k = hc.slot_ref_key("f" * 36, long_hwid, datetime(2026, 12, 10, tzinfo=UTC))
    assert len(k) <= 64, k


def test_slot_ref_key_without_bound_at_is_legacy_shape():
    """Момент привязки не прочитался → ключ без метки (прежнее поведение:
    одно уведомление на подписку × устройство), но всё ещё короткий."""
    k = hc.slot_ref_key("dev", "HW", None)
    assert k.count(":") == 1 and len(k) <= 64
    assert hc.slot_ref_key("dev", "HW", "не время") == k
