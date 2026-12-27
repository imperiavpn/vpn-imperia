"""Фантомные двойные списания активации/возобновления (инцидент 10.12) —
чистая логика скрипта возврата `scripts/report_phantom_resume`.

Тест = бой: `phantom_refund` и `_device_short` — те же функции, что вызывает
боевой скрипт при подсчёте/зачислении возврата.
"""
from datetime import datetime, timedelta

from scripts.report_phantom_resume import phantom_refund, _device_short


_T0 = datetime(2026, 10, 12, 9, 5, 0)


def _ch(amt, dt):
    return {"amt": amt, "created_at": dt}


# ── phantom_refund: Σ − max в окне ──
def test_single_charge_no_refund():
    assert phantom_refund([_ch(-200, _T0)], 24) == 0.0


def test_monthly_double_in_window():
    # DDE8: топап-резюм 200 + /sub-активация 200 (7 мин) → возврат 200.
    chs = [_ch(-200, _T0), _ch(-200, _T0 + timedelta(minutes=7))]
    assert phantom_refund(chs, 24) == 200.0


def test_daily_double_keeps_larger():
    # A8BE: 1.60 (00:12) + 0.90 (09:12) → оставляем больший (1.60), возврат 0.90.
    chs = [_ch(-1.60, datetime(2026, 10, 12, 0, 12)),
           _ch(-0.90, datetime(2026, 10, 12, 9, 12))]
    assert phantom_refund(chs, 24) == 0.90


def test_far_apart_not_refunded():
    # Легит: активация давно + кнопка «Возобновить» спустя недели (span > окна) → 0.
    chs = [_ch(-200, datetime(2026, 9, 1, 12, 0)),
           _ch(-200, datetime(2026, 10, 12, 9, 5))]
    assert phantom_refund(chs, 24) == 0.0


def test_three_charges_sum_minus_max():
    chs = [_ch(-200, _T0), _ch(-200, _T0 + timedelta(hours=1)),
           _ch(-1.5, _T0 + timedelta(hours=2))]
    # Σ=401.5, max=200 → возврат 201.5.
    assert phantom_refund(chs, 24) == 201.5


# ── _device_short: разбор short из заголовка/описания ──
def test_short_from_activation_title():
    assert _device_short("Активирована подписка DDE8", "ID DDE8  — 200.00₽/мес") == "DDE8"
    # трейлинг-пробел в заголовке (как в проде) — split() его игнорит.
    assert _device_short("Активирована подписка DAE0 ", "") == "DAE0"


def test_short_from_monthly_resume_description():
    assert _device_short(
        "Возобновление месячной подписки", "C62E — СВОБОДА LTE 200.00₽/мес") == "C62E"


def test_short_unknown_title_empty():
    assert _device_short("Списание за день", "что-то") == ""
    assert _device_short("Возобновление месячной подписки", "") == ""
