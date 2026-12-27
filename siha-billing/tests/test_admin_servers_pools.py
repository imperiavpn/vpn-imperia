"""Тесты предподготовки JSON-подписки / удобной админки: членство пул↔сервер,
per-server домены, display_name/pool_ids в list_servers. БД мокаем (AsyncMock).
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from stores import domain_store, server_store


def _txn_conn() -> AsyncMock:
    """conn с рабочим `async with conn.transaction()`."""
    conn = AsyncMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=None)
    cm.__aexit__ = AsyncMock(return_value=False)
    conn.transaction = MagicMock(return_value=cm)
    return conn


# ═════════════ пул ↔ сервер (обратная сторона) ═════════════


@pytest.mark.asyncio
async def test_set_server_pools_replace():
    conn = _txn_conn()
    await server_store.set_server_pools(conn, 7, [1, 2, 3])
    # DELETE по server_id + INSERT'ы
    del_sql = conn.execute.await_args.args[0]
    assert "DELETE FROM pool_servers WHERE server_id" in del_sql
    conn.executemany.assert_awaited()
    ins_sql = conn.executemany.await_args.args[0]
    assert "INSERT INTO pool_servers" in ins_sql
    # пары (pool_id, server_id) — server_id один и тот же
    pairs = conn.executemany.await_args.args[1]
    assert pairs == [(1, 7), (2, 7), (3, 7)]


@pytest.mark.asyncio
async def test_set_server_pools_empty_no_insert():
    conn = _txn_conn()
    await server_store.set_server_pools(conn, 7, [])
    conn.execute.assert_awaited()             # DELETE всё равно есть
    conn.executemany.assert_not_awaited()     # вставлять нечего


@pytest.mark.asyncio
async def test_get_server_pools():
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[{"pool_id": 2}, {"pool_id": 5}])
    out = await server_store.get_server_pools(conn, 7)
    assert out == [2, 5]
    assert "WHERE server_id" in conn.fetch.await_args.args[0]


@pytest.mark.asyncio
async def test_list_servers_attaches_pool_membership():
    conn = AsyncMock()
    srv_rows = [
        {"id": 1, "name": "srv1", "display_name": "Нидерланды", "scheme": "https",
         "host": "1.1.1.1", "port": 443, "base_path": "", "login": "a",
         "password": "", "api_token": "", "client_host": "", "is_active": True},
        {"id": 2, "name": "srv2", "display_name": "", "scheme": "https",
         "host": "2.2.2.2", "port": 443, "base_path": "", "login": "a",
         "password": "", "api_token": "", "client_host": "", "is_active": True},
    ]
    mem_rows = [
        {"server_id": 1, "pool_id": 10, "pool_name": "EU"},
        {"server_id": 1, "pool_id": 11, "pool_name": "Fast"},
    ]
    conn.fetch = AsyncMock(side_effect=[srv_rows, mem_rows])
    out = await server_store.list_servers(conn)
    s1 = next(s for s in out if s["id"] == 1)
    s2 = next(s for s in out if s["id"] == 2)
    assert s1["display_name"] == "Нидерланды"
    assert s1["pool_ids"] == [10, 11]
    assert s1["pool_names"] == ["EU", "Fast"]
    assert s2["pool_ids"] == [] and s2["pool_names"] == []


@pytest.mark.asyncio
async def test_add_server_includes_display_name():
    conn = AsyncMock()
    conn.fetchval = AsyncMock(side_effect=[0, 99])  # MAX(sort_order)+1, RETURNING id
    await server_store.add_server(conn, {
        "name": "srv", "display_name": "Рига", "host": "3.3.3.3",
    })
    # второй fetchval — INSERT ... RETURNING id
    ins = conn.fetchval.await_args_list[1]
    assert "display_name" in ins.args[0]
    assert "Рига" in ins.args        # значение прокинуто


# ═════════════ per-server домены ═════════════


@pytest.mark.asyncio
async def test_domain_list_global_filters_null_server():
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[])
    await domain_store.list_global(conn)
    assert "server_id IS NULL" in conn.fetch.await_args.args[0]


@pytest.mark.asyncio
async def test_domain_list_server_domains_filters_by_server():
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[])
    await domain_store.list_server_domains(conn, 7)
    sql = conn.fetch.await_args.args[0]
    assert "server_id = $1" in sql
    assert conn.fetch.await_args.args[1] == 7


@pytest.mark.asyncio
async def test_domain_add_with_server_id():
    conn = AsyncMock()
    conn.fetchval = AsyncMock(side_effect=[0, 42])  # sort_order, RETURNING id
    out = await domain_store.add(conn, "1.2.3.4", None, "лейбл", server_id=7)
    assert out == 42
    ins = conn.fetchval.await_args_list[1]
    assert "server_id" in ins.args[0]
    assert 7 in ins.args           # server_id прокинут


@pytest.mark.asyncio
async def test_domain_add_global_when_no_server():
    conn = AsyncMock()
    conn.fetchval = AsyncMock(side_effect=[0, 43])
    await domain_store.add(conn, "1.2.3.4", None, "")
    ins = conn.fetchval.await_args_list[1]
    assert None in ins.args        # server_id = None (глобальный)


# ═════════════ сортировка выдачи по месячному трафику ═════════════


@pytest.mark.asyncio
async def test_server_load_map(monkeypatch):
    from core import config
    monkeypatch.setattr(config, "SMART_ROUTING_LOAD_WINDOW_HOURS", 24)
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[
        {"server_id": 1, "load": 100}, {"server_id": 2, "load": 0},
    ])
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=conn)
    ctx.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=ctx)

    async def _get_pool():
        return pool

    monkeypatch.setattr(server_store.db, "get_pool", _get_pool)
    out = await server_store.server_load_map()
    assert out == {1: 100, 2: 0}
    # Окно берётся из конфига (make_interval(hours => $1)), НЕ хардкод «30 days».
    sql = conn.fetch.await_args.args[0]
    assert "make_interval" in sql
    assert "30 days" not in sql
    assert "device_traffic_snapshots" in sql
    assert conn.fetch.await_args.args[1] == 24  # окно = SMART_ROUTING_LOAD_WINDOW_HOURS
