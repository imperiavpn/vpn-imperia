"""balance_change_record — что писать в историю при admin-КОРРЕКТИРОВКЕ баланса.

Регресс (окт-2026): правили ОДИН баланс, а запись приходила и по нетронутому
(+0.00₽). Теперь delta==0 → None (запись не пишем). Плюс свои заголовок/комментарий.
"""
from stores.users_store import balance_change_record as R


def test_no_change_returns_none():
    # delta == 0 → записи нет (не плодим +0.00₽ по нетронутому балансу)
    assert R(0, 0, "Бонусный", "Изменение бонусного баланса (админ)") is None
    assert R(97.0, 97.0, "Основной", "note") is None
    assert R(10.004, 10.001, "Основной", "note") is None   # округление до копейки → 0


def test_increase_default_title_and_description():
    rec = R(97, 300, "Основной", "Изменение основного баланса (админ)")
    assert rec["title"] == "Изменение основного баланса (админ)"
    assert rec["description"] == "Основной: было 97.00₽ → стало 300.00₽"
    assert rec["amount"] == "+203.00₽"
    assert rec["delta"] == 203.0


def test_decrease_sign():
    rec = R(300, 97, "Основной", "note")
    assert rec["amount"] == "-203.00₽"
    assert rec["delta"] == -203.0


def test_custom_title_and_comment_override_defaults():
    rec = R(0, 0.2, "Основной", "Изменение основного баланса (админ)",
            title="Возврат ошибочного списания", comment="double-charge FBE8")
    assert rec["title"] == "Возврат ошибочного списания"
    assert rec["description"] == "double-charge FBE8"
    assert rec["amount"] == "+0.20₽"


def test_blank_custom_falls_back_to_default():
    # пустые/пробельные свои значения → дефолт
    rec = R(10, 20, "Бонусный", "Изменение бонусного баланса (админ)",
            title="   ", comment="")
    assert rec["title"] == "Изменение бонусного баланса (админ)"
    assert rec["description"] == "Бонусный: было 10.00₽ → стало 20.00₽"


def test_record_kind_maps_to_type():
    # По умолчанию (record_kind='action') → вкладка «Действия».
    assert R(0, 10, "Основной", "note")["type"] == "action"
    assert R(0, 10, "Основной", "note", record_kind="action")["type"] == "action"
    # record_kind='transaction' → по знаку: плюс → income, минус → expense.
    assert R(0, 10, "Основной", "note", record_kind="transaction")["type"] == "income"
    assert R(10, 0, "Основной", "note", record_kind="transaction")["type"] == "expense"
    # delta==0 → None независимо от record_kind (запись не пишем)
    assert R(5, 5, "Основной", "note", record_kind="transaction") is None
