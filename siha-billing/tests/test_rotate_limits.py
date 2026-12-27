"""Тест device_service._rotate_bypass_limits — квота при РОТАЦИИ ключа bypass-устройства.

Боевой баг: «обновить ключ» на v3.2 = delete+recreate клиента, а
`update_client_uuid_on_all_servers` пересоздавал БЕЗ limits → новый клиент получал
totalGB=0 (=безлимит) и квота устройства терялась («после обновить ключ лимит бесконечный»).
Фикс — передавать limits (totalGB hard-stop) на ротации, как в обычном провижне; квота
реально ставится только на origin (xray_api._limits_for_server). Здесь — чистая логика
вычисления limits из полей устройства/тарифа (сеть/БД не нужны).
"""
from __future__ import annotations

import pytest

from core import config
from stores import bypass, device_service

GB = 1024 ** 3


@pytest.fixture
def cdn_on(monkeypatch):
    monkeypatch.setattr(config, "SUB_CDN_ENABLED", True)


def test_none_when_not_bypass(cdn_on):
    """Не bypass-тариф → limits=None (паритет: обычный провижн без totalGB)."""
    assert device_service._rotate_bypass_limits(False, 1, None, 20, 0) is None


def test_none_when_feature_off(monkeypatch):
    """Фича обхода выключена → None даже для bypass-тарифа."""
    monkeypatch.setattr(config, "SUB_CDN_ENABLED", False)
    assert device_service._rotate_bypass_limits(True, 1, None, 20, 0) is None


def test_base_quota_hard_stop(cdn_on):
    """bypass без бонуса → totalGB = квота тарифа (НЕ 0/безлимит), limitIp=0."""
    lim = device_service._rotate_bypass_limits(True, 1, None, 20, 0)
    assert lim == bypass.bypass_limits(20, 0)
    assert lim["totalGB"] == 20 * GB
    assert lim["limitIp"] == 0


def test_includes_bonus(cdn_on):
    """Докупленный бонус (data_quota_gb_bonus) НЕ теряется на ротации: 20 + 10 = 30 ГБ."""
    lim = device_service._rotate_bypass_limits(True, 1, None, 20, 10)
    assert lim["totalGB"] == 30 * GB


def test_tier_override_from_raw_json(cdn_on):
    """quota_tiers приходит сырым JSON-строкой из plans → парсится внутри; тир по
    user_count перекрывает общую квоту (тир «2 чел.» = 40 ГБ)."""
    lim = device_service._rotate_bypass_limits(True, 2, '{"2": 40}', 20, 0)
    assert lim["totalGB"] == 40 * GB


def test_tier_miss_falls_back_to_default(cdn_on):
    """Нет override для этого user_count → общая data_quota_gb."""
    lim = device_service._rotate_bypass_limits(True, 3, '{"2": 40}', 20, 0)
    assert lim["totalGB"] == 20 * GB


def test_bonus_none_treated_as_zero(cdn_on):
    """bonus_gb=None (COALESCE не сработал) → как 0, не падаем."""
    lim = device_service._rotate_bypass_limits(True, 1, None, 20, None)
    assert lim["totalGB"] == 20 * GB
