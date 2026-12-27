"""Тесты retention-cleanup: SQL параметризация + config defaults +
проверка что запрещённые таблицы не в списке DELETE."""
from __future__ import annotations

from workers import cleanup


# ═════════ Config defaults ═════════


def test_config_defaults_conservative():
    """Feature-flag выключен по умолчанию — не удаляет ничего до
    явного включения после dry-run проверки."""
    from core import config
    assert config.CLEANUP_ENABLED is False
    assert config.CLEANUP_RETENTION_DAYS == 60
    assert config.CLEANUP_BATCH_SIZE >= 100


# ═════════ Список таблиц: важные не должны быть в DELETE ═════════


def test_transactions_never_deleted():
    """transactions видит юзер в «Истории» → cleanup их не трогает."""
    for sql in cleanup._BATCH_DELETES.values():
        assert "transactions" not in sql.lower(), \
            f"transactions в DELETE — юзер потеряет историю: {sql}"
    for sql in cleanup._COUNT_TO_DELETE.values():
        assert "transactions" not in sql.lower()


def test_payments_never_deleted():
    """payments — финансовые записи, cleanup не должен их трогать."""
    for sql in cleanup._BATCH_DELETES.values():
        assert "payments" not in sql.lower()
    for sql in cleanup._COUNT_TO_DELETE.values():
        assert "payments" not in sql.lower()


def test_devices_history_never_deleted():
    """devices_history показывается в админ-модалке юзера."""
    for sql in cleanup._BATCH_DELETES.values():
        assert "devices_history" not in sql.lower()
    for sql in cleanup._COUNT_TO_DELETE.values():
        assert "devices_history" not in sql.lower()


def test_users_never_deleted():
    """users чистит только soft-delete (auto_delete/admin), не cleanup."""
    for sql in cleanup._BATCH_DELETES.values():
        # Не строгий контейнс — 'users' может быть частью WHERE user_id или
        # JOIN. Но `FROM users` / `DELETE FROM users` — нельзя.
        assert "delete from users" not in sql.lower()
        assert "from users " not in sql.lower()
        assert "from users\n" not in sql.lower()


# ═════════ Ожидаемые таблицы должны быть покрыты ═════════


def test_expected_tables_covered():
    """Все retention-таблицы должны быть в обоих словарях (DELETE + COUNT)."""
    expected = {
        "device_traffic_snapshots",
        "notification_log",
        "audit_log",
        "subscription_telemetry",
        "device_ip_log",
        # In-app колокольчик (свой горизонт TTL, отдельный вызов в main()).
        "notifications",
    }
    assert set(cleanup._BATCH_DELETES.keys()) == expected
    assert set(cleanup._COUNT_TO_DELETE.keys()) == expected


# ═════════ SQL синтаксис ═════════


def test_batch_delete_sql_uses_ctid_and_batch_param():
    """Все DELETE'ы идут через ctid (batched-safe) с $1=days, $2=limit.
    Это защита от локов на всю таблицу при первом прогоне (миллионы строк)."""
    for table, sql in cleanup._BATCH_DELETES.items():
        assert "ctid" in sql, f"{table}: DELETE должен идти через ctid для батчинга"
        assert "$1" in sql and "$2" in sql, f"{table}: нет параметров $1/$2"
        assert "$3" not in sql


def test_count_sql_uses_one_param():
    """COUNT для dry-run — только $1 (days), никаких LIMIT'ов."""
    for _table, sql in cleanup._COUNT_TO_DELETE.items():
        assert "$1" in sql
        assert "$2" not in sql
        assert "count(*)" in sql.lower()


def test_archive_sql_updates_devices_lifetime():
    """Архив трафика прибавляет к lifetime, не заменяет."""
    sql = cleanup._SQL_ARCHIVE_TRAFFIC
    assert "UPDATE devices" in sql
    assert "lifetime_traffic_up_bytes" in sql
    assert "lifetime_traffic_down_bytes" in sql
    # `+ o.up` — прибавление, а не присвоение
    assert "+ o.up" in sql
    assert "+ o.down" in sql
    # WHERE d.id = o.device_id — обязательно, иначе UPDATE без JOIN
    assert "d.id = o.device_id" in sql
