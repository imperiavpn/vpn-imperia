"""Async-тесты для stores.device_service.rebalance_device.

Полный флоу rebalance_device вовлекает много модулей (xray_api, users_store,
server_store, sub_cache). Тестируем только ключевые ветки:
  - device не найден → DeviceError
  - plan_id=NULL и нет override → skipped=True
  - plan неактивен и нет override → skipped=True
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest


# ═════════════════ rebalance_device ═════════════════


@pytest.mark.asyncio
async def test_rebalance_device_not_found_raises():
    """conn.fetchrow вернул None → DeviceError."""
    from stores import device_service

    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value=None)

    with pytest.raises(device_service.DeviceError):
        await device_service.rebalance_device(conn, "nonexistent-uuid")


@pytest.mark.asyncio
async def test_rebalance_skipped_when_no_plan_id_and_no_override():
    """plan_id=NULL без force_add/force_remove → skipped=True без изменений."""
    from stores import device_service

    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={
        "id": "dev-1",
        "plan_id": None,
        "device_short": "AB12",
        "assigned_server_ids": [10, 20],
        "synced_server_ids": [10, 20],
        "user_id": 42,
        "user_short": "USR001",
    })

    result = await device_service.rebalance_device(conn, "dev-1")
    assert result["skipped"] is True
    assert result["before"] == [10, 20]
    assert result["after"] == [10, 20]
    assert result["added"] == []
    assert result["removed"] == []
    assert "plan_id" in result["reason"]


@pytest.mark.asyncio
async def test_rebalance_normalizes_empty_force_lists_to_no_override():
    """Пустые списки [] force_add и force_remove должны считаться как None
    (override_mode=False). Это критический баг был в 8.3.3 hotfix2 — [] от
    UI трактовалось как override_mode=True и клиент моментально удалялся."""
    from stores import device_service

    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={
        "id": "dev-1",
        "plan_id": None,
        "device_short": "AB12",
        "assigned_server_ids": [10, 20],
        "synced_server_ids": [10, 20],
        "user_id": 42,
        "user_short": "USR001",
    })

    # Пустые set'ы + plan_id=None → override_mode=False → skipped=True
    result = await device_service.rebalance_device(
        conn, "dev-1", force_add=set(), force_remove=set(),
    )
    assert result["skipped"] is True
    # Если бы override_mode=True при пустых set'ах, функция бы пошла дальше
    # (снимала клиента отовсюду) — что и было багом до fix'а.


# ═════════════════ RebalanceResult ═════════════════


def test_rebalance_result_has_expected_keys():
    """RebalanceResult — TypedDict/dict со стабильным набором ключей."""
    from stores.device_service import RebalanceResult

    r = RebalanceResult(
        before=[1, 2],
        after=[1, 3],
        added=[3],
        removed=[2],
        skipped=False,
        strategy="resolve",
        reason="",
    )
    # deferred_remove добавляется опционально в pull-based GC
    assert r["before"] == [1, 2]
    assert r["after"] == [1, 3]
    assert r["added"] == [3]
    assert r["removed"] == [2]
    assert r["skipped"] is False
    assert r["strategy"] == "resolve"


# ═════════════════ _effective_vless_id (ленивый short_uuid при ре-провижне) ═════════════════


@pytest.mark.asyncio
async def test_effective_vless_id_prefers_passed_client_uuid_no_query():
    """client_uuid передан (мигрирован на короткий) → возвращаем его, conn НЕ трогаем.
    Это ядро фикса: любой re-add существующего устройства (rebalance/resync/обход) должен
    вешать клиента на ноду под КОРОТКИМ id, а не под длинным device_id."""
    from stores import device_service

    conn = AsyncMock()
    conn.fetchval = AsyncMock()
    vid = await device_service._effective_vless_id(conn, "LONG-device-uuid-0000", "A1B2C3D4E5F6")
    assert vid == "A1B2C3D4E5F6"
    conn.fetchval.assert_not_called()           # client_uuid дан → без запроса


@pytest.mark.asyncio
async def test_effective_vless_id_queries_when_not_passed():
    """client_uuid не передан → читаем из БД; задан в БД (короткий) → его и отдаём."""
    from stores import device_service

    conn = AsyncMock()
    conn.fetchval = AsyncMock(return_value="A1B2C3D4E5F6")
    vid = await device_service._effective_vless_id(conn, "LONG-device-uuid-0000")
    assert vid == "A1B2C3D4E5F6"
    conn.fetchval.assert_awaited_once()


@pytest.mark.asyncio
async def test_effective_vless_id_falls_back_to_device_id():
    """Не мигрирован (client_uuid NULL) → vless-id == device_id (прежнее поведение)."""
    from stores import device_service

    conn = AsyncMock()
    conn.fetchval = AsyncMock(return_value=None)
    vid = await device_service._effective_vless_id(conn, "LONG-device-uuid-0000")
    assert vid == "LONG-device-uuid-0000"


# ═════════ _add_migrated_client (пост-миграционная раскладка на новых нодах) ═════════
from unittest.mock import patch  # noqa: E402

_LONG = "ed3ba64f-af6a-4a58-ae53-3bb8083b9370"
_SHORT = "796298b22e32"
_EMAIL = "USR001_AB12"


@pytest.mark.asyncio
async def test_add_migrated_client_single_only_short():
    """single мигрированное (user_count=1) → ОДИН add под коротким client_uuid, без email(old)."""
    from stores import device_service

    with patch.object(device_service.xray_api, "add_client_to_all_servers",
                      AsyncMock(return_value=([], []))) as m:
        failed = await device_service._add_migrated_client(
            _LONG, _EMAIL, {10, 20}, client_uuid=_SHORT, user_count=1, tariff="Std")
    assert failed == []
    assert m.call_count == 1
    assert m.call_args_list[0].args[0] == _SHORT          # короткий id
    assert m.call_args_list[0].args[1] == _EMAIL          # канонический email


@pytest.mark.asyncio
async def test_add_migrated_client_multi_adds_old_email():
    """МУЛЬТИ мигрированное (user_count>1) → ДВА add: канонический→короткий + email(old)→длинный."""
    from stores import device_service
    from stores import short_uuid

    with patch.object(device_service.xray_api, "add_client_to_all_servers",
                      AsyncMock(return_value=([], []))) as m:
        await device_service._add_migrated_client(
            _LONG, _EMAIL, {10}, client_uuid=_SHORT, user_count=3, tariff="Std")
    assert m.call_count == 2
    # 1-й — канонический email под коротким id
    assert m.call_args_list[0].args[0] == _SHORT
    assert m.call_args_list[0].args[1] == _EMAIL
    # 2-й — email(old) под ДЛИННЫМ device_id (для не обновивших приложение)
    assert m.call_args_list[1].args[0] == _LONG
    assert m.call_args_list[1].args[1] == short_uuid.email_old(_EMAIL)


@pytest.mark.asyncio
async def test_add_migrated_client_not_migrated_uses_device_id():
    """Не мигрировано (client_uuid=None) даже при user_count>1 → ОДИН add под device_id, без email(old)."""
    from stores import device_service

    with patch.object(device_service.xray_api, "add_client_to_all_servers",
                      AsyncMock(return_value=([], []))) as m:
        await device_service._add_migrated_client(
            _LONG, _EMAIL, {10}, client_uuid=None, user_count=3)
    assert m.call_count == 1
    assert m.call_args_list[0].args[0] == _LONG           # эффективный = device_id


@pytest.mark.asyncio
async def test_add_migrated_client_empty_servers_noop():
    """Пустой набор серверов → ни одного add, возврат []."""
    from stores import device_service

    with patch.object(device_service.xray_api, "add_client_to_all_servers",
                      AsyncMock(return_value=([], []))) as m:
        failed = await device_service._add_migrated_client(
            _LONG, _EMAIL, set(), client_uuid=_SHORT, user_count=3)
    assert failed == [] and m.call_count == 0


# ═════════════════ InsufficientBalanceError ═════════════════


def test_insufficient_balance_error_shape():
    """При нехватке баланса add_device бросает InsufficientBalanceError с
    required/balance — бот по этому типу рисует inline-кнопки «Пополнить» /
    «Главное меню». Наследует DeviceError → веб-caller и прочие `except
    DeviceError` не ломаются; текст тот же, что был раньше."""
    from stores import device_service

    e = device_service.InsufficientBalanceError(16.65, 0.02)
    assert isinstance(e, device_service.DeviceError)
    assert e.required == 16.65
    assert e.balance == 0.02
    msg = str(e)
    assert "минимум 16.65₽" in msg
    assert "текущий 0.02₽" in msg
    assert "попробуйте снова" in msg


# ═════════════════ ротация ключа: чистка FK-таблиц (регресс) ═════════════════
def test_rotate_fk_clear_tables_includes_device_hwids():
    """Боевой баг: «обновить ключ» падал с
    `update or delete on table "devices" violates foreign key constraint
    "device_hwids_device_id_fkey"` у месячных СВОБОДА-устройств с закреплённым
    hwid — ротация меняет devices.id, а device_hwids ссылается на старый id.
    device_hwids ДОЛЖНА чиститься до смены id (и по смыслу: ротация сбрасывает
    HWID-замок). Тест стережёт список.

    То же для device_hwid_blocks (боевой баг ноя-2026:
    `violates FK "device_hwid_blocks_device_id_fkey"` на «обновить ключ» у
    устройства с HWID-блоком) — блок тоже на старый devices.id, чистим до смены
    (ротация = сброс HWID-состояния, согласованно с device_hwids)."""
    from stores import device_service
    assert "device_hwids" in device_service._ROTATE_FK_CLEAR_TABLES
    assert "device_ip_log" in device_service._ROTATE_FK_CLEAR_TABLES
    assert "device_hwid_blocks" in device_service._ROTATE_FK_CLEAR_TABLES
