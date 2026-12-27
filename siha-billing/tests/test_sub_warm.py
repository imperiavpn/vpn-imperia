"""Фоновая пересборка кэша /sub (Phase 3e): потолок одновременных задач (защита 100к).

Чистая `sub_swr.warm_admit` + боевой `web._fire_sub_warm` (инкремент/декремент
инфлайта, отказ при достижении потолка, kill-switch при max=0). Фоновую пересборку
НЕ пересобираем синхронно → клиент не ждёт медленный веер к панелям (через CDN рвалось
«неизвестным типом контента»).
"""
import asyncio

import pytest

from stores import sub_swr


# ── Чистая логика допуска ────────────────────────────────────────────────────
def test_warm_admit_below_cap():
    assert sub_swr.warm_admit(0, 12) is True
    assert sub_swr.warm_admit(11, 12) is True


def test_warm_admit_at_or_above_cap():
    assert sub_swr.warm_admit(12, 12) is False
    assert sub_swr.warm_admit(20, 12) is False


def test_warm_admit_zero_cap_disables():
    assert sub_swr.warm_admit(0, 0) is False
    assert sub_swr.warm_admit(0, -1) is False


def test_warm_admit_garbage_false():
    assert sub_swr.warm_admit(None, 12) is False
    assert sub_swr.warm_admit(0, None) is False


# ── Боевой _fire_sub_warm: потолок + счётчик ─────────────────────────────────
@pytest.mark.asyncio
async def test_fire_sub_warm_caps_and_counts(monkeypatch):
    import api.web as web

    ran = {"n": 0}

    async def _noop(request, device_id, warm=False):
        ran["n"] += 1
        assert warm is True            # фон всегда зовёт warm=True
        return None

    monkeypatch.setattr(web, "_get_subscription_impl", _noop)
    monkeypatch.setattr(web.config, "SUB_BG_REBUILD_MAX_CONCURRENCY", 2)
    web._SUB_WARM_INFLIGHT = 0

    # На потолке — отказ (клиент уже получил last-good).
    web._SUB_WARM_INFLIGHT = 2
    assert web._fire_sub_warm(None, "d1") is False
    assert ran["n"] == 0

    # Ниже потолка — запускаем.
    web._SUB_WARM_INFLIGHT = 0
    assert web._fire_sub_warm(None, "d2") is True
    # Дождаться фоновой задачи и убедиться, что счётчик вернулся в 0.
    if web._SUB_WARM_TASKS:
        await asyncio.gather(*list(web._SUB_WARM_TASKS))
    assert ran["n"] == 1
    assert web._SUB_WARM_INFLIGHT == 0


@pytest.mark.asyncio
async def test_fire_sub_warm_zero_cap_killswitch(monkeypatch):
    import api.web as web

    async def _noop(request, device_id, warm=False):
        return None

    monkeypatch.setattr(web, "_get_subscription_impl", _noop)
    monkeypatch.setattr(web.config, "SUB_BG_REBUILD_MAX_CONCURRENCY", 0)
    web._SUB_WARM_INFLIGHT = 0
    assert web._fire_sub_warm(None, "d3") is False   # max=0 → фон выключен
    assert web._SUB_WARM_INFLIGHT == 0
