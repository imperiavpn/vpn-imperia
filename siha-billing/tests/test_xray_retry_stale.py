"""Протухшие enable/disable в очереди повторов (`panel/xray_retry`).

Боевой кейс ноя-2026: в `xray_pending_ops` лежали `disable` от 16 и 22 ноября (нода была
недоступна → попытки кончились → dead-letter, потом админ нажал «Revive»). За 12 дней
клиент мог оплатить — и такой «воскрешённый» disable выключил бы ОПЛАЧЕННУЮ подписку.
Поэтому перед выполнением сверяем операцию с текущим состоянием в БД.
"""
from __future__ import annotations

import pytest

from panel import xray_retry as xr


# ────────────── чистое правило ──────────────
@pytest.mark.parametrize("op,desired,stale", [
    ("disable", True,  True),    # БД: должен работать, а в очереди disable → протухла
    ("disable", False, False),   # всё ещё актуально
    ("enable",  False, True),    # БД: выключен, а в очереди enable → протухла
    ("enable",  True,  False),
    ("disable", None,  False),   # не знаем → ведём себя как раньше
    ("enable",  None,  False),
    ("add",     True,  False),   # присутствие решает reconcile, не этот гейт
    ("remove",  False, False),
    ("update_uuid", True, False),
])
def test_toggle_is_stale(op, desired, stale):
    assert xr.toggle_is_stale(op, desired) is stale


# ────────────── чтение желаемого состояния ──────────────
class _Conn:
    def __init__(self, row=None, exc=None):
        self.row, self.exc, self.sql = row, exc, None

    async def fetchrow(self, sql, *args):
        self.sql, self.args = sql, args
        if self.exc:
            raise self.exc
        return self.row


@pytest.mark.asyncio
async def test_desired_enabled_reads_pause_stop_freeze():
    c = _Conn({"is_paused": True, "subscription_stopped": False, "is_frozen": False})
    assert await xr._desired_enabled_for_email(c, "0E04F45_34AE") is False
    c = _Conn({"is_paused": False, "subscription_stopped": False, "is_frozen": False})
    assert await xr._desired_enabled_for_email(c, "0E04F45_34AE") is True


@pytest.mark.asyncio
async def test_desired_enabled_strips_old_suffix():
    """`<email>(old)` — та же подписка (хвост short_uuid-миграции)."""
    c = _Conn({"is_paused": False, "subscription_stopped": False, "is_frozen": False})
    await xr._desired_enabled_for_email(c, "0E04F45_34AE(old)")
    assert c.args[0] == "0E04F45_34AE"


@pytest.mark.asyncio
@pytest.mark.parametrize("conn,email", [(None, "e"), (_Conn(None), ""), (_Conn(None), "e")])
async def test_desired_enabled_unknown_is_none(conn, email):
    assert await xr._desired_enabled_for_email(conn, email) is None


@pytest.mark.asyncio
async def test_desired_enabled_db_error_is_none_not_crash():
    """Нет колонок / сбой БД → None: операция выполнится как раньше, ничего не ломаем."""
    assert await xr._desired_enabled_for_email(_Conn(exc=RuntimeError("no column")), "e") is None


# ────────────── боевой путь ──────────────
@pytest.mark.asyncio
async def test_execute_skips_stale_disable_and_touches_no_panel(monkeypatch):
    """Главное свойство: протухший disable НЕ доходит до ноды (подписка живёт)."""
    called = {"toggle": 0}

    class _Api:
        pass

    async def fake_desired(conn, email):
        return True                                  # подписка активна

    async def fake_toggle(*a, **kw):
        called["toggle"] += 1
        return True, ""

    monkeypatch.setattr(xr, "_desired_enabled_for_email", fake_desired)
    monkeypatch.setattr("panel.xray_api.toggle_client_enable", fake_toggle, raising=False)
    row = {"op_type": "disable", "server_id": 4, "email": "0E04F45_34AE",
           "client_uuid": None, "old_uuid": None, "tariff": None}
    failed = await xr._execute_op(_Api(), row, conn=object())
    assert failed == [] and called["toggle"] == 0     # до панели не дошли → строка удалится


@pytest.mark.asyncio
async def test_execute_runs_fresh_disable(monkeypatch):
    seen = {}

    async def fake_desired(conn, email):
        return False                                  # БД: клиент должен быть выключен

    async def fake_active():
        return [{"id": 4, "name": "nl"}]

    async def fake_toggle(server, email, *, enable):
        seen["enable"] = enable
        return True, ""

    class _Api:
        toggle_client_enable = staticmethod(fake_toggle)

    monkeypatch.setattr(xr, "_desired_enabled_for_email", fake_desired)
    monkeypatch.setattr("stores.server_store.get_active_servers", fake_active)
    row = {"op_type": "disable", "server_id": 4, "email": "0E04F45_34AE",
           "client_uuid": None, "old_uuid": None, "tariff": None}
    failed = await xr._execute_op(_Api(), row, conn=object())
    assert failed == [] and seen["enable"] is False


# ────────────── диагностика: причина видна в last_error ──────────────
@pytest.mark.asyncio
async def test_toggle_failure_reports_real_reason(monkeypatch):
    """Застрявшая операция должна объяснять СЕБЯ: ответ панели, а не «failed_ids: [4]»."""
    async def fake_desired(conn, email):
        return False

    async def fake_active():
        return [{"id": 4, "name": "HostVDS-Netherlands-2-1"}]

    async def fake_toggle(server, email, *, enable):
        return False, "HTTP 200 'Something went wrong (record not found)'"

    class _Api:
        toggle_client_enable = staticmethod(fake_toggle)

    monkeypatch.setattr(xr, "_desired_enabled_for_email", fake_desired)
    monkeypatch.setattr("stores.server_store.get_active_servers", fake_active)
    row = {"op_type": "disable", "server_id": 4, "email": "0E04F45_34AE",
           "client_uuid": None, "old_uuid": None, "tariff": None}
    with pytest.raises(RuntimeError) as e:
        await xr._execute_op(_Api(), row, conn=object())
    msg = str(e.value)
    assert "0E04F45_34AE" in msg and "HostVDS-Netherlands-2-1" in msg
    assert "record not found" in msg            # реальный ответ панели, а не обёртка
