"""Тесты auto_delete: ключи дедупа + SQL-параметризация + защита от кривых
входных данных. Без обращения к БД."""
from __future__ import annotations

from datetime import date, datetime, UTC


from workers import auto_delete


# ═════════ Ключи дедупа ═════════


def test_week_ref_key_format():
    key = auto_delete._week_ref_key(date(2026, 1, 5))  # понедельник, iso-неделя 2
    assert key.startswith("2026-w")
    # ISO неделя для 2026-01-05 = 2 (первая неделя года — та что содержит четверг)
    y, w = key.split("-w")
    assert int(w) >= 1 and int(w) <= 53
    assert y == "2026"


def test_week_ref_key_stable_within_week():
    # Все дни одной недели → один ключ
    mon = date(2026, 3, 2)
    sun = date(2026, 3, 8)
    assert auto_delete._week_ref_key(mon) == auto_delete._week_ref_key(sun)


def test_week_ref_key_changes_on_new_week():
    assert auto_delete._week_ref_key(date(2026, 3, 8)) != \
        auto_delete._week_ref_key(date(2026, 3, 9))


def test_stopped_date_key_from_datetime():
    dt = datetime(2026, 8, 20, 15, 30, tzinfo=UTC)
    assert auto_delete._stopped_date_key(dt) == "2026-08-20"


def test_stopped_date_key_from_naive_datetime():
    dt = datetime(2026, 8, 20, 15, 30)  # naive UTC (как в БД)
    assert auto_delete._stopped_date_key(dt) == "2026-08-20"


def test_stopped_date_key_from_string_fallback():
    # Если каким-то образом придёт строка — берём первые 10 символов (YYYY-MM-DD)
    assert auto_delete._stopped_date_key("2026-08-20 15:30:00") == "2026-08-20"


def test_stopped_date_key_stability_across_days():
    # Пока ЛК не восстанавливался и не остановился заново — ключ фиксирован,
    # notification_log дедупит повторные warn'ы во время всего периода стопа.
    stopped_at = datetime(2026, 8, 20, tzinfo=UTC)
    k1 = auto_delete._stopped_date_key(stopped_at)
    # эта же остановка через 5 дней
    k2 = auto_delete._stopped_date_key(stopped_at)
    assert k1 == k2

    # Юзер пополнил → остановился снова → новая дата → новый ключ warn'ов
    new_stopped = datetime(2026, 10, 3, tzinfo=UTC)
    assert auto_delete._stopped_date_key(new_stopped) != k1


# ═════════ Aggregate helper ═════════


def test_aggregate_counts_statuses():
    results = [
        {"status": "ok"},
        {"status": "ok"},
        {"status": "skipped"},
        {"status": "failed", "error": "boom"},
        Exception("task raised"),          # bare exception → failed
    ]
    r = auto_delete._aggregate(results)
    assert r["sent"] == 2
    assert r["skipped"] == 1
    assert r["failed"] == 2


def test_aggregate_empty():
    assert auto_delete._aggregate([]) == {"sent": 0, "skipped": 0, "failed": 0}


# ═════════ Config sanity ═════════


def test_config_defaults_conservative():
    """Проверяем что дефолты консервативные и фича не начинает удалять
    сразу после деплоя — оба флага должны быть False."""
    from core import config
    assert config.AUTO_DELETE_DEVICES_ENABLED is False
    assert config.AUTO_DELETE_USERS_ENABLED is False
    assert config.AUTO_DELETE_DEVICE_LK_STOPPED_DAYS == 14
    assert config.AUTO_DELETE_DEVICE_UNUSED_NOTIFY_DAYS == 7
    assert config.AUTO_DELETE_USER_INACTIVE_DAYS == 30
    assert config.AUTO_DELETE_CONCURRENCY >= 1


# ═════════ SQL parametrization sanity ═════════
# Не гоняем через реальный Postgres (нет БД в CI-фикстурах), но проверяем что
# SQL-строки не содержат обычных ошибок форматирования — компилируем asyncpg-like
# синтаксис (только `$N` плейсхолдеры).


def test_sql_placeholders_use_asyncpg_syntax():
    from stores import auto_delete as ad_store
    for sql in (
        ad_store._SQL_STOPPED_USERS_DEVICE_DELETION,
        ad_store._SQL_STOPPED_USERS_WARN,
        ad_store._SQL_USERS_SOFT_DELETE,
        ad_store._SQL_USERS_SOFT_DELETE_WARN,
        ad_store._SQL_UNUSED_DEVICES,
    ):
        # Никаких %(name)s или :name — только $N
        assert "%(" not in sql
        # Все SELECT'ы возвращают user_id (кроме unused_devices — там device_id + user_id)
        assert "user_id" in sql.lower()


def test_warn_devices_sql_expects_two_params():
    """warn-запрос устройств: (days_threshold, warn_hours) — два $-параметра."""
    from stores import auto_delete as ad_store
    sql = ad_store._SQL_STOPPED_USERS_WARN
    assert "$1" in sql and "$2" in sql
    assert "$3" not in sql


def test_warn_users_sql_expects_three_params():
    """warn-запрос юзеров: (days_threshold, warn_hours, min_price) — три
    $-параметра (балансный порог динамический = MIN price_per_day)."""
    from stores import auto_delete as ad_store
    sql = ad_store._SQL_USERS_SOFT_DELETE_WARN
    for p in ("$1", "$2", "$3"):
        assert p in sql
    assert "$4" not in sql


def test_delete_devices_sql_expects_one_param():
    from stores import auto_delete as ad_store
    for sql in (ad_store._SQL_STOPPED_USERS_DEVICE_DELETION,
                ad_store._SQL_UNUSED_DEVICES):
        assert "$1" in sql
        assert "$2" not in sql


def test_unused_devices_sql_uses_traffic_signal():
    """Regression: телеметрия /sub НЕ единственный сигнал активности.
    subscription_telemetry подрезается по MAX_ROWS (50k) — при активном
    сервисе старые записи вытесняются, устройство "теряется" и уводится
    в ложные unused. Правдивая метрика — трафик: снапшот с ненулевой
    дельтой = устройство точно живое. SQL должен смотреть на оба.
    """
    from stores import auto_delete as ad_store
    sql = ad_store._SQL_UNUSED_DEVICES
    assert "device_traffic_snapshots" in sql
    assert "delta_up_bytes" in sql and "delta_down_bytes" in sql
    # GREATEST(last_sub, last_traffic) — активность = МАКСИМУМ из двух сигналов
    assert "GREATEST" in sql


def test_delete_users_sql_expects_two_params():
    """soft-delete юзеров: (days_threshold, min_price) — балансный порог
    динамический, не хардкод 0."""
    from stores import auto_delete as ad_store
    sql = ad_store._SQL_USERS_SOFT_DELETE
    assert "$1" in sql and "$2" in sql
    assert "$3" not in sql
    # sanity: сравнение с балансным порогом действительно динамическое,
    # а не строгий `<= 0` (регресс на баг «юзер после пополнения имеет копейки»).
    # Проверяем только КОД, без SQL-комментариев — в пояснениях легитимно
    # встречается «= 0» как текст, и наивный substring-поиск ловил бы его.
    code = "\n".join(line.split("--", 1)[0] for line in sql.splitlines())
    assert "<= 0" not in code and "= 0" not in code
    assert "$2" in code  # порог сравнения — параметр, а не литерал в коде
