"""Гейтинг оплаты по has_paid (PAY_SITE_ONLY_ENABLED): платившим оставляем
оплату в боте и Mini App, неплатившим — только сайт. Чистые функции, без БД.
"""
from __future__ import annotations

from core import config
from stores.notifications import _topup_inline_kb
from stores.payments import site_only_for_user


def test_site_only_when_flag_on_and_never_paid():
    assert site_only_for_user(True, False) is True


def test_not_site_only_when_paid():
    # Платившему (≥1 успешный платёж) оставляем оплату в боте/Mini App.
    assert site_only_for_user(True, True) is False


def test_not_site_only_when_flag_off():
    assert site_only_for_user(False, False) is False
    assert site_only_for_user(False, True) is False


# ─── _topup_inline_kb: явный site_only перекрывает глобальный флаг ───
def test_topup_kb_site_only_true_single_site_button(monkeypatch):
    # Даже при выключенном глобальном флаге явный site_only=True → кнопка на сайт.
    monkeypatch.setattr(config, "PAY_SITE_ONLY_ENABLED", False)
    rows = _topup_inline_kb(500, site_only=True)["inline_keyboard"]
    assert rows[0][0]["callback_data"] == "bal:topup"
    assert all("topupset" not in b["callback_data"] for r in rows for b in r)


def test_topup_kb_site_only_false_presets(monkeypatch):
    # Платившему (site_only=False) — пресеты в боте, даже при включённом флаге.
    monkeypatch.setattr(config, "PAY_SITE_ONLY_ENABLED", True)
    rows = _topup_inline_kb(500, site_only=False)["inline_keyboard"]
    assert rows[0][0]["callback_data"].startswith("bal:topupset")
    assert any(b["callback_data"] == "bal:topupset:custom" for r in rows for b in r)
