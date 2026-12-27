"""Тест чистой логики stale-while-revalidate кэша /sub (Phase 3).

`swr_state` — fresh/stale/miss по записи; `build_complete` — полна ли пересборка
(для адаптивного TTL + serve-stale); `rebuild_ttl` — длинный при полной, короткий
ретрай при частичной. См. `stores/sub_swr.py`.
"""
from stores import sub_swr


# ── swr_state ──
def test_swr_miss_on_none():
    assert sub_swr.swr_state(None, now=1000.0, fresh_ttl=3600) == "miss"


def test_swr_fresh_within_ttl():
    e = {"built_at": 1000.0, "stale": False}
    assert sub_swr.swr_state(e, now=1000.0 + 59, fresh_ttl=3600) == "fresh"


def test_swr_stale_past_ttl():
    e = {"built_at": 1000.0, "stale": False}
    assert sub_swr.swr_state(e, now=1000.0 + 3601, fresh_ttl=3600) == "stale"


def test_swr_stale_when_marked():
    # soft-флаш пометил несвежей ДАЖЕ если возраст маленький.
    e = {"built_at": 1000.0, "stale": True}
    assert sub_swr.swr_state(e, now=1000.0 + 1, fresh_ttl=3600) == "stale"


def test_swr_legacy_entry_without_built_at_is_stale():
    # запись до Phase 3 (нет built_at) — обновим один раз.
    e = {"body": "x"}
    assert sub_swr.swr_state(e, now=1000.0, fresh_ttl=3600) == "stale"


def test_swr_boundary_exactly_ttl_is_stale():
    e = {"built_at": 1000.0, "stale": False}
    assert sub_swr.swr_state(e, now=1000.0 + 3600, fresh_ttl=3600) == "stale"


def test_swr_negative_ttl_treated_as_zero():
    e = {"built_at": 1000.0, "stale": False}
    assert sub_swr.swr_state(e, now=1000.0, fresh_ttl=-5) == "stale"


def test_swr_corrupt_built_at_is_stale():
    e = {"built_at": "nope", "stale": False}
    assert sub_swr.swr_state(e, now=1000.0, fresh_ttl=3600) == "stale"


# ── build_complete ──
def test_complete_subset_true():
    assert sub_swr.build_complete({2, 10}, {2, 10, 99}) is True


def test_complete_missing_server_false():
    assert sub_swr.build_complete({2, 10}, {2}) is False


def test_complete_none_expected_needs_nonempty():
    assert sub_swr.build_complete(None, {2}) is True
    assert sub_swr.build_complete(None, set()) is False


def test_complete_empty_expected_is_complete():
    assert sub_swr.build_complete(set(), set()) is True


def test_complete_mixed_int_str_ids():
    # sub_filter из БД иногда строки — нормализуем к int.
    assert sub_swr.build_complete([2, 10], ["2", "10"]) is True


# ── rebuild_ttl ──
def test_rebuild_ttl_complete_long():
    assert sub_swr.rebuild_ttl(True, 86400, 180) == 86400


def test_rebuild_ttl_incomplete_short():
    assert sub_swr.rebuild_ttl(False, 86400, 180) == 180


def test_rebuild_ttl_floor():
    assert sub_swr.rebuild_ttl(False, 86400, 1) == 5


# ── окно обслуживания нод (ночной рестарт x-ui) ──
# Пока окно активно, /sub отдаёт last-good и НЕ ходит на перезапускающиеся панели:
# пересборка вернула бы неполный конфиг и легла бы в кэш на час.
import pytest  # noqa: E402

from stores import sub_cache  # noqa: E402


class _FakeRedis:
    def __init__(self, fail=False):
        self.store, self.fail = {}, fail

    async def set(self, k, v, ex=None):
        if self.fail:
            raise RuntimeError("redis down")
        self.store[k] = (v, ex)

    async def get(self, k):
        if self.fail:
            raise RuntimeError("redis down")
        return (self.store.get(k) or (None, None))[0]

    async def delete(self, k):
        if self.fail:
            raise RuntimeError("redis down")
        self.store.pop(k, None)


@pytest.mark.asyncio
async def test_maintenance_set_check_clear(monkeypatch):
    r = _FakeRedis()
    monkeypatch.setattr(sub_cache, "_get_redis", lambda: _async(r))
    assert await sub_cache.maintenance_active() is False
    assert await sub_cache.set_maintenance(300) is True
    assert await sub_cache.maintenance_active() is True
    assert r.store[sub_cache._K_MAINT][1] == 300          # живёт по TTL, не вечно
    await sub_cache.clear_maintenance()
    assert await sub_cache.maintenance_active() is False


@pytest.mark.asyncio
async def test_maintenance_ttl_floor(monkeypatch):
    r = _FakeRedis()
    monkeypatch.setattr(sub_cache, "_get_redis", lambda: _async(r))
    await sub_cache.set_maintenance(0)
    assert r.store[sub_cache._K_MAINT][1] == 1            # 0/мусор не делает ключ вечным


@pytest.mark.asyncio
async def test_maintenance_off_when_redis_down(monkeypatch):
    """Redis лёг — ведём себя как обычно (лучше пересобрать, чем отказать клиенту)."""
    monkeypatch.setattr(sub_cache, "_get_redis", lambda: _async(_FakeRedis(fail=True)))
    assert await sub_cache.maintenance_active() is False
    assert await sub_cache.set_maintenance(60) is False


async def _async(v):
    return v
