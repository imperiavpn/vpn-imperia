"""Реестр способов оплаты (способ × провайдер) + гейт обкатки на себе.

Владелец правит список в Админка → Платежи → «Способы оплаты» (тот же файл
`core/payment_methods.json` доступен raw-редактором в Файлы): добавить способ,
убрать его или ПЕРЕВЕСТИ на другого провайдера — правка одной строки. Битая
запись не должна ронять оплату: её пропускаем, остальные работают.

`code` — код способа У ПРОВАЙДЕРА, поэтому строка: Platega нумерует (2/11/13),
LAVA называет словом (sbp/card/...).
"""
import json

import pytest

from stores import payments
from stores.payments import (
    dump_methods,
    method_by_id,
    method_code_int,
    method_picker_on,
    parse_methods,
)

_OK = [
    {"id": "sbp", "title": "СБП", "emoji": "⚡", "icon": "", "provider": "platega", "code": 2},
    {"id": "card", "title": "Карта", "provider": "platega", "code": 11},
    {"id": "crypto", "title": "Крипта", "provider": "platega", "code": 13},
]


def test_parse_keeps_order_and_fields():
    got = parse_methods(_OK)
    assert [m["id"] for m in got] == ["sbp", "card", "crypto"]
    assert got[0] == {"id": "sbp", "title": "СБП", "emoji": "⚡", "icon": "",
                      "provider": "platega", "code": "2"}
    assert got[1]["emoji"] == ""           # необязательное поле


def test_parse_accepts_json_string():
    """Значение может прийти строкой (raw-редактор файла)."""
    assert parse_methods('[{"id":"sbp","title":"СБП","provider":"lava","code":"sbp"}]') == [
        {"id": "sbp", "title": "СБП", "emoji": "", "icon": "",
         "provider": "lava", "code": "sbp"}]


def test_parse_accepts_file_object_with_methods_key():
    """Формат файла — объект {_comment, methods:[…]}, не голый список."""
    raw = {"_comment": "подсказка", "methods": _OK}
    assert [m["id"] for m in parse_methods(raw)] == ["sbp", "card", "crypto"]


def test_parse_keeps_word_code_for_lava():
    """У LAVA код способа — СЛОВО (PayServiceEnum), не число."""
    got = parse_methods([{"id": "sbp", "title": "СБП", "provider": "lava", "code": "sbp"}])
    assert got[0]["code"] == "sbp"


def test_only_enabled_false_keeps_disabled_rows_for_editor():
    """Редактору в админке нужны и ПОГАШЕННЫЕ способы — иначе «сохранить»
    потеряло бы выключенную настройку."""
    raw = [_OK[0], {**_OK[1], "enabled": False}]
    got = parse_methods(raw, only_enabled=False)
    assert [(m["id"], m["enabled"]) for m in got] == [("sbp", True), ("card", False)]
    assert [m["id"] for m in parse_methods(raw)] == ["sbp"]      # боевой путь — без них


@pytest.mark.parametrize("code,expected", [
    ("2", 2), ("11", 11), (2, 2),          # Platega — число
    ("sbp", None), ("card", None),          # LAVA — слово, числа нет
    ("0", None), ("", None), (None, None),
])
def test_method_code_int(code, expected):
    assert method_code_int({"code": code} if code is not None else {}) == expected


def test_dump_methods_roundtrip():
    """Форма админки и raw-файл дают ОДИН формат: сохранили → прочитали то же."""
    rows = parse_methods([_OK[0], {**_OK[1], "enabled": False}], only_enabled=False)
    text = dump_methods(rows)
    body = json.loads(text)
    assert body["methods"][0]["code"] == "2" and body["_comment"]
    assert parse_methods(body, only_enabled=False) == rows


def test_example_file_is_valid_and_enabled():
    """`payment_methods.json.example` — дефолт свежего инстанса (файла нет →
    читается он). Разъехался с парсером → способы оплаты молча исчезли бы."""
    with open(payments._METHODS_JSON + ".example", encoding="utf-8") as f:
        raw = json.load(f)
    got = parse_methods(raw)
    assert [m["id"] for m in got] == ["sbp", "card", "crypto"]
    assert all(m["provider"] == "platega" for m in got)
    assert [method_code_int(m) for m in got] == [2, 11, 13]


def test_load_methods_falls_back_to_example():
    """В репе реального файла нет (он gitignored) → читаем .example, не падаем."""
    assert [m["id"] for m in payments.load_methods()] == ["sbp", "card", "crypto"]


@pytest.mark.parametrize("raw", ["", "   ", "не json", None, {}, 5, ["строка"]])
def test_parse_garbage_is_empty(raw):
    """Пусто/мусор → выбор метода не показываем (прежнее поведение)."""
    assert parse_methods(raw) == []


