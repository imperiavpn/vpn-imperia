"""Гарды `resume_device` (кнопка «Возобновить» на приостановленном устройстве).

Полный флоу реактивации (pro-rata + транзакция + xray) в CI не гоняем — как и у
`set_auto_renew`. Здесь только быстрые проверки-гарды через мок conn (сеть/БД не
вовлечены), по образцу `test_device_service_async`. `get_device_with_plan`
читает устройство одним `conn.fetchrow`, поэтому его возврат полностью задаётся
моком."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
async def test_resume_device_not_found_raises():
    """Устройства нет (fetchrow → None) → DeviceError."""
    from stores import device_service

    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value=None)

    with pytest.raises(device_service.DeviceError):
        await device_service.resume_device(conn, 42, "nonexistent")


@pytest.mark.asyncio
async def test_resume_device_wrong_owner_raises():
    """Устройство чужое (user_id не совпал) → DeviceError, не реактивируем."""
    from stores import device_service

    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={
        "id": "dev-1", "user_id": 999, "is_paused": True,
        "device_short": "AB12", "plan_price": 3.33,
    })

    with pytest.raises(device_service.DeviceError):
        await device_service.resume_device(conn, 42, "dev-1")


@pytest.mark.asyncio
async def test_resume_device_already_active_raises():
    """Устройство не на паузе → «уже активно» (нечего возобновлять, не спишем)."""
    from stores import device_service

    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={
        "id": "dev-1", "user_id": 42, "is_paused": False,
        "device_short": "AB12", "plan_price": 3.33,
    })

    with pytest.raises(device_service.DeviceError):
        await device_service.resume_device(conn, 42, "dev-1")
