"""Тесты чистых `promo_store.eligible_bonus_for_extend` / `pick_promo_extend_target` —
«защита от дурака» при продлении промокод-подписки: нельзя воскресить платную/
конвертированную подписку на паузе, и при нескольких активных бонусных юзер должен
ВЫБРАТЬ с подтверждением, а не продлить случайную.

Правило кандидатов: АКТИВНАЯ (expires_at NULL или в будущем) и НЕ на паузе бонусная
подписка. `eligible_bonus_for_extend` → отсортированный (created ASC) список таких;
вызывающий решает: 0 → новое, 1 → авто-продление, 2+ → выбор + подтверждение.
`pick_promo_extend_target` → первый кандидат (самое старое = пробное) или None —
для случаев, где выбор не нужен (авто/один)."""
from datetime import datetime, timedelta, UTC

from stores import promo_store


_NOW = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


def _dev(short, *, created, expires=None, paused=False):
    return {"id": f"id-{short}", "device_short": short, "name": short,
            "created_at": created, "expires_at": expires, "is_paused": paused}


def test_pick_none_when_no_devices():
    assert promo_store.pick_promo_extend_target([], now=_NOW) is None
    assert promo_store.pick_promo_extend_target(None, now=_NOW) is None


def test_pick_single_active_not_paused():
    d = _dev("8CDE", created=_NOW - timedelta(days=1), expires=_NOW + timedelta(days=2))
    assert promo_store.pick_promo_extend_target([d], now=_NOW)["device_short"] == "8CDE"


def test_pick_excludes_paused():
    # Единственное бонусное НА ПАУЗЕ (конвертированная платная СВОБОДА) → None (новое),
    # промо НЕ воскрешает её бесплатно (боевой кейс 65D7).
    d = _dev("65D7", created=_NOW - timedelta(days=1), expires=_NOW + timedelta(days=10),
             paused=True)
    assert promo_store.pick_promo_extend_target([d], now=_NOW) is None


def test_pick_excludes_expired():
    d = _dev("EXP0", created=_NOW - timedelta(days=5), expires=_NOW - timedelta(hours=1))
    assert promo_store.pick_promo_extend_target([d], now=_NOW) is None


def test_pick_oldest_active_is_trial():
    # Пробное (старое, активное, не на паузе) выбирается, а НЕ более новая платная пауза.
    trial = _dev("8CDE", created=_NOW - timedelta(days=3), expires=_NOW + timedelta(days=1))
    paused_month = _dev("65D7", created=_NOW - timedelta(days=1),
                        expires=_NOW + timedelta(days=20), paused=True)
    newer_bonus = _dev("NEW1", created=_NOW, expires=_NOW + timedelta(days=5))
    got = promo_store.pick_promo_extend_target([paused_month, newer_bonus, trial], now=_NOW)
    assert got["device_short"] == "8CDE"          # самое старое активное = пробное


def test_pick_null_expiry_is_eligible():
    # expires_at NULL (бессрочное бонусное) считается активным.
    d = _dev("NULLX", created=_NOW - timedelta(days=2), expires=None)
    assert promo_store.pick_promo_extend_target([d], now=_NOW)["device_short"] == "NULLX"


def test_pick_naive_expiry_treated_utc():
    # expires_at без tzinfo (naive) не роняет сравнение (трактуем как UTC).
    d = _dev("NAIV", created=_NOW - timedelta(days=1),
             expires=datetime(2026, 11, 3, 12, 0))   # naive, в будущем
    assert promo_store.pick_promo_extend_target([d], now=_NOW)["device_short"] == "NAIV"


# ─────────── eligible_bonus_for_extend (список кандидатов, выбор при 2+) ───────────

def test_eligible_empty_inputs():
    assert promo_store.eligible_bonus_for_extend([], now=_NOW) == []
    assert promo_store.eligible_bonus_for_extend(None, now=_NOW) == []


def test_eligible_filters_paused_and_expired():
    # Активные НЕ на паузе остаются; пауза и истёкшее — отсекаются.
    active1 = _dev("AAAA", created=_NOW - timedelta(days=3), expires=_NOW + timedelta(days=2))
    paused = _dev("PAUS", created=_NOW - timedelta(days=2),
                  expires=_NOW + timedelta(days=5), paused=True)
    expired = _dev("EXP0", created=_NOW - timedelta(days=4), expires=_NOW - timedelta(hours=1))
    active2 = _dev("BBBB", created=_NOW - timedelta(days=1), expires=None)   # бессрочное
    got = promo_store.eligible_bonus_for_extend([paused, active2, expired, active1], now=_NOW)
    assert [d["device_short"] for d in got] == ["AAAA", "BBBB"]   # отсортировано по created ASC


def test_eligible_single_matches_pick():
    # 1 кандидат: список из одного == то, что вернёт pick (авто-режим).
    d = _dev("ONLY", created=_NOW - timedelta(days=1), expires=_NOW + timedelta(days=3))
    el = promo_store.eligible_bonus_for_extend([d], now=_NOW)
    assert len(el) == 1
    assert promo_store.pick_promo_extend_target([d], now=_NOW)["device_short"] == el[0]["device_short"]


def test_eligible_two_plus_triggers_choice():
    # 2+ активных → вызывающий (бот/веб) ДОЛЖЕН дать выбор (len>=2).
    t1 = _dev("8CDE", created=_NOW - timedelta(days=3), expires=_NOW + timedelta(days=1))
    t2 = _dev("7F2A", created=_NOW - timedelta(days=1), expires=_NOW + timedelta(days=10))
    paused = _dev("65D7", created=_NOW - timedelta(days=2),
                  expires=_NOW + timedelta(days=20), paused=True)
    got = promo_store.eligible_bonus_for_extend([t2, paused, t1], now=_NOW)
    assert len(got) == 2
    assert [d["device_short"] for d in got] == ["8CDE", "7F2A"]   # created ASC, пауза исключена


def test_eligible_does_not_mutate_input_order():
    # Сортировка не должна переставлять исходный список (возвращаем новый).
    a = _dev("A", created=_NOW - timedelta(days=1), expires=None)
    b = _dev("B", created=_NOW - timedelta(days=3), expires=None)
    src = [a, b]
    promo_store.eligible_bonus_for_extend(src, now=_NOW)
    assert src == [a, b]   # исходный порядок цел