@pytest.mark.parametrize("bad", [
    {"id": "", "title": "X", "provider": "platega", "code": 2},        # без id
    {"id": "sbp", "title": "", "provider": "platega", "code": 2},      # без названия
    {"id": "sbp", "title": "X", "provider": "stripe", "code": 2},      # чужой провайдер
    {"id": "sbp", "title": "X", "provider": "platega"},                # без кода
    {"id": "sbp", "title": "X", "provider": "platega", "code": "два слова"},  # не slug
    {"id": "sbp", "title": "X", "provider": "platega", "code": "⚡"},
    {"id": "СБП", "title": "X", "provider": "platega", "code": 2},     # не-slug id
    {"id": "sbp", "title": "X", "provider": "platega", "code": 2, "enabled": False},
])
def test_parse_drops_bad_entry_but_keeps_rest(bad):
    got = parse_methods([bad, _OK[0]])
    assert [m["id"] for m in got] == ["sbp"] and got[0]["title"] == "СБП"


def test_parse_dedups_by_id():
    got = parse_methods([_OK[0], {"id": "sbp", "title": "Дубль",
                                  "provider": "lava", "code": "sbp"}])
    assert len(got) == 1 and got[0]["provider"] == "platega"


def test_method_by_id():
    methods = parse_methods(_OK)
    assert method_by_id(methods, "card")["code"] == "11"
    assert method_by_id(methods, "CARD")["code"] == "11"    # регистр не важен
    assert method_by_id(methods, "нет") is None
    assert method_by_id(methods, "") is None


@pytest.mark.parametrize("raw,uid,expected", [
    ("", 301, False),                 # пусто → выключено у всех
    (None, 301, False),
    ("301", 301, True),               # обкатка на себе
    ("301", 302, False),
    (" 301 , 777 ", 777, True),       # пробелы в списке
    ("all", 12345, True),
    ("*", 1, True),
    ("ALL", 1, True),
    ("301", None, False),             # аноним
])
def test_method_picker_gate(raw, uid, expected):
    assert method_picker_on(uid, raw) is expected


# ───────── картинка способа + раскладка кнопок (дек-2026) ─────────
# Владелец ставит png/gif вместо эмодзи (СБП, карта, крипта, LAVA), а кнопки
# раскладываются «кирпичом», а не квадратной сеткой.

def test_method_icon_accepts_https_and_site_path():
    from stores.payments import method_icon
    assert method_icon("https://sihavpn.site/i/sbp.png") == "https://sihavpn.site/i/sbp.png"
    assert method_icon("/api/brand/pay-sbp.gif") == "/api/brand/pay-sbp.gif"
    assert method_icon("  /api/brand/pay-card.png  ") == "/api/brand/pay-card.png"


def test_method_icon_rejects_unsafe():
    """Значение уходит в HTML кнопки — чужая схема и кавычки отсекаются."""
    from stores.payments import method_icon
    for bad in ["javascript:alert(1)", 'x" onerror=alert(1)', "http://x.ru/a.png",
                "/a b.png", "", None, 123, "data:image/png;base64,AAA"]:
        assert method_icon(bad) == ""


def test_parse_methods_keeps_icon():
    got = parse_methods([{"id": "sbp", "title": "СБП", "provider": "lava", "code": "sbp",
                          "icon": "/api/brand/pay-sbp.png"},
                         {"id": "card", "title": "Карта", "provider": "lava", "code": "card",
                          "icon": "javascript:alert(1)"}])
    assert got[0]["icon"] == "/api/brand/pay-sbp.png"
    assert got[1]["icon"] == ""            # мусор не доезжает до страницы


def test_dump_methods_roundtrip_icon():
    from stores.payments import dump_methods
    rows = parse_methods([{"id": "sbp", "title": "СБП", "provider": "lava", "code": "sbp",
                           "icon": "/api/brand/pay-sbp.png"}], only_enabled=False)
    assert parse_methods(dump_methods(rows))[0]["icon"] == "/api/brand/pay-sbp.png"


def test_method_button_rows_brick_layout():
    """Ряды сбалансированы: ОДНА растянутая кнопка в хвосте недопустима."""
    from stores.payments import method_button_rows
    assert method_button_rows(0) == []
    assert method_button_rows(1) == [1]
    assert method_button_rows(2) == [2]
    assert method_button_rows(3) == [3]
    assert method_button_rows(4) == [2, 2]
    assert method_button_rows(5) == [3, 2]
    assert method_button_rows(6) == [3, 3]
    assert method_button_rows(7) == [3, 2, 2]
    assert method_button_rows(8) == [3, 3, 2]
    # хвост из ОДНОЙ кнопки — только когда способ ровно один
    for n in range(2, 15):
        assert method_button_rows(n)[-1] > 1
    # сумма ряда всегда равна числу кнопок — иначе кнопки потеряются
    for n in range(0, 15):
        assert sum(method_button_rows(n)) == n


def test_media_kind_whitelist():
    """Раздел медиа попадает в путь на диске — только белый список (дек-2026)."""
    from core.utils import media_kind
    assert media_kind("pay") == "pay"
    assert media_kind("landing") == "landing"
    assert media_kind(" PAY ") == "pay"
    for bad in ["../../etc", "/abs", "", None, "brand", "pay/../x"]:
        assert media_kind(bad) == "landing"
