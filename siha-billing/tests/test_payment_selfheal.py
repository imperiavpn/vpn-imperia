"""Восстановление «потерянного» платежа из вебхука Platega.

Боевой кейс ноя-2026: транзакция есть в ЛК Platega, а в нашей `payments` её нет —
ответ `create_payment` до нас не дошёл (ReadTimeout/обрыв ПОСЛЕ отправки; повтор
запрещён, иначе создали бы второй платёж), INSERT не выполнялся. Вебхук при
неизвестном tx молча отвечал 200 → платёж не виден в админке, а при оплате деньги
НЕ начислились бы. Плательщика берём из payload `user:<id>` — его кладём мы сами.
"""
import pytest

from stores.payments import user_id_from_payload


@pytest.mark.parametrize("payload,expected", [
    ("user:299", 299),
    ("  user:299  ", 299),          # пробелы по краям — от провайдера
    ("user:1", 1),
    ("user:0012", 12),              # ведущие нули не ломают
    ("user:999999999999999999", 999999999999999999),
])
def test_payload_parsed(payload, expected):
    assert user_id_from_payload(payload) == expected


@pytest.mark.parametrize("payload", [
    None, "", "   ",
    "order-42",                      # чужой формат
    "user:", "user:abc", "user:29a",
    "user:299x", "xuser:299",        # хвост/префикс — не наш payload
    "user:299 user:300",             # две записи
    "user:-5",
    "user:9999999999999999999",      # 19 цифр — за пределами нашего формата
])
def test_payload_rejected(payload):
    assert user_id_from_payload(payload) is None
