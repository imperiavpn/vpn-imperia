"""Пер-серверный потолок сборки подписки (фикс «таймаутов обновления подписки»).

conftest выставляет тестовые секреты → panel.xray_api импортируется без БД/сети.
Проверяем чистую логику _gather_server_links_capped: медленная нода дропается
(её слот → None), быстрые не страдают, порядок сохраняется, budget<=0 = без
потолка (прежнее поведение). Тест=бой (ту же функцию зовут оба билдера ссылок).
"""
from __future__ import annotations

import asyncio
import time

import pytest

from panel import xray_api as x


async def _ret(val, delay=0.0):
    if delay:
        await asyncio.sleep(delay)
    return val


@pytest.mark.asyncio
async def test_capped_drops_slow_server_keeps_fast():
    # Быстрые ноды вернули ссылки, медленная (сон > бюджета) → None, и общий
    # прогон укладывается ≈ в бюджет (не ждём медленную до конца).
    t0 = time.monotonic()
    res = await x._gather_server_links_capped(
        [_ret(["a"]), _ret(["b"], delay=5.0), _ret(["c"])],
        budget=0.1,
    )
    elapsed = time.monotonic() - t0
    assert res[0] == ["a"]
    assert res[1] is None              # медленная нода дропнута
    assert res[2] == ["c"]
    assert elapsed < 2.0               # не ждали 5с медленной ноды


@pytest.mark.asyncio
async def test_capped_order_preserved():
    # Порядок результатов строго соответствует порядку входных coroutine'ов,
    # даже когда ранние завершаются позже поздних (gather держит позиции).
    res = await x._gather_server_links_capped(
        [_ret(["s0"], delay=0.03), _ret(["s1"]), _ret(["s2"], delay=0.01)],
        budget=1.0,
    )
    assert res == [["s0"], ["s1"], ["s2"]]


@pytest.mark.asyncio
async def test_capped_all_fast_no_drop():
    res = await x._gather_server_links_capped(
        [_ret(["a"]), _ret([]), _ret(["c"])], budget=1.0)
    assert res == [["a"], [], ["c"]]   # [] (нет совпавших инбаундов) — не None


@pytest.mark.asyncio
async def test_budget_zero_or_negative_waits_all():
    # budget<=0 = выключенный потолок (прежнее поведение): ждём даже медленную.
    for budget in (0, -1.0):
        res = await x._gather_server_links_capped(
            [_ret(["a"]), _ret(["slow"], delay=0.05)], budget=budget)
        assert res == [["a"], ["slow"]]


@pytest.mark.asyncio
async def test_budget_exception_propagates_like_before():
    # Не-таймаут исключение из coroutine всплывает (return_exceptions=False,
    # как в прежнем gather) — _client_links_for_server свои ошибки и так глотает.
    async def _boom():
        raise RuntimeError("boom")
    with pytest.raises(RuntimeError):
        await x._gather_server_links_capped([_ret(["a"]), _boom()], budget=1.0)


def test_server_fetch_budget_is_positive_float():
    # Дефолт (business_settings пуст в тестах) → 8.0; тип float, >0 (потолок включён).
    b = x._server_fetch_budget()
    assert isinstance(b, float)
    assert b > 0
