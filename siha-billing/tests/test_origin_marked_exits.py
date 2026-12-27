"""Тест чистой `xray_api._origin_marked_exits_only` — на ORIGIN нормальный /sub-путь
не должен вешать клиента на НЕразмеченные «тест»-входы (без `| #<id>`).

Боевой баг (ноя-2026): при фолбэке байпас-пути (таймаут панели origin) origin попадал
в обычный `servers_filter`, и `_client_links_for_server` (keep=None) синкал клиента ко
ВСЕМ eligible-инбаундам → тест-инбаунды копили сотни чужих клиентов. Фильтр отсекает
тест (оставляет только `| #<id>`), detach снимает уже налипшее на следующем /sub.
"""
from panel import xray_api


def _inb(id_, remark):
    return {"id": id_, "remark": remark}


def test_keeps_only_marked_exits_drops_test():
    elig = [
        _inb(2, "Нидерланды | #4"),          # размеченный exit
        _inb(6, "NL Нидерланды-1 тест"),      # тест без маркера
        _inb(7, "NL Нидерланды-2 тест"),      # тест без маркера
        _inb(10, "Франция | #1"),            # размеченный exit
    ]
    got = xray_api._origin_marked_exits_only(elig)
    assert [i["id"] for i in got] == [2, 10]   # только `| #id`, тест выкинут


def test_no_marked_returns_as_is():
    # Обычный/прямой origin без '| #id' — не трогаем (не-bypass safe, no-op).
    elig = [_inb(1, "Обычный инбаунд"), _inb(2, "Ещё один")]
    assert xray_api._origin_marked_exits_only(elig) == elig


def test_empty_is_empty():
    assert xray_api._origin_marked_exits_only([]) == []


def test_marker_suffix_not_substring():
    # '#5' не должен матчить '#50' (parse_conn_marker строгий) — но оба размечены,
    # так что оба остаются; тест без '#' — выкидывается.
    elig = [_inb(1, "A | #5"), _inb(2, "B | #50"), _inb(3, "служебный")]
    got = xray_api._origin_marked_exits_only(elig)
    assert [i["id"] for i in got] == [1, 2]
