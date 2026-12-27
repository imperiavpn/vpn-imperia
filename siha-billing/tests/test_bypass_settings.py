"""Phase 5 — тесты тунаблов БС-тарифа (stores/bypass_settings.py):
дефолты при пустом business_settings + override из JSON."""
import pytest

from core import business_settings as bs
from stores import bypass_settings as bset


@pytest.fixture
def clean_settings(monkeypatch):
    """Пустой business_settings → работают дефолты."""
    monkeypatch.setattr(bs, "_settings", {}, raising=False)
    monkeypatch.setattr(bs, "_loaded", True, raising=False)


@pytest.fixture
def custom_settings(monkeypatch):
    monkeypatch.setattr(bs, "_settings", {
        "BYPASS_TIER_PRICES": {"1": 250, "3": 400},
        "BYPASS_SPEED_BASE_MBIT": 6,
        "BYPASS_SPEED_STEP_MBIT": 3,
        "BYPASS_QUOTA_GB": 30,
        "BYPASS_OVERAGE_PRICE_GB": 5,
        "BYPASS_AUTO_SUFFIX": "(AUTO)",
        "BYPASS_SVOBODA_NAME": "FREE",
        "BYPASS_EXIT_PATH_PREFIX": "/e-",
    }, raising=False)
    monkeypatch.setattr(bs, "_loaded", True, raising=False)


def test_defaults(clean_settings):
    assert bset.tier_prices() == {"1": 200, "2": 350, "4": 480, "5": 550, "6": 600}
    assert bset.speed_base_mbit() == 5.0
    assert bset.speed_step_mbit() == 2.5
    assert bset.default_quota_gb() == 20
    assert bset.overage_price_per_gb() == 4.0
    assert bset.gb_pack_size() == 10
    assert bset.period_days() == 30
    assert "АВТО" in bset.auto_suffix()
    assert "СВОБОДА" in bset.svoboda_name()
    assert bset.exit_path_prefix() == "/exit-"


def test_overrides(custom_settings):
    assert bset.tier_prices() == {"1": 250, "3": 400}
    assert bset.speed_base_mbit() == 6.0
    assert bset.speed_step_mbit() == 3.0
    assert bset.default_quota_gb() == 30
    assert bset.overage_price_per_gb() == 5.0
    assert bset.auto_suffix() == "(AUTO)"
    assert bset.svoboda_name() == "FREE"
    assert bset.exit_path_prefix() == "/e-"


def test_tier_prices_bad_type_falls_back(monkeypatch):
    monkeypatch.setattr(bs, "_settings", {"BYPASS_TIER_PRICES": "oops"}, raising=False)
    monkeypatch.setattr(bs, "_loaded", True, raising=False)
    assert bset.tier_prices() == {"1": 200, "2": 350, "4": 480, "5": 550, "6": 600}


def test_gb_packs_default(clean_settings):
    assert bset.gb_packs() == [1, 5, 10]


def test_gb_packs_from_csv_string(monkeypatch):
    monkeypatch.setattr(bs, "_settings", {"BYPASS_GB_PACKS": "2, 5, 20"}, raising=False)
    monkeypatch.setattr(bs, "_loaded", True, raising=False)
    assert bset.gb_packs() == [2, 5, 20]


def test_gb_packs_from_list_and_dedup(monkeypatch):
    monkeypatch.setattr(bs, "_settings", {"BYPASS_GB_PACKS": [10, 10, 5, "x", 0, -3]},
                        raising=False)
    monkeypatch.setattr(bs, "_loaded", True, raising=False)
    assert bset.gb_packs() == [10, 5]   # мусор/дубли/≤0 отброшены, порядок сохранён
