"""Тесты чистой логики event-triggered реконсайлера pending-платежей
(stores/payment_reconcile). Без БД/Redis/HTTP — покрываем «когда стоп» и
инварианты SQL-отбора кандидатов.
"""
from __future__ import annotations

from stores.payment_reconcile import _SQL_RECONCILABLE, should_stop


# ═════════ should_stop: условие остановки цикла ═════════


def test_stop_when_no_pending_left():
    # Всё resolve'нулось → стоп независимо от времени.
    assert should_stop(0, elapsed_sec=1.0, max_sec=1800) is True


def test_continue_while_pending_and_within_deadline():
    # Есть pending и время не вышло → продолжаем.
    assert should_stop(3, elapsed_sec=10.0, max_sec=1800) is False


def test_stop_when_deadline_reached_even_if_pending():
    # Дедлайн — страховка от вечного цикла (Platega не закрыла платёж).
    assert should_stop(2, elapsed_sec=1800.0, max_sec=1800) is True


def test_stop_on_deadline_boundary_inclusive():
    assert should_stop(1, elapsed_sec=1800.0, max_sec=1800) is True
    assert should_stop(1, elapsed_sec=1799.9, max_sec=1800) is False


def test_negative_pending_treated_as_stop():
    # Защита от неожиданного отрицательного счётчика.
    assert should_stop(-1, elapsed_sec=5.0, max_sec=1800) is True


# ═════════ SQL-отбор кандидатов ═════════


def test_sql_filters_only_pending_with_provider_id():
    sql = _SQL_RECONCILABLE
    assert "status = 'pending'" in sql
    assert "provider_payment_id IS NOT NULL" in sql


def test_sql_uses_window_param_not_hardcoded_minutes():
    # Окно свежести — параметр $1, а не хардкод числа минут.
    sql = _SQL_RECONCILABLE
    assert "$1" in sql
    assert "$2" not in sql  # ровно один параметр
    assert "INTERVAL '1 minute'" in sql


def test_sql_has_limit_guard():
    # LIMIT — защита от разрастания за один проход.
    assert "LIMIT" in _SQL_RECONCILABLE
