"""Тест чистой `billing.pause_flush_ids` — какие device-id сбросить в кэше /sub
после прогона биллинга.

Контекст: sub_cache TTL поднят с 60с до ~1ч (панель уходит с критического пути /sub,
корректность держится на явной инвалидации). Но биллинг раньше ставил устройства на
паузу/стоп в SQL БЕЗ флаша кэша → при длинном TTL клиент продолжал бы получать рабочую
конфигурацию из кэша до истечения TTL, хотя подписка уже остановлена (revenue-утечка).
Фикс: run_billing/bypass_billing зовут `sub_cache.invalidate_response` для
приостановленных/остановленных/отключённых устройств. `pause_flush_ids` собирает их
множество (дедуп, нормализация к str).
"""
from stores import billing


def test_union_of_three_sources():
    got = billing.pause_flush_ids(["a", "b"], ["c"], ["d", "e"])
    assert got == ["a", "b", "c", "d", "e"]


def test_dedup_preserves_first_order():
    # Устройство может быть и в paused, и в stopped-юзере (гонка) — один флаш.
    got = billing.pause_flush_ids(["a", "b"], ["b"], ["a", "f"])
    assert got == ["a", "b", "f"]


def test_empty_and_none_sources():
    assert billing.pause_flush_ids([], [], []) == []
    assert billing.pause_flush_ids(None, None, None) == []
    assert billing.pause_flush_ids(["x"], None, []) == ["x"]


def test_normalizes_to_str_and_drops_blank():
    # device_id — VARCHAR(36) UUID (строки), но подстрахуемся от не-str/пустых.
    got = billing.pause_flush_ids([1, "  ", "u1"], [2, ""], [None, "u1", "  u2 "])
    assert got == ["1", "u1", "2", "u2"]


def test_no_cross_source_mutation():
    a, b, c = ["a"], ["b"], ["c"]
    billing.pause_flush_ids(a, b, c)
    assert a == ["a"] and b == ["b"] and c == ["c"]   # входы не мутируются
