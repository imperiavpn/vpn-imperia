"""The API always renders a new subscription. Only settings trigger invalidation."""
from unittest.mock import AsyncMock

import pytest

from core import business_settings
from stores import config_files


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["routing.json", "business_settings.json", "landing.json"])
@pytest.mark.parametrize("failure", [False, True])
async def test_settings_notification(monkeypatch, name, failure):
    save = AsyncMock(return_value={"saved": True})
    notify = AsyncMock(side_effect=TimeoutError if failure else None)
    monkeypatch.setattr(config_files, "save_file_async", save)
    monkeypatch.setattr(business_settings, "invalidate_global", notify)
    result = await config_files.save_file_and_invalidate(name, "{}")
    save.assert_awaited_once_with(name, "{}")
    assert result["saved"] and "sub_cache_staled" not in result
    assert notify.await_count == int(name == "business_settings.json")
    assert bool(result.get("hot_reload")) == (name == "business_settings.json" and not failure)
