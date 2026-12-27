"""Async-тесты для stores.server_store.

Мокаем asyncpg conn через AsyncMock — тесты не требуют реального
Postgres и бегают за миллисекунды в CI без testcontainers.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest


# ═════════════════ apply_hysteresis_filter ═════════════════


@pytest.mark.asyncio
async def test_hysteresis_disabled_returns_proposed_as_is(monkeypatch):
    """Когда SMART_ROUTING_HYSTERESIS_ENABLED=False — фильтр no-op.

    SMART_ROUTING_HYSTERESIS_ENABLED — статическая переменная в config.py
    (не hot-reload через business_settings), поэтому патчим напрямую
    атрибут config-модуля.
    """
    from stores import server_store
    from core import config

    monkeypatch.setattr(config, "SMART_ROUTING_HYSTERESIS_ENABLED", False)

    conn = AsyncMock()
    result = await server_store.apply_hysteresis_filter(
        conn, plan_id=1, proposed_new_ids=[10, 20], currently_assigned=[10, 30]
    )
    assert result == [10, 20]
    conn.fetch.assert_not_called()


@pytest.mark.asyncio
async def test_hysteresis_no_assigned_returns_proposed():
    """У свежего устройства нет currently_assigned — фильтр возвращает proposed."""
    from stores import server_store

    conn = AsyncMock()
    result = await server_store.apply_hysteresis_filter(
        conn, plan_id=1, proposed_new_ids=[10, 20], currently_assigned=[]
    )
    assert result == [10, 20]
    conn.fetch.assert_not_called()


@pytest.mark.asyncio
async def test_hysteresis_no_change_returns_early():
    """proposed == assigned — сразу возвращаем без запросов к БД."""
    from stores import server_store

    conn = AsyncMock()
    result = await server_store.apply_hysteresis_filter(
        conn, plan_id=1, proposed_new_ids=[10, 20], currently_assigned=[20, 10]
    )
    assert set(result) == {10, 20}
    conn.fetch.assert_not_called()


@pytest.mark.asyncio
async def test_hysteresis_no_pools_returns_proposed():
    """У плана нет пулов (пустой pool_rows) — фильтр отменяется."""
    from stores import server_store

    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[])

    result = await server_store.apply_hysteresis_filter(
        conn, plan_id=1, proposed_new_ids=[10, 20], currently_assigned=[15]
    )
    assert result == [10, 20]
    # Ровно один вызов: SELECT plan_pools
    assert conn.fetch.await_count == 1


@pytest.mark.asyncio
async def test_hysteresis_reverts_below_min_diff(monkeypatch):
    """Порог 1 (гистерезис): разница нагрузки < min_diff → откатываем перенос."""
    from stores import server_store
    from core import config

    monkeypatch.setattr(config, "SMART_ROUTING_HYSTERESIS_ENABLED", True)
    monkeypatch.setattr(config, "SMART_ROUTING_MIN_DIFF_BYTES", 1000)
    monkeypatch.setattr(config, "SMART_ROUTING_DEVICE_TRAFFIC_WINDOW_DAYS", 7)

    conn = AsyncMock()
    # Один пул с двумя серверами: current=10 (load=500), candidate=20 (load=300).
    # Δ = 200 байт < min_diff=1000 → откатываем.
    conn.fetch = AsyncMock(side_effect=[
        [{"pool_id": 1, "pool_name": "eu", "server_ids": [10, 20]}],   # plan_pools
        [{"server_id": 10, "load": 500}, {"server_id": 20, "load": 300}],   # load_by_server
    ])
    result = await server_store.apply_hysteresis_filter(
        conn, plan_id=1, proposed_new_ids=[20], currently_assigned=[10]
    )
    # Должны получить обратно 10 (candidate отменён).
    assert result == [10]


@pytest.mark.asyncio
async def test_hysteresis_ping_pong_reverts(monkeypatch):
    """Порог 2 (ping-pong): device_bytes > Δ/2 → откат."""
    from stores import server_store
    from core import config

    monkeypatch.setattr(config, "SMART_ROUTING_HYSTERESIS_ENABLED", True)
    monkeypatch.setattr(config, "SMART_ROUTING_MIN_DIFF_BYTES", 100)
    monkeypatch.setattr(config, "SMART_ROUTING_DEVICE_TRAFFIC_WINDOW_DAYS", 7)

    conn = AsyncMock()
    # Пул с current=10 (load=10_000), candidate=20 (load=5_000). Δ=5000.
    # device_bytes=3000 > Δ/2=2500 → откат.
    conn.fetch = AsyncMock(side_effect=[
        [{"pool_id": 1, "pool_name": "eu", "server_ids": [10, 20]}],
        [{"server_id": 10, "load": 10_000}, {"server_id": 20, "load": 5_000}],
    ])
    conn.fetchrow = AsyncMock(return_value={"bytes": 3000})

    result = await server_store.apply_hysteresis_filter(
        conn, plan_id=1, proposed_new_ids=[20], currently_assigned=[10],
        device_id="dev-1",
    )
    assert result == [10]


@pytest.mark.asyncio
async def test_hysteresis_both_thresholds_passed(monkeypatch):
    """Δ >= min_diff и device_bytes <= Δ/2 → перенос идёт."""
    from stores import server_store
    from core import config

    monkeypatch.setattr(config, "SMART_ROUTING_HYSTERESIS_ENABLED", True)
    monkeypatch.setattr(config, "SMART_ROUTING_MIN_DIFF_BYTES", 100)
    monkeypatch.setattr(config, "SMART_ROUTING_DEVICE_TRAFFIC_WINDOW_DAYS", 7)

    conn = AsyncMock()
    # Δ = 10000-1000 = 9000 (> min_diff=100). device_bytes=1000 <= 4500.
    conn.fetch = AsyncMock(side_effect=[
        [{"pool_id": 1, "pool_name": "eu", "server_ids": [10, 20]}],
        [{"server_id": 10, "load": 10_000}, {"server_id": 20, "load": 1_000}],
    ])
    conn.fetchrow = AsyncMock(return_value={"bytes": 1000})

    result = await server_store.apply_hysteresis_filter(
        conn, plan_id=1, proposed_new_ids=[20], currently_assigned=[10],
        device_id="dev-1",
    )
    assert result == [20]


# ═════════════════ resolve_servers_for_plan ═════════════════


@pytest.mark.asyncio
async def test_resolve_empty_plan_returns_empty():
    """Тариф без plan_servers и plan_pools → пустой список (misconfigured)."""
    from stores import server_store

    conn = AsyncMock()
    conn.fetch = AsyncMock(side_effect=[[], []])  # direct + pool_rows

    result = await server_store.resolve_servers_for_plan(conn, plan_id=1)
    assert result == []


@pytest.mark.asyncio
async def test_resolve_direct_plan_servers_only():
    """plan_servers привязка → возвращаем как есть, пулов нет."""
    from stores import server_store

    conn = AsyncMock()
    conn.fetch = AsyncMock(side_effect=[
        [{"server_id": 5}, {"server_id": 7}],   # plan_servers
        [],                                       # plan_pools
    ])

    result = await server_store.resolve_servers_for_plan(conn, plan_id=1)
    assert result == [5, 7]


@pytest.mark.asyncio
async def test_resolve_pool_picks_least_loaded():
    """Из пула выбирается наименее нагруженный (candidates[0])."""
    from stores import server_store

    conn = AsyncMock()
    conn.fetch = AsyncMock(side_effect=[
        [],                                             # plan_servers пусто
        [{"pool_id": 1, "pool_name": "eu"}],            # plan_pools
        [                                                # candidates for pool 1
            {"id": 20, "name": "s20", "sort_order": 1, "load_bytes": 500},
            {"id": 21, "name": "s21", "sort_order": 2, "load_bytes": 2000},
        ],
    ])

    result = await server_store.resolve_servers_for_plan(conn, plan_id=1)
    assert result == [20]   # наименее нагруженный


@pytest.mark.asyncio
async def test_resolve_direct_plus_pool_dedupes():
    """direct=[5,10] и пул выбрал 10 → уникальный порядок [5, 10]."""
    from stores import server_store

    conn = AsyncMock()
    conn.fetch = AsyncMock(side_effect=[
        [{"server_id": 5}, {"server_id": 10}],
        [{"pool_id": 1, "pool_name": "eu"}],
        [{"id": 10, "name": "s10", "sort_order": 1, "load_bytes": 100}],
    ])

    result = await server_store.resolve_servers_for_plan(conn, plan_id=1)
    # dict.fromkeys сохраняет порядок и дедупает.
    assert result == [5, 10]


@pytest.mark.asyncio
async def test_resolve_pool_uses_load_window_from_config(monkeypatch):
    """Окно нагрузки при выборе сервера пула берётся из
    SMART_ROUTING_LOAD_WINDOW_HOURS (make_interval), а не хардкод 24h."""
    from core import config
    from stores import server_store

    monkeypatch.setattr(config, "SMART_ROUTING_LOAD_WINDOW_HOURS", 48)
    conn = AsyncMock()
    conn.fetch = AsyncMock(side_effect=[
        [],                                     # plan_servers
        [{"pool_id": 1, "pool_name": "eu"}],    # plan_pools
        [{"id": 20, "name": "s20", "sort_order": 1, "load_bytes": 0}],  # candidates
    ])
    await server_store.resolve_servers_for_plan(conn, plan_id=1)
    cand_call = conn.fetch.await_args_list[-1]
    assert "make_interval" in cand_call.args[0]
    assert "24 hours" not in cand_call.args[0]
    assert cand_call.args[2] == 48   # окно из конфига, а не хардкод


# ═════════════════ config-дефолты Smart Routing ═════════════════


def test_smart_routing_config_defaults():
    """Ночной авто-ребаланс выключен по умолчанию (ручной из админки),
    окно оценки нагрузки сервера — 24ч (не месяц)."""
    from core import config
    assert config.SMART_ROUTING_NIGHTLY_ENABLED is False
    assert config.SMART_ROUTING_LOAD_WINDOW_HOURS == 24


# ═════════ _cache_valid — кросс-процессная инвалидация серверного снимка ═════════
def test_cache_valid_none_is_invalid():
    from stores import server_store
    assert server_store._cache_valid(None, now=100.0, ver=5, ttl=10.0) is False


def test_cache_valid_fresh_and_version_match():
    from stores import server_store
    cache = (100.0, 5, [{"id": 1}])
    assert server_store._cache_valid(cache, now=105.0, ver=5, ttl=10.0) is True


def test_cache_valid_version_mismatch_invalid_even_if_fresh():
    from stores import server_store
    cache = (100.0, 5, [{"id": 1}])
    # версия в Redis сменилась (админ правил сервер в ДРУГОМ процессе) → снимок устарел,
    # хоть TTL и не истёк. Это и есть кросс-процессный сброс.
    assert server_store._cache_valid(cache, now=105.0, ver=6, ttl=10.0) is False


def test_cache_valid_stale_ttl_invalid():
    from stores import server_store
    cache = (100.0, 5, [{"id": 1}])
    assert server_store._cache_valid(cache, now=111.0, ver=5, ttl=10.0) is False


def test_cache_valid_redis_down_falls_back_to_ttl():
    from stores import server_store
    cache = (100.0, 5, [{"id": 1}])
    # ver=None (Redis недоступен) → решает ТОЛЬКО TTL (fail-soft, как было раньше).
    assert server_store._cache_valid(cache, now=105.0, ver=None, ttl=10.0) is True
    assert server_store._cache_valid(cache, now=111.0, ver=None, ttl=10.0) is False


# ═════════════════ get_active_hosts / _row_to_host ═════════════════
# Аудит дек-2026: пулу прокси нужен только адрес ноды, а он получал весь
# `SELECT *` с Fernet-кредами. Эти тесты фиксируют, что креды туда больше
# не попадают — ни из БД, ни из фолбэка .env.


def test_row_to_host_drops_credentials():
    """Проекция содержит РОВНО три поля и ни байта кредов."""
    from stores import server_store

    row = {
        "id": 1, "name": "nl", "host": "nl.x", "is_active": True, "is_origin": False,
        "login": "admin", "password": "f1:cipher-pwd", "api_token": "f1:cipher-tok",
    }
    got = server_store._row_to_host(row)
    assert set(got) == {"host", "is_active", "is_origin"}
    assert "f1:" not in repr(got)


def test_row_to_host_tolerates_env_entry_without_flags():
    """Запись из config.SERVERS (.env) без is_active/is_origin не роняет вызов и,
    как и раньше, отбрасывается пулом — остаётся только хост из PROXY_URL."""
    from stores import server_store
    from stores.proxy_pool import pool_hosts

    got = server_store._row_to_host({"name": "S1", "host": "x.y", "password": "admin"})
    assert got == {"host": "x.y", "is_active": False, "is_origin": False}
    assert pool_hosts([got], "http://u:p@tpl.z:8888") == ["tpl.z"]


@pytest.mark.asyncio
async def test_get_active_hosts_never_calls_crypto(monkeypatch):
    """Ни одного вызова crypto.decrypt, и в SQL нет колонок с кредами."""
    from core import crypto, db
    from stores import server_store

    def boom(_value):
        raise AssertionError("get_active_hosts не должен звать crypto.decrypt")

    monkeypatch.setattr(crypto, "decrypt", boom)

    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[
        {"host": "nl.x", "is_active": True, "is_origin": False},
        {"host": "ru.x", "is_active": True, "is_origin": True},
    ])
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

    async def fake_pool():
        return pool

    async def no_version():
        return None

    monkeypatch.setattr(db, "get_pool", fake_pool)
    monkeypatch.setattr(server_store, "_servers_version", no_version)

    server_store.reset_active_servers_cache()
    try:
        got = await server_store.get_active_hosts()
    finally:
        server_store.reset_active_servers_cache()

    assert got == [
        {"host": "nl.x", "is_active": True, "is_origin": False},
        {"host": "ru.x", "is_active": True, "is_origin": True},
    ]
    sql = conn.fetch.await_args[0][0]
    assert "password" not in sql and "api_token" not in sql and "SELECT *" not in sql


@pytest.mark.asyncio
async def test_get_active_hosts_db_failure_falls_back_to_env(monkeypatch):
    """БД недоступна → проекция config.SERVERS, снимок НЕ кэшируется."""
    from core import config, db
    from stores import server_store

    async def boom_pool():
        raise RuntimeError("db down")

    async def no_version():
        return None

    monkeypatch.setattr(db, "get_pool", boom_pool)
    monkeypatch.setattr(server_store, "_servers_version", no_version)
    monkeypatch.setattr(config, "SERVERS", [{"name": "S1", "host": "env.x",
                                             "password": "admin"}])

    server_store.reset_active_servers_cache()
    try:
        got = await server_store.get_active_hosts()
        assert got == [{"host": "env.x", "is_active": False, "is_origin": False}]
        assert server_store._hosts_cache is None     # фолбэк не закэширован
    finally:
        server_store.reset_active_servers_cache()
