"""Тесты partial billing: правило cumulative-fit (сколько устройств
помещается в баланс). Чистая логика, без БД. SQL-часть (_BULK_BILLING_SQL,
maybe_resume_subscription) обязана давать те же результаты — helper
fit_device_count единый источник правила для обоих.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from stores.billing import (
    device_billing_action,
    devices_to_charge_on_resume,
    drop_prepaid_on_resume,
    fit_device_count,
    partition_devices_by_budget,
    resume_billable,
)


# ═════════ resume_billable: месячные НЕ авто-возобновляем пополнением ═════════
# Боевой баг окт-2026: истёкшее месячное (СВОБОДА, price_per_day=0) устройство
# возвращалось с паузы БЕСПЛАТНО на любое пополнение (0 «влезает» в любой бюджет).
# Месячные ведёт sihabypass (renew списывает месяц), а не resume-on-topup.

def test_resume_billable_excludes_monthly():
    devs = [
        {"id": "a", "billing_period": "day", "price": 3.0},
        {"id": "b", "billing_period": "month", "price": 0.0},   # СВОБОДА — исключить
    ]
    out = resume_billable(devs)
    assert [d["id"] for d in out] == ["a"]


def test_resume_billable_null_period_is_daily():
    # billing_period NULL/пусто → трактуем как дневной (не исключаем).
    devs = [{"id": "x", "billing_period": None, "price": 3.0},
            {"id": "y", "price": 3.0}]                            # ключа нет вовсе
    assert [d["id"] for d in resume_billable(devs)] == ["x", "y"]


def test_resume_billable_all_monthly_returns_empty():
    devs = [{"id": "m1", "billing_period": "month", "price": 0.0}]
    assert resume_billable(devs) == []


# ═════════ drop_prepaid_on_resume: пробный/промо/подарок НЕ списываем на топап ═══
# Боевой баг окт-2026: юзер с пробным устройством пополнил баланс → СРАЗУ списалось
# (триал «стал платным»). Предоплаченное (будущий expires_at) при пополнении не
# трогаем — баланс остаётся на месте до конца триала. Зеркало prepaid-гейта биллинга.
_NOW = datetime(2026, 10, 4, 12, 0, tzinfo=UTC)


def test_drop_prepaid_excludes_future_expiry():
    devs = [
        {"id": "trial", "expires_at": _NOW + timedelta(days=1), "price": 10.0},  # предоплачен
        {"id": "normal", "expires_at": None, "price": 10.0},                     # обычный
    ]
    assert [d["id"] for d in drop_prepaid_on_resume(devs, _NOW)] == ["normal"]


def test_drop_prepaid_keeps_expired_and_null():
    # expires_at в прошлом (триал кончился) → снова обычный биллинг → остаётся;
    # expires_at=NULL (подневное) → остаётся.
    devs = [
        {"id": "expired", "expires_at": _NOW - timedelta(hours=1), "price": 3.0},
        {"id": "daily", "expires_at": None, "price": 3.0},
    ]
    assert [d["id"] for d in drop_prepaid_on_resume(devs, _NOW)] == ["expired", "daily"]


def test_drop_prepaid_naive_expiry_treated_as_utc():
    # БД может отдать naive timestamp (TIMESTAMP-колонка, хранится UTC) — не падаем,
    # трактуем в зоне now. Будущее → исключаем.
    devs = [{"id": "trial", "expires_at": (_NOW + timedelta(days=2)).replace(tzinfo=None),
             "price": 10.0}]
    assert drop_prepaid_on_resume(devs, _NOW) == []


def test_drop_prepaid_empty():
    assert drop_prepaid_on_resume([], _NOW) == []


# ═════════ Базовый сценарий из тикета (баг uid=63) ═════════
# 4 устройства по 3.33₽/день, баланс 10₽.


def test_four_devices_budget_10_keeps_three():
    # 3×3.33 = 9.99 ≤ 10, 4×3.33 = 13.32 > 10 → 4-е на паузу.
    assert fit_device_count([3.33, 3.33, 3.33, 3.33], 10.0) == 3


def test_four_devices_full_budget_keeps_all():
    assert fit_device_count([3.33, 3.33, 3.33, 3.33], 13.32) == 4


def test_four_devices_tiny_budget_keeps_none():
    # 0.01 < 3.33 → не хватает даже на самое старое → полный стоп.
    assert fit_device_count([3.33, 3.33, 3.33, 3.33], 0.01) == 0


def test_four_devices_budget_for_one():
    assert fit_device_count([3.33, 3.33, 3.33, 3.33], 3.33) == 1


def test_four_devices_budget_for_two():
    assert fit_device_count([3.33, 3.33, 3.33, 3.33], 6.66) == 2


# ═════════ Граничные значения и float ═════════


def test_exact_boundary_inclusive():
    # cumsum == budget → устройство помещается (≤, не <).
    assert fit_device_count([5.0, 5.0], 10.0) == 2
    assert fit_device_count([5.0, 5.0], 9.99) == 1


def test_float_rounding_9_99():
    # 3.33*3 в float = 9.99 (или 9.990000000001) — округление до копеек
    # не должно отсекать 3-е устройство при budget=9.99.
    assert fit_device_count([3.33, 3.33, 3.33], 9.99) == 3


def test_zero_budget():
    assert fit_device_count([1.0], 0.0) == 0


def test_empty_devices():
    assert fit_device_count([], 100.0) == 0


def test_free_devices_all_fit():
    # Устройства с ценой 0 (бесплатный тариф) — все помещаются при любом budget.
    assert fit_device_count([0.0, 0.0, 0.0], 0.0) == 3


# ═════════ Разные цены (смешанные тарифы) ═════════


def test_mixed_prices_oldest_first():
    # Порядок ВАЖЕН — helper считает от старых к новым как есть (вызывающий
    # сортирует по created_at ASC). Дешёвое старое + дорогое новое.
    # 2 + 2 = 4 ≤ 5, +10 = 14 > 5 → 2 устройства.
    assert fit_device_count([2.0, 2.0, 10.0], 5.0) == 2


def test_mixed_expensive_first_blocks_rest():
    # Дорогое старейшее не помещается → 0, даже если новые дешёвые.
    assert fit_device_count([100.0, 1.0, 1.0], 5.0) == 0


# ═════════ Прогрессия по дням (истощение баланса) ═════════


def test_progressive_depletion():
    # День за днём баланс падает — всё меньше устройств помещается.
    prices = [3.33, 3.33, 3.33, 3.33]
    assert fit_device_count(prices, 13.32) == 4   # день 0
    assert fit_device_count(prices, 10.0) == 3    # после списания 9.99 будет ~0
    assert fit_device_count(prices, 6.66) == 2
    assert fit_device_count(prices, 0.01) == 0    # полный стоп


# ═════════ partition_devices_by_budget: id — UUID-СТРОКИ ═════════
# Регрессия: devices.id это VARCHAR(36) UUID, не int. Раньше был
# int(d["id"]) → крэш `invalid literal for int()` на любом пополнении.
# Эти тесты падали бы при возврате int-приведения.

_UUIDS = [
    "1d356e94-2616-4a14-a804-ad657bfec7cd",
    "2a111111-0000-0000-0000-000000000002",
    "3b222222-0000-0000-0000-000000000003",
    "4c333333-0000-0000-0000-000000000004",
]


def test_partition_preserves_uuid_string_ids():
    devices = list(zip(_UUIDS, [3.33, 3.33, 3.33, 3.33], strict=True))
    fit, nofit = partition_devices_by_budget(devices, 10.0)
    # 3 помещаются, 4-й на паузу.
    assert fit == _UUIDS[:3]
    assert nofit == _UUIDS[3:]
    # Ключевое: id остались строками, не превратились в int.
    assert all(isinstance(x, str) for x in fit)
    assert all(isinstance(x, str) for x in nofit)


def test_partition_all_fit():
    devices = list(zip(_UUIDS, [3.33, 3.33, 3.33, 3.33], strict=True))
    fit, nofit = partition_devices_by_budget(devices, 13.32)
    assert fit == _UUIDS
    assert nofit == []


def test_partition_none_fit():
    devices = list(zip(_UUIDS, [3.33, 3.33, 3.33, 3.33], strict=True))
    fit, nofit = partition_devices_by_budget(devices, 0.01)
    assert fit == []
    assert nofit == _UUIDS


def test_partition_empty():
    fit, nofit = partition_devices_by_budget([], 100.0)
    assert fit == []
    assert nofit == []


def test_partition_order_preserved_oldest_first():
    # Порядок сохраняется как передан (вызывающий сортирует created_at ASC).
    devices = [(_UUIDS[0], 2.0), (_UUIDS[1], 2.0), (_UUIDS[2], 10.0)]
    fit, nofit = partition_devices_by_budget(devices, 5.0)
    assert fit == [_UUIDS[0], _UUIDS[1]]
    assert nofit == [_UUIDS[2]]


# ═════════ device_billing_action (F3: автопродление) ═════════
# Зеркало правила из _BULK_BILLING_SQL — держать синхронно с SQL.


def test_device_billing_action_off_norenew_wins_over_budget():
    # auto_renew=FALSE → off_norenew, даже если бюджета хватает (cumsum ≤ total)
    assert device_billing_action(False, False, 3.0, 100.0) == "off_norenew"


def test_device_billing_action_keep_when_fits():
    assert device_billing_action(True, False, 9.99, 10.0) == "keep"


def test_device_billing_action_pause_when_over_budget():
    assert device_billing_action(True, False, 13.32, 10.0) == "pause"


def test_device_billing_action_skip_when_already_paused():
    # уже на паузе — в биллинг не попадает (приоритет над всем)
    assert device_billing_action(False, True, 3.0, 100.0) == "skip_paused"
    assert device_billing_action(True, True, 3.0, 100.0) == "skip_paused"


def test_device_billing_action_delete_expiry():
    # delete_on_expiry (помечена «Удалить») у АКТИВНОЙ подписки → delete_expiry
    # (приоритет над off_norenew: автопродление у неё уже выкл, но паузить не надо).
    assert device_billing_action(False, False, 3.0, 100.0,
                                 delete_on_expiry=True) == "delete_expiry"
    # на паузе — всё равно skip (delete_on_expiry на paused не ставится; пауза важнее)
    assert device_billing_action(False, True, 3.0, 100.0,
                                 delete_on_expiry=True) == "skip_paused"


def test_device_billing_action_skip_prepaid_future_expiry():
    # Баг окт-2026: промо/триал на 3 дня (auto_renew=FALSE, БУДУЩИЙ expires_at)
    # паузился в первый 00:00 через norenew_off. Теперь предоплаченное НЕ трогаем,
    # пока срок активен (device_price уже так делал — убран рассинхрон).
    assert device_billing_action(False, False, 0.0, 0.0,
                                 expires_in_future=True) == "skip_prepaid"
    # предоплата важнее delete_on_expiry (помеченное удаление ждёт конца периода)
    assert device_billing_action(False, False, 0.0, 0.0,
                                 delete_on_expiry=True,
                                 expires_in_future=True) == "skip_prepaid"
    # пауза важнее всего
    assert device_billing_action(False, True, 0.0, 0.0,
                                 expires_in_future=True) == "skip_paused"


def test_device_billing_action_expired_prepaid_normal():
    # Срок прошёл (expires_in_future=False) → обычная логика: auto_renew=FALSE → off_norenew.
    assert device_billing_action(False, False, 0.0, 100.0,
                                 expires_in_future=False) == "off_norenew"


# ═════════ devices_to_charge_on_resume (убрана поблажка глобального стопа) ═════
def test_resume_charge_global_stop_charges_all_fit():
    # subscription_stopped=TRUE → списываем ВСЕ поместившиеся (даже не is_paused).
    assert devices_to_charge_on_resume(True, ["a", "b", "c"], []) == ["a", "b", "c"]


def test_resume_charge_partial_only_unpaused():
    # partial (не глобальный стоп) → только вышедшие из is_paused.
    assert devices_to_charge_on_resume(False, ["a", "b", "c"], ["b"]) == ["b"]


def test_resume_charge_dedup_and_order():
    assert devices_to_charge_on_resume(True, ["a", "a", "b"], []) == ["a", "b"]


def test_resume_charge_empty():
    assert devices_to_charge_on_resume(True, [], []) == []
    assert devices_to_charge_on_resume(False, ["a"], []) == []
