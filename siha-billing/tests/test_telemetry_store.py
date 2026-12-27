"""Тесты для stores.telemetry_store (телеметрия /sub, этап исследования).

Мокаем asyncpg pool/conn через AsyncMock/MagicMock — реальный Postgres не
нужен, тесты бегают за миллисекунды в CI (как test_server_store_async).
"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from core import config
from stores import telemetry_store


def _fake_pool(conn):
    """pool.acquire() → async-context-manager, отдающий conn в `async with`."""
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=conn)
    ctx.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=ctx)
    return pool


# ═════════════════ pure helpers ═════════════════


def test_truncate_none_and_limit():
    assert telemetry_store._truncate(None, 10) is None
    assert telemetry_store._truncate("abc", 10) == "abc"
    out = telemetry_store._truncate("a" * 100, 10)
    assert out.startswith("a" * 10) and out.endswith("…") and len(out) == 11


def test_sanitize_headers_stringifies_and_truncates():
    long_val = "x" * (telemetry_store._MAX_HEADER_VALUE_LEN + 50)
    out = telemetry_store._sanitize_headers({"User-Agent": "Hiddify", "Big": long_val})
    assert out["User-Agent"] == "Hiddify"
    assert out["Big"].endswith("…(truncated)")
    assert len(out["Big"]) <= telemetry_store._MAX_HEADER_VALUE_LEN + len("…(truncated)")


def test_sanitize_headers_non_mapping_returns_empty():
    assert telemetry_store._sanitize_headers(None) == {}
    assert telemetry_store._sanitize_headers("not-a-dict") == {}


def test_headers_json_roundtrip():
    js = telemetry_store._headers_json({"user-agent": "Karing/1.0", "x-real-ip": "1.2.3.4"})
    parsed = json.loads(js)
    assert parsed["user-agent"] == "Karing/1.0"
    assert parsed["x-real-ip"] == "1.2.3.4"


def test_headers_json_oversized_becomes_marker():
    huge = {f"h{i}": "y" * 500 for i in range(200)}  # >> _MAX_HEADERS_JSON_LEN
    parsed = json.loads(telemetry_store._headers_json(huge))
    assert parsed["_truncated"] is True
    assert parsed["_len"] > telemetry_store._MAX_HEADERS_JSON_LEN


def test_row_to_dict_parses_jsonb_string():
    # asyncpg отдаёт JSONB как str — стор должен распарсить в dict.
    row = {"id": 1, "sub_id": "abc", "raw_headers": '{"a": "b"}', "ts": "2026-08-18 00:00:00"}
    d = telemetry_store._row_to_dict(row)
    assert d["raw_headers"] == {"a": "b"}


def test_row_to_dict_handles_null_and_bad_json():
    assert telemetry_store._row_to_dict({"raw_headers": None})["raw_headers"] == {}
    assert telemetry_store._row_to_dict({"raw_headers": "{bad"})["raw_headers"] == {}


# ═════════════════ record() ═════════════════


@pytest.mark.asyncio
async def test_record_disabled_no_db(monkeypatch):
    monkeypatch.setattr(config, "SUB_TELEMETRY_ENABLED", False)
    conn = AsyncMock()
    pool = _fake_pool(conn)
    await telemetry_store.record(pool, sub_id="dev-1", user_agent="Hiddify")
    pool.acquire.assert_not_called()
    conn.execute.assert_not_called()


@pytest.mark.asyncio
async def test_record_inserts_expected_payload(monkeypatch):
    monkeypatch.setattr(config, "SUB_TELEMETRY_ENABLED", True)
    # Отключаем случайный trim, чтобы был ровно один execute (INSERT).
    monkeypatch.setattr(telemetry_store.random, "random", lambda: 1.0)
    conn = AsyncMock()
    pool = _fake_pool(conn)

    await telemetry_store.record(
        pool, sub_id="dev-1", user_agent="v2rayTun/1",
        ip="203.0.113.7", url="https://x/sub/dev-1?foo=bar",
        raw_headers={"User-Agent": "v2rayTun/1", "X-Real-IP": "203.0.113.7"},
    )

    assert conn.execute.await_count == 1
    args = conn.execute.await_args_list[0].args
    sql = args[0]
    assert "INSERT INTO subscription_telemetry" in sql
    assert args[1] == "dev-1"          # sub_id
    assert args[2] == "v2rayTun/1"     # user_agent
    assert args[3] == "203.0.113.7"    # ip
    assert args[4] == "https://x/sub/dev-1?foo=bar"  # url
    headers = json.loads(args[5])      # raw_headers as JSON string
    assert headers["User-Agent"] == "v2rayTun/1"


@pytest.mark.asyncio
async def test_record_triggers_trim_when_random_low(monkeypatch):
    monkeypatch.setattr(config, "SUB_TELEMETRY_ENABLED", True)
    monkeypatch.setattr(config, "SUB_TELEMETRY_MAX_ROWS", 1000)
    monkeypatch.setattr(telemetry_store.random, "random", lambda: 0.0)  # форсим trim
    conn = AsyncMock()
    pool = _fake_pool(conn)

    await telemetry_store.record(pool, sub_id="dev-1", raw_headers={})

    # INSERT + DELETE(trim) = 2 вызова execute.
    assert conn.execute.await_count == 2
    trim_sql = conn.execute.await_args_list[1].args[0]
    assert "DELETE FROM subscription_telemetry" in trim_sql
    assert conn.execute.await_args_list[1].args[1] == 1000


@pytest.mark.asyncio
async def test_record_fail_soft_on_db_error(monkeypatch):
    """Ошибка записи телеметрии НЕ должна подниматься наверх (fail-soft)."""
    monkeypatch.setattr(config, "SUB_TELEMETRY_ENABLED", True)
    pool = MagicMock()
    pool.acquire = MagicMock(side_effect=RuntimeError("db down"))
    # Не бросает — просто гасит в лог.
    await telemetry_store.record(pool, sub_id="dev-1", raw_headers={})


# ═════════════════ get_recent() / _trim() ═════════════════


@pytest.mark.asyncio
async def test_get_recent_no_filter_uses_limit_only():
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[
        {"id": 2, "sub_id": "d", "user_agent": "UA", "ip": "1.1.1.1",
         "url": "u", "raw_headers": '{"a":"b"}', "ts": "2026-08-18 00:00:00"},
    ])
    out = await telemetry_store.get_recent(conn, limit=50)
    sql, *params = conn.fetch.await_args.args
    assert "WHERE t.sub_id" not in sql
    assert params == [50]
    assert out[0]["raw_headers"] == {"a": "b"}


@pytest.mark.asyncio
async def test_get_recent_with_sub_id_filters():
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[])
    await telemetry_store.get_recent(conn, limit=10, sub_id="dev-42")
    sql, *params = conn.fetch.await_args.args
    assert "WHERE t.sub_id = $1" in sql
    assert params == ["dev-42", 10]


@pytest.mark.asyncio
async def test_get_recent_clamps_limit():
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[])
    await telemetry_store.get_recent(conn, limit=999999)
    assert conn.fetch.await_args.args[-1] == 1000  # верхний предел


@pytest.mark.asyncio
async def test_trim_deletes_beyond_max_rows(monkeypatch):
    monkeypatch.setattr(config, "SUB_TELEMETRY_MAX_ROWS", 500)
    conn = AsyncMock()
    await telemetry_store._trim(conn)
    sql, *params = conn.execute.await_args.args
    assert "DELETE FROM subscription_telemetry" in sql
    assert params == [500]


@pytest.mark.asyncio
async def test_trim_noop_when_max_rows_zero(monkeypatch):
    monkeypatch.setattr(config, "SUB_TELEMETRY_MAX_ROWS", 0)
    conn = AsyncMock()
    await telemetry_store._trim(conn)
    conn.execute.assert_not_called()


# ═════════════════ агрегации / экспорт ═════════════════


@pytest.mark.asyncio
async def test_get_by_app_groups_and_normalizes():
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[
        {"app": "Happ/4.1.0/Android", "hits": 12, "uniq_devices": 3,
         "uniq_ips": 4, "last_seen": "2026-08-18 10:46"},
    ])
    out = await telemetry_store.get_by_app(conn, limit=100)
    sql = conn.fetch.await_args.args[0]
    assert "regexp_replace" in sql          # UA нормализуется
    assert "GROUP BY app" in sql
    assert "COUNT(DISTINCT sub_id)" in sql
    assert out[0]["uniq_devices"] == 3


@pytest.mark.asyncio
async def test_get_by_app_clamps_limit():
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[])
    await telemetry_store.get_by_app(conn, limit=10 ** 9)
    assert conn.fetch.await_args.args[-1] == 5000


@pytest.mark.asyncio
async def test_get_by_sub_counts_distinct_ip_ua():
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[
        {"sub_id": "d1", "hits": 20, "uniq_ips": 3, "uniq_uas": 2,
         "last_ua": "Happ", "last_ip": "1.1.1.1",
         "first_seen": "2026-08-18 10:00", "last_seen": "2026-08-18 10:46"},
    ])
    out = await telemetry_store.get_by_sub(conn, limit=500)
    sql = conn.fetch.await_args.args[0]
    assert "GROUP BY t.sub_id" in sql
    assert "COUNT(DISTINCT t.ip)" in sql
    assert "COUNT(DISTINCT t.user_agent)" in sql
    assert "LEFT JOIN devices" in sql           # связь с устройством/юзером
    assert out[0]["uniq_ips"] == 3 and out[0]["uniq_uas"] == 2


@pytest.mark.asyncio
async def test_export_rows_no_filter():
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[
        {"ts": "2026-08-18 10:46:29", "sub_id": "d1", "ip": "1.1.1.1",
         "user_agent": "Happ", "url": "https://x/sub/d1", "raw_headers": '{"a":"b"}'},
    ])
    out = await telemetry_store.export_rows(conn)
    sql, *params = conn.fetch.await_args.args
    assert "WHERE sub_id" not in sql
    assert params == [50000]
    # raw_headers для CSV отдаём как есть (строкой), без парсинга
    assert out[0]["raw_headers"] == '{"a":"b"}'


@pytest.mark.asyncio
async def test_export_rows_with_sub_filter_and_clamp():
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[])
    await telemetry_store.export_rows(conn, sub_id="  d1  ", limit=10 ** 9)
    sql, *params = conn.fetch.await_args.args
    assert "WHERE sub_id = $1" in sql
    assert params == ["d1", 200000]   # trim + clamp верхнего предела


# ═════════════════ метка устройства (user_short_device_short) ═════════════════


def test_with_label_builds_from_shorts():
    d = telemetry_store._with_label({"user_short": "A1B2C3D", "device_short": "0F9E"})
    assert d["label"] == "A1B2C3D_0F9E"


def test_with_label_none_when_shorts_missing():
    # sub_id без живого устройства (удалено / тестовый) → label None
    assert telemetry_store._with_label({"user_short": None, "device_short": None})["label"] is None
    assert telemetry_store._with_label({"user_short": "A1B2C3D"})["label"] is None
    assert telemetry_store._with_label({})["label"] is None


@pytest.mark.asyncio
async def test_get_recent_enriches_label_and_joins():
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[
        {"id": 5, "sub_id": "uuid-dev", "user_agent": "Happ", "ip": "1.1.1.1",
         "url": "u", "raw_headers": "{}", "ts": "2026-08-18 00:00:00",
         "user_id": 42, "user_short": "A1B2C3D", "device_short": "0F9E"},
    ])
    out = await telemetry_store.get_recent(conn, limit=10)
    sql = conn.fetch.await_args.args[0]
    assert "LEFT JOIN devices" in sql and "LEFT JOIN users" in sql
    assert out[0]["label"] == "A1B2C3D_0F9E"
    assert out[0]["user_id"] == 42
