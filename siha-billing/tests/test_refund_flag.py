"""Дефолт бизнес-флага REFUND_ENABLED: самостоятельный возврат по умолчанию
ВЫКЛ (возвраты — через техподдержку, включается в админке).

Прежний гейт `DEVICE_DELETE_MIN_AGE_HOURS` (24ч-запрет удаления «молодого»
устройства) снят: pro-rata-списание при добавлении само по себе анти-абуз, а
жёсткая блокировка удаления противоречила предупреждению «удалить можно, но
средства за оплаченный день не вернутся».
"""
from __future__ import annotations


def test_refund_disabled_by_default():
    from core import config

    assert config.REFUND_ENABLED is False
