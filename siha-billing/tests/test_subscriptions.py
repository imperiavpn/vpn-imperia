"""Stage 7.1: duration-based pricing shared by all clients."""
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.subscriptions import Period, Tariff, Tier, next_period
from scripts import migrate

START = datetime(2028, 2, 1, 10, 30, tzinfo=UTC)
PLAN = Tariff("3 месяца", 90, (Tier(5, 180_000), Tier(2, 90_000), Tier(3, 120_000)))


@pytest.mark.parametrize(("devices", "price"), [
    (0, 100), (-1, 200), (1.5, 100), (True, 100), (2, -1), (2, 10.1), (2, True), (2, 2**63),
])
def test_invalid_tiers(devices, price):
    with pytest.raises(ValueError):
        Tier(devices, price)


@pytest.mark.parametrize(("days", "name", "tiers"), [
    (0, "test", (Tier(1, 0),)), (1.5, "test", (Tier(1, 1),)), (1, " ", (Tier(1, 1),)),
    (30, "test", ()), (30, "test", (Tier(2, 100), Tier(2, 120))),
    (30, "test", (Tier(2, 100), Tier(3, 90))),
])
def test_invalid_tariffs(days, name, tiers):
    with pytest.raises(ValueError):
        Tariff(name, days, tiers)


@pytest.mark.parametrize("days", [1, 30, 90, 180, 365])
def test_fixed_term_not_calendar_month(days):
    tariff = Tariff("Произвольное название", days, (Tier(2, 79999),))
    start = START.astimezone(timezone(timedelta(hours=3)))
    p = next_period(tariff, 2, start)
    assert p.starts_at == START and p.starts_at.tzinfo == UTC
    assert p.ends_at == START + timedelta(days=days)
    assert p.active_at(START) and not p.active_at(p.ends_at)
    assert p.tier.total_kopecks == 79999
    with pytest.raises(ValueError):
        next_period(tariff, 3, start)


def test_free_or_paid_trial_pricing():
    for price in (0, 1000):
        trial = Tariff("Пробный", 3, (Tier(1, price),))
        assert next_period(trial, 1, START).tier.total_kopecks == price


def test_renewal_appends_lower_tier_and_preserves_current_period():
    current = next_period(PLAN, 5, START)
    future = next_period(PLAN, 2, START + timedelta(days=12), paid_until=current.ends_at)
    assert current.tier.device_limit == 5
    assert future.starts_at == current.ends_at
    assert not future.active_at(current.ends_at - timedelta(microseconds=1))
    assert future.active_at(current.ends_at) and future.tier.device_limit == 2
    assert future.ends_at == START + timedelta(days=180)


def test_lapsed_renewal():
    renewed = next_period(PLAN, 3, START, paid_until=START - timedelta(days=4))
    assert renewed.starts_at == START


def test_upgrade_only_charges_remaining_time():
    p = next_period(PLAN, 2, START)
    upgraded, charge = p.upgrade(PLAN, 5, START + timedelta(days=60))
    assert charge == 30_000 and upgraded.tier == Tier(5, 180_000)
    assert upgraded.ends_at == p.ends_at and upgraded.starts_at == p.starts_at
    assert p.tier.device_limit == 2


def test_subday_precision_and_half_kopeck_rounding():
    tariff = Tariff("Тест", 1, (Tier(1, 100), Tier(2, 103)))
    p = next_period(tariff, 1, START)
    assert p.upgrade(tariff, 2, START + timedelta(hours=12))[1] == 2
    with pytest.raises(ValueError, match="kopeck"):
        p.upgrade(tariff, 2, p.ends_at - timedelta(seconds=1))


@pytest.mark.parametrize(("limit", "offset"), [(2, 30), (3, 30), (4, 30), (5, -1), (5, 90)])
def test_invalid_upgrade(limit, offset):
    with pytest.raises(ValueError):
        next_period(PLAN, 3, START).upgrade(PLAN, limit, START + timedelta(days=offset))


def test_invalid_instant_or_period():
    with pytest.raises(ValueError):
        next_period(PLAN, 2, START.replace(tzinfo=None))
    with pytest.raises(ValueError):
        Period(START, START, PLAN.tier(2))
    with pytest.raises(ValueError):
        Period(START, START + timedelta(hours=2), PLAN.tier(2))


def test_real_sql_files_and_baseline_digest():
    scripts = list(migrate.migration_scripts())
    assert [v for v, _, _ in scripts] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13]
    assert scripts[12][2] == "0c1a2ede9d53ab1827fac507029d9d76029fd3fd5bd46a02592a2d18220900ff"
    assert scripts[11][2] == "5e5e97dacc634202b044fa7cbaa532be2b43fde0665215976d5b43bf58e60032"
    assert scripts[10][2] == "fde709046288be4e17411036604f05f2d3b35427eaaff2efa10fcfa4b9c01a0b"
    assert scripts[9][2] == "46c550ace42d67bd35607a0f36a4e0e283cb80e0014a0f0cea57aa688b33c00f"
    assert scripts[8][2] == "8ab30155d94a2d87eacc7f2ac8b84a1b499c3e52e0c55c2bb1fa3f840d9b6992"
    assert scripts[7][2] == "d58c0b2e0d2a9f114587ac2cd9825b3fa924474dcef30b45ba29c9be30f70b97"
    assert scripts[6][2] == "065054b6fe4c6c9ec6993bdad53f90ef4e1e47f51f820c50a06ac9169d4db8fd"
    assert scripts[5][2] == "761f6f6492278bcbeb999aa69c05f5c6a3f8870c4bd3c43781374d5642b6f119"
    assert scripts[4][2] == "a41a440b0740ea7059b99652c39849a94d672127197cc941c2fa5cd2c1577431"
    assert scripts[3][2] == "9fd51b28ced17ffa99389a49b2cec89ad0dd915eb71fc6cb267bbb0030e4e992"
    assert scripts[2][2] == "6fd73d306a506ad8a72776b932d9c3c850713f51e5626065d6b4f47034a15c17"
    assert scripts[1][2] == "ca4f185df66ce9429e909e007e402bf2571fa571fb687a1a5eb05b620e3e9a55"
    assert scripts[0][2] == "eb0cc018ca07fcc946dc93c98701c6233ee0e5a3378fee2e1bd78989dddca9be"


@pytest.mark.asyncio
@pytest.mark.parametrize("history", [
    [{"version": 1, "digest": "tampered"}],
    [{"version": 2, "digest": "gap"}],
    [{"version": i, "digest": d} for i, _, d in migrate.migration_scripts()]
    + [{"version": 13, "digest": "newer"}],
])
async def test_migration_aborts_on_drift(history):
    conn = MagicMock()
    conn.fetchval = AsyncMock(return_value=True)
    conn.fetch = AsyncMock(return_value=history)
    conn.execute = AsyncMock()
    with pytest.raises(RuntimeError, match="migration"):
        await migrate.migrate(conn)
    assert conn.execute.await_count == 2  # lock and metadata, no application DDL
