"""Тесты чистой логики ленивой миграции device_id→HEX12 vless-id (stores/short_uuid).

Тестируемый путь = боевой: web.py/_get_subscription_impl и device_service.migrate_node_uuid
зовут именно эти функции.
"""
from stores import short_uuid

LONG = "7756ab09-0398-4b7c-891c-1494bc8438f6"   # uuid4 (36 символов)
SHORT = "a686028c3e43"                           # HEX12


def test_effective_vless_id():
    # client_uuid задан (мигрирован) → он
    assert short_uuid.effective_vless_id(LONG, SHORT) == SHORT
    # нет client_uuid → device_id (легаси/новое короткое)
    assert short_uuid.effective_vless_id(LONG, None) == LONG
    assert short_uuid.effective_vless_id(SHORT, None) == SHORT
    # пустой/пробельный client_uuid → device_id (не падаем в "")
    assert short_uuid.effective_vless_id(LONG, "") == LONG
    assert short_uuid.effective_vless_id(LONG, "   ") == LONG


def test_needs_node_migration_basic():
    # длинный, не мигрирован, фича вкл → мигрируем
    assert short_uuid.needs_node_migration(LONG, None, enabled=True) is True
    # фича выкл → никогда
    assert short_uuid.needs_node_migration(LONG, None, enabled=False) is False
    # уже мигрирован (client_uuid задан) → нет
    assert short_uuid.needs_node_migration(LONG, SHORT, enabled=True) is False
    # уже короткий device_id (новое устройство) → нет
    assert short_uuid.needs_node_migration(SHORT, None, enabled=True) is False
    # debug-ключ не трогаем
    assert short_uuid.needs_node_migration(LONG, None, enabled=True, is_debug=True) is False


def test_needs_node_migration_blank_client_uuid():
    # пустой client_uuid == не мигрирован → мигрируем (длинный)
    assert short_uuid.needs_node_migration(LONG, "", enabled=True) is True
    assert short_uuid.needs_node_migration(LONG, "  ", enabled=True) is True


def test_migration_is_multi():
    assert short_uuid.migration_is_multi(2) is True
    assert short_uuid.migration_is_multi(6) is True
    assert short_uuid.migration_is_multi(1) is False
    assert short_uuid.migration_is_multi(0) is False      # мусор/0 → single
    assert short_uuid.migration_is_multi(None) is False
    assert short_uuid.migration_is_multi("3") is True      # строка из БД
    assert short_uuid.migration_is_multi("junk") is False


def test_email_old():
    assert short_uuid.email_old("u5_d12") == "u5_d12(old)"
    # идемпотентность НЕ требуется — зовём один раз на канонический email
    assert short_uuid.email_old("abc") == "abc(old)"
